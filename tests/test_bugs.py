"""Regression tests: satu tes per bug yang pernah diperbaiki.

Setiap tes menargetkan perilaku BARU. Untuk bug yang punya rumus/pola
lama yang bisa direkonstruksi, tes juga menunjukkan pola lama itu gagal
(diberi label "pola lama") — supaya terbukti tesnya gagal di kode lama.
"""
import json
from datetime import datetime, timezone

import pytest

import signal_engine as se
from conftest import FakeAPI, FakeDT, freeze_time, make_candles
from test_compute_signal import breakout_down, breakout_up

CFG = se.SYMBOLS["xau"]
MON_10UTC = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)  # Senin jam market


def _sig(monkeypatch):
    """Signal dari candle sintetis (dipakai _build_history_update)."""
    return se.compute_signal(CFG, make_candles(100, seed=4))


def _run_alert_with(api, monkeypatch, fixed=MON_10UTC):
    freeze_time(monkeypatch, fixed)
    monkeypatch.setattr(se, "_http", api)
    se.run_alert(CFG)
    return api


# ─── B1. FIX 409: state + history dalam SATU PATCH ───────────────────────────
def test_gabungan_state_history_satu_patch(monkeypatch):
    """Dulu: gist_write state + gist_write history = 2 PATCH berurutan,
    bisa tabrakan 409. Kini: 1 PATCH lewat gist_write_multi."""
    api = FakeAPI(values=make_candles(100, seed=4))
    _run_alert_with(api, monkeypatch, MON_10UTC.replace(minute=0))
    assert len(api.patch_calls()) == 1  # 1 PATCH untuk state+history
    files = api.patch_calls()[0][2]["files"]
    assert "xauusd_state.json" in files and "xauusd_daily_history.json" in files


def test_pola_lama_dua_patch_menunjukkan_masalah(monkeypatch):
    """Pola lama (dua tulis terpisah) mengeluarkan 2 PATCH — inilah yang
    balapan dan kena 409. Tes ini mendokumentasikan kenapa pola lama salah."""
    api = FakeAPI()
    monkeypatch.setattr(se, "_http", api)
    se.gist_write("s.json", {"a": 1})
    se.gist_write("h.json", {"b": 2})
    assert len(api.patch_calls()) == 2
    se.gist_write_multi({"s.json": {"a": 1}, "h.json": {"b": 2}})
    assert len(api.patch_calls()) == 3  # multi: +1 PATCH saja


def test_retry_409_sekali_lalu_sukses(monkeypatch):
    calls = {"n": 0}

    def flaky(method, url, **kw):
        calls["n"] += 1
        from conftest import Resp
        return Resp(409 if calls["n"] == 1 else 200)

    monkeypatch.setattr(se, "_http", flaky)
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    se.gist_write("s.json", {"a": 1})
    assert calls["n"] == 2


# ─── B2. Throttle history tiap 10 menit ─────────────────────────────────────
@pytest.mark.parametrize("minute", range(60))
def test_throttle_history_hanya_menit_0_1_2_per_blok_10(monkeypatch, minute):
    """Non-alert: history ditulis hanya saat menit%10 di {0,1,2}.
    Alert: selalu ditulis (tidak di-throttle)."""
    freeze_time(monkeypatch, MON_10UTC.replace(minute=minute))
    monkeypatch.setattr(se, "gist_read", lambda fn: {})
    sig = _sig(monkeypatch)
    out = se._build_history_update(CFG, sig, alerted=False)
    if minute % 10 in (0, 1, 2):
        assert out is not None
    else:
        assert out is None
    assert se._build_history_update(CFG, sig, alerted=True) is not None


# ─── B3. Daily summary: kasus semua WAIT ────────────────────────────────────
def _summary_setup(monkeypatch, entries):
    """Jalankan daily summary dengan history `entries` untuk hari yang
    baru ditutup. Freeze ke Selasa 04:00 WIB (= Senin 21:00 UTC)."""
    freeze_time(monkeypatch, datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc))
    hist = {"2026-11-30": entries}
    api = FakeAPI(gist_files={"xauusd_daily_history.json": hist})
    monkeypatch.setattr(se, "_http", api)
    se.run_daily_summary(CFG)
    return api


def _entry(direction, price=4000.0):
    return {"time": "10:00", "direction": direction, "trend_bias": "neutral",
            "price": price, "score": 3, "rsi": 50.0, "sl": 5.0, "tp": 15.0,
            "alerted": direction in ("BUY", "SELL")}


def test_daily_summary_semua_wait_tidak_crash(monkeypatch):
    """Dulu: dominant_pct = len(buy)/len(alerted)*100 dengan alerted=[]
    -> ZeroDivisionError. Kini: dominant WAIT 100%."""
    alerted = []
    with pytest.raises(ZeroDivisionError):
        # rumus lama — membuktikan bugnya nyata
        _ = round(len([e for e in [_entry("WAIT")] if e["direction"] == "BUY"])
                  / len(alerted) * 100)
    api = _summary_setup(monkeypatch, [_entry("WAIT", 4000.0 + i) for i in range(5)])
    texts = api.telegram_texts()
    assert len(texts) == 1
    assert "Bias Hari Ini: WAIT" in texts[0]
    assert "WAIT           : 5x" in texts[0]


