"""Property tests untuk invariant implisit.

Setiap invariant dinyatakan, diuji, dan dicatat hasilnya. Counterexample
yang ditemukan selama pengerjaan (4 buah) sudah diperbaiki di
signal_engine.py — tes di sini menjaga supaya tidak kambuh.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

import signal_engine as se
from conftest import FakeAPI, freeze_time, make_candles
from test_compute_signal import downtrend

CFG = se.SYMBOLS["xau"]
WIB = se.WIB


# ─── I1. Trading day: cutoff 04:00 WIB ──────────────────────────────────────
@given(st.datetimes(min_value=datetime(2025, 1, 1), max_value=datetime(2027, 12, 31),
                    timezones=st.just(WIB)))
def test_trading_day_key_cutoff_04_00(dt):
    key = se.trading_day_key(dt)
    if dt.hour >= 4:
        assert key == dt.strftime("%Y-%m-%d")
    else:
        assert key == (dt.date() - timedelta(days=1)).strftime("%Y-%m-%d")


def test_trading_day_key_batas():
    assert se.trading_day_key(datetime(2026, 11, 30, 3, 59, tzinfo=WIB)) == "2026-11-29"
    assert se.trading_day_key(datetime(2026, 11, 30, 4, 0, tzinfo=WIB)) == "2026-11-30"
    assert se.trading_day_key(datetime(2026, 11, 30, 0, 0, tzinfo=WIB)) == "2026-11-29"


@given(st.datetimes(min_value=datetime(2025, 1, 1), max_value=datetime(2027, 12, 31),
                    timezones=st.just(WIB)))
def test_just_closed_adalah_kemarin(dt):
    assert se.just_closed_trading_day(dt) == (dt.date() - timedelta(days=1)).strftime("%Y-%m-%d")


# ─── I2. State Gist korup tidak boleh crash ──────────────────────────────────
junk_direction = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False),
    st.text(max_size=10), st.lists(st.text(max_size=3), max_size=3),
)
junk_entry = st.one_of(
    st.none(), st.booleans(), st.text(max_size=10),
    st.lists(st.integers(), max_size=3), st.dictionaries(st.text(max_size=3), st.integers(), max_size=2),
)
junk_state = st.one_of(
    st.none(), st.booleans(), st.text(max_size=10),
    st.lists(st.integers(), max_size=3),
    st.dictionaries(st.text(max_size=12), junk_direction | junk_entry, max_size=3),
)


@given(junk_state)
def test_normalize_state_tidak_pernah_crash_dan_selalu_valid(state):
    """Counterexample lama: state korup -> AttributeError/TypeError di
    run_alert. Kini: selalu kembalikan dict dengan direction valid dan
    entry_price numerik-atau-tidak-ada."""
    out = se._normalize_state(state, CFG)
    assert isinstance(out, dict)
    assert out.get("direction", "WAIT") in ("BUY", "SELL", "WAIT")
    entry = out.get("entry_price")
    assert entry is None or (isinstance(entry, (int, float))
                             and not isinstance(entry, bool))


def test_normalize_state_yang_valid_tidak_berubah():
    good = {"direction": "BUY", "entry_price": 4000.0, "score": 8}
    assert se._normalize_state(good, CFG) == good


# ─── I3. Candle TwelveData harus punya OHLC numerik ──────────────────────────
bad_candle = st.one_of(
    st.dictionaries(st.text(max_size=6), st.text(max_size=6), max_size=4),
    st.fixed_dictionaries({
        "open": st.one_of(st.text(max_size=5), st.none()),
        "high": st.floats(min_value=1, max_value=9999, allow_nan=False),
        "low": st.floats(min_value=1, max_value=9999, allow_nan=False),
        "close": st.floats(min_value=1, max_value=9999, allow_nan=False),
    }),
)


@given(bad_candle)
def test_candle_cacat_ditolak_dengan_pesan_jelas(candle):
    """Counterexample lama: candle tanpa 'close' -> KeyError samar di
    compute_signal. Kini: ValueError yang menyebut key-nya."""
    valid = False
    if isinstance(candle, dict) and all(
            k in candle for k in ("open", "high", "low", "close")):
        try:
            [float(candle[k]) for k in ("open", "high", "low", "close")]
            valid = True
        except (TypeError, ValueError):
            valid = False
    if valid:
        se._validate_candles([candle], CFG)  # candle valid -> lolos
    else:
        with pytest.raises(ValueError):
            se._validate_candles([candle], CFG)


def test_candle_valid_lolos():
    se._validate_candles(make_candles(5), CFG)


# ─── I4. Alert error di-escape HTML ──────────────────────────────────────────
@given(st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126),
               max_size=60))
def test_error_alert_selalu_escape_html(msg):
    """Counterexample lama: exception berisi <, >, & membuat Telegram
    tolak pesan (400) sehingga alert error hilang. Kini: di-escape."""
    import html as html_mod
    sent = []

    def capture(method, url, **kw):
        sent.append(kw["json_body"]["text"])
        from conftest import Resp
        return Resp(200, {"ok": True})

    import signal_engine as se2
    old_http = se2._http
    se2._http = capture
    try:
        se2._send_error_alert("alert", "xau", ValueError(msg))
    finally:
        se2._http = old_http
    assert len(sent) == 1
    err_part = sent[0].split("Error: ", 1)[1]
    assert "<" not in err_part and ">" not in err_part
    assert html_mod.escape(msg) in err_part or msg.replace("&", "&amp;") in err_part


def test_scrub_dan_escape_bersama():
    sent = []

    def capture(method, url, **kw):
        sent.append(kw["json_body"]["text"])
        from conftest import Resp
        return Resp(200, {"ok": True})

    old_http = se._http
    se._http = capture
    try:
        se._send_error_alert("alert", "xau",
                             RuntimeError("x <y> & apikey=SECRET"))
    finally:
        se._http = old_http
    assert "SECRET" not in sent[0]
    assert "&lt;y&gt;" in sent[0] and "&amp;" in sent[0]


# ─── I5. gist_read: JSON non-dict -> {} ──────────────────────────────────────
def test_gist_read_json_bukan_dict_jadi_kosong(monkeypatch):
    from conftest import Resp
    monkeypatch.setattr(se, "_http", lambda m, u, **kw: Resp(
        200, {"files": {"s.json": {"content": "[1, 2, 3]", "truncated": False}}}))
    assert se.gist_read("s.json") == {}
    monkeypatch.setattr(se, "_http", lambda m, u, **kw: Resp(
        200, {"files": {"s.json": {"content": "\"teks\"", "truncated": False}}}))
    assert se.gist_read("s.json") == {}


# ─── I6. History: cap 200 + pruning 7 hari + newest-first ───────────────────
def test_history_pruning_7_hari(monkeypatch):
    freeze_time(monkeypatch, datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc))
    old = {"2026-11-20": [{"time": "10:00", "direction": "WAIT",
                           "trend_bias": "neutral", "price": 1.0, "score": 1,
                           "rsi": 50.0, "sl": 1.0, "tp": 1.0, "alerted": False}],
           "2026-11-23": [{"time": "10:00", "direction": "WAIT",
                           "trend_bias": "neutral", "price": 1.0, "score": 1,
                           "rsi": 50.0, "sl": 1.0, "tp": 1.0, "alerted": False}]}
    monkeypatch.setattr(se, "gist_read", lambda fn: dict(old))
    sig = se.compute_signal(CFG, make_candles(100, seed=4))
    out = se._build_history_update(CFG, sig, alerted=True)
    # cutoff = 2026-11-23 -> 2026-11-20 terbuang, 2026-11-23 dipertahankan
    assert "2026-11-20" not in out
    assert "2026-11-23" in out
    assert "2026-11-30" in out


# ─── I7. fetch_ohlcv: urutan terlama dulu ────────────────────────────────────
def test_fetch_ohlcv_urutkan_terlama_dulu(monkeypatch):
    from conftest import Resp
    closes = [100.0 + i for i in range(5)]
    values = [{"open": str(c), "high": str(c + 1), "low": str(c - 1),
               "close": str(c)} for c in reversed(closes)]  # terbaru dulu
    monkeypatch.setattr(se, "_http", lambda m, u, **kw: Resp(200, {"values": values}))
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    out = se.fetch_ohlcv(CFG, 5)
    assert [float(c["close"]) for c in out] == closes


def test_fetch_values_kosong_lalu_compute_menolak(monkeypatch):
    """Rantai counterexample: values kosong -> compute_signal ValueError
    jelas (bukan IndexError samar)."""
    from conftest import Resp
    monkeypatch.setattr(se, "_http", lambda m, u, **kw: Resp(200, {"values": []}))
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    candles = se.fetch_ohlcv(CFG, 100)
    assert candles == []
    with pytest.raises(ValueError, match="minimal 50 candle"):
        se.compute_signal(CFG, candles)


# ─── I8. Skip di luar jam market: nol HTTP call ──────────────────────────────
@pytest.mark.parametrize("fixed", [
    datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc),  # Sabtu
    datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc),  # Minggu
    datetime(2026, 11, 30, 2, 0, tzinfo=timezone.utc),   # Senin 02:00 UTC
    datetime(2026, 11, 30, 22, 0, tzinfo=timezone.utc),  # Senin 22:00 UTC
])
def test_run_alert_skip_tanpa_http_call(monkeypatch, fixed):
    freeze_time(monkeypatch, fixed)
    api = FakeAPI()
    monkeypatch.setattr(se, "_http", api)
    se.run_alert(CFG)
    assert api.calls == []


@pytest.mark.parametrize("fixed", [
    datetime(2026, 11, 30, 7, 0, tzinfo=timezone.utc),   # Senin 07:00 UTC (batas bawah)
    datetime(2026, 11, 30, 20, 59, tzinfo=timezone.utc),  # Senin 20:59 UTC (batas atas)
])
def test_run_alert_jalan_di_dalam_jam_market(monkeypatch, fixed):
    freeze_time(monkeypatch, fixed)
    api = FakeAPI()
    monkeypatch.setattr(se, "_http", api)
    se.run_alert(CFG)
    assert len(api.calls) > 0  # fetch TwelveData terpanggil


def test_btc_tidak_libur_weekend(monkeypatch):
    freeze_time(monkeypatch, datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc))
    api = FakeAPI()
    monkeypatch.setattr(se, "_http", api)
    se.run_alert(se.SYMBOLS["btc"])
    assert len(api.calls) > 0