# ─── B4. Emoji WAIT di timeline ──────────────────────────────────────────────
def test_timeline_wait_pakai_emoji_putih(monkeypatch):
    entries = [_entry("BUY", 4010.0), _entry("WAIT", 4005.0), _entry("SELL", 3995.0)]
    api = _summary_setup(monkeypatch, entries)
    text = api.telegram_texts()[0]
    assert "⚪ WAIT" in text
    assert "🟢 BUY" in text and "🔴 SELL" in text


# ─── B5. History newest-first + cap 200 ─────────────────────────────────────
def test_history_newest_first_dan_cap_200(monkeypatch):
    """Dulu cap 50 dan slice dari belakang (ambil 50 TERLAMA dari list
    newest-first). Kini: cap 200, slice dari depan (ambil 200 TERBARU)."""
    freeze_time(monkeypatch, MON_10UTC.replace(minute=0))
    store = {}
    monkeypatch.setattr(se, "gist_read", lambda fn: store)
    sig = _sig(monkeypatch)
    for i in range(250):
        s = dict(sig)
        s["price"] = 4000.0 + i  # harga unik per entri
        store = se._build_history_update(CFG, s, alerted=True)
    today = store and [k for k in store if k == "2026-11-30"][0]
    entries = store[today]
    assert len(entries) == 200
    assert entries[0]["price"] == 4000.0 + 249  # terbaru di index 0
    assert entries[-1]["price"] == 4000.0 + 50  # 200 terbaru: 50..249
    assert all(entries[i]["price"] >= entries[i + 1]["price"]
               for i in range(len(entries) - 1))


def test_slice_lama_dari_belakang_mengambil_yang_terlama():
    """Pola lama (slice dari belakang list newest-first) mengambil entri
    TERLAMA — inilah bug yang diperbaiki."""
    newest_first = list(range(249, -1, -1))  # 249 terbaru ... 0 terlama
    assert newest_first[-200:] == list(range(199, -1, -1))  # pola lama: terlama!
    assert newest_first[:200] == list(range(249, 49, -1))  # pola baru: terbaru


# ─── B6. SL/TP sebagai price level (bukan jarak ATR mentah) ──────────────────
def test_state_simpan_sl_tp_sebagai_price_level(monkeypatch):
    """Dulu state menyimpan jarak ATR mentah; kini level harga aktual
    yang sama dengan pesan Telegram (BUY: SL di bawah, TP di atas).

    Catatan: sebelum v3.3, sinyal BUY/SELL hampir tidak pernah tercapai
    dari data sintetis (skor maks 5/9 di 20.000 random walk + ribuan
    bentuk V — lihat PR #5), jadi konversi ini diuji dengan compute_signal
    yang di-mock. Sejak v3.3 sinyal sudah tercapai pada setup koheren
    (lihat tests/test_signal_reachability.py) — mock di sini dipertahankan
    karena ia menguji konversi SL/TP secara terisolasi, bukan reachability.
    """
    buy_sig = {"direction": "BUY", "trend_bias": "up", "score": 7,
               "score_buy": 7, "score_sell": 0, "price": 4100.0, "rsi": 35.0,
               "ema9": 4090.0, "ema21": 4080.0, "ema50": 4070.0,
               "macd_hist": 1.5, "bb_upper": 4110.0, "bb_lower": 4070.0,
               "atr": 10.0, "sl": 15.0, "tp": 30.0,
               "timestamp": "2026-11-30T10:00:00+00:00"}
    monkeypatch.setattr(se, "compute_signal", lambda cfg, candles: buy_sig)
    api = FakeAPI(values=make_candles(100, seed=4))
    _run_alert_with(api, monkeypatch, MON_10UTC.replace(minute=0))
    state = api.gist_files["xauusd_state.json"]
    assert state["direction"] == "BUY"
    assert state["sl"] == round(4100.0 - 15.0, 2)
    assert state["tp"] == round(4100.0 + 30.0, 2)

    sell_sig = dict(buy_sig, direction="SELL", trend_bias="down",
                    score=7, score_buy=0, score_sell=7, price=3900.0)
    monkeypatch.setattr(se, "compute_signal", lambda cfg, candles: sell_sig)
    api = FakeAPI(values=make_candles(100, seed=4))
    _run_alert_with(api, monkeypatch, MON_10UTC.replace(minute=0))
    state = api.gist_files["xauusd_state.json"]
    assert state["direction"] == "SELL"
    assert state["sl"] == round(3900.0 + 15.0, 2)
    assert state["tp"] == round(3900.0 - 30.0, 2)


def test_state_wait_sl_tp_none(monkeypatch):
    wait_seed = next(s for s in range(1, 30)
                     if se.compute_signal(CFG, make_candles(100, seed=s))["direction"] == "WAIT")
    api = FakeAPI(values=make_candles(100, seed=wait_seed))
    _run_alert_with(api, monkeypatch, MON_10UTC.replace(minute=0))
    state = api.gist_files["xauusd_state.json"]
    assert state["direction"] == "WAIT"
    assert state["sl"] is None and state["tp"] is None


# ─── B9. Secret hilang dilaporkan namanya (PR #4) ────────────────────────────
def test_secret_hilang_disebut_namanya(monkeypatch):
    monkeypatch.setattr(se, "TELEGRAM_BOT_TOKEN", None)
    monkeypatch.setattr(se, "GH_PAT_GIST", "")
    with pytest.raises(RuntimeError) as e:
        se._require_secrets()
    assert "TELEGRAM_BOT_TOKEN" in str(e.value)
    assert "GH_PAT_GIST" in str(e.value)
    assert "None" not in str(e.value)


# ─── B10. Scrub secret dari pesan error (PR #4) ─────────────────────────────
def test_scrub_secret_dari_pesan_error():
    msg = ("gagal https://api.twelvedata.com/time_series?apikey=RAHASIA123 "
           "dan https://api.telegram.org/bot999:TOKEN-ABC/sendMessage "
           "header Bearer GIST-TOKEN-XYZ")
    out = se._scrub_secrets(msg)
    assert "RAHASIA123" not in out and "TOKEN-ABC" not in out
    assert "GIST-TOKEN-XYZ" not in out
    assert "apikey=<hidden>" in out and "Bearer <hidden>" in out


# ─── B11. Error alert ke Telegram, exit 1 tetap (PR #4) ─────────────────────
def test_main_kirim_error_alert_dan_return_1(monkeypatch):
    monkeypatch.setattr(se, "run_alert", lambda cfg: (_ for _ in ()).throw(
        RuntimeError("gagal <b>parah</b> & apikey=RAHASIA")))
    api = FakeAPI()
    monkeypatch.setattr(se, "_http", api)
    assert se.main(["--mode", "alert", "--symbol", "xau"]) == 1
    texts = api.telegram_texts()
    assert len(texts) == 1
    assert "XAU Alert — Error" in texts[0]
    assert "&lt;b&gt;parah&lt;/b&gt;" in texts[0]  # di-escape, bukan tag HTML
    assert "RAHASIA" not in texts[0]


def test_gagal_kirim_error_alert_tidak_menutupi_exit_1(monkeypatch):
    monkeypatch.setattr(se, "run_alert", lambda cfg: (_ for _ in ()).throw(
        RuntimeError("boom")))
    api = FakeAPI()
    api.fail_telegram = True
    monkeypatch.setattr(se, "_http", api)
    assert se.main(["--mode", "alert", "--symbol", "xau"]) == 1


# ─── B13. Interval M15 (v3.2) ───────────────────────────────────────────────
def test_interval_m15():
    assert se.INTERVAL == "15min"


# ─── B14. Daily summary tanpa data (705520f) ─────────────────────────────────
def test_daily_summary_tanpa_entri(monkeypatch):
    api = _summary_setup(monkeypatch, [])
    texts = api.telegram_texts()
    assert len(texts) == 1
    assert "Tidak ada sinyal aktif hari ini." in texts[0]


def test_daily_summary_fetch_gagal_tetap_kirim(monkeypatch):
    """fetch_ohlcv gagal (values kosong) -> current_price None, summary
    tetap terkirim tanpa crash."""
    freeze_time(monkeypatch, datetime(2026, 11, 30, 21, 0, tzinfo=timezone.utc))
    api = FakeAPI(values=[])  # TwelveData kembalikan values kosong
    monkeypatch.setattr(se, "_http", api)
    se.run_daily_summary(CFG)  # tidak raise
    assert "Tidak ada sinyal aktif hari ini." in api.telegram_texts()[0]


# ─── B16. State tetap ditulis walau sinyal WAIT ──────────────────────────────
def test_state_tetap_ditulis_saat_wait(monkeypatch):
    """Dulu (pra-2a18d64) state hanya ditulis saat alert; kini tiap run
    (history boleh di-throttle, state tidak)."""
    wait_seed = next(s for s in range(1, 30)
                     if se.compute_signal(CFG, make_candles(100, seed=s))["direction"] == "WAIT")
    api = FakeAPI(values=make_candles(100, seed=wait_seed))
    # menit 5 -> history di-throttle, jadi tulis state saja (gist_write)
    _run_alert_with(api, monkeypatch, MON_10UTC.replace(minute=5))
    assert len(api.patch_calls()) == 1
    assert "xauusd_state.json" in api.patch_calls()[0][2]["files"]
    assert api.gist_files["xauusd_state.json"]["direction"] == "WAIT"
