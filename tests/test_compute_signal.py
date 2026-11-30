"""Property tests untuk compute_signal (pure scoring).

Aturan skor mengikuti README bagian "Aturan Entry" (maks 9 poin efektif:
trend 3 + RSI 2 + MACD 2 + BB 2; threshold 6).
"""
import random

import pytest
from hypothesis import given
from hypothesis import strategies as st

import signal_engine as se
from conftest import make_candles

CFG = se.SYMBOLS["xau"]


def uptrend(n=100, start=4000.0, step=6.0, seed=1):
    """Naik monoton — trend_bias up, RSI tinggi."""
    out, p = [], start
    rnd = random.Random(seed)
    for _ in range(n):
        o = p
        c = o + step + rnd.uniform(0, 1)
        out.append({"open": f"{o:.2f}", "high": f"{c + 1:.2f}",
                    "low": f"{o - 1:.2f}", "close": f"{c:.2f}"})
        p = c
    return out


def downtrend(n=100, start=4000.0, step=6.0, seed=1):
    """Turun monoton — trend_bias down, RSI rendah."""
    out, p = [], start
    rnd = random.Random(seed)
    for _ in range(n):
        o = p
        c = o - step - rnd.uniform(0, 1)
        out.append({"open": f"{o:.2f}", "high": f"{o + 1:.2f}",
                    "low": f"{c - 1:.2f}", "close": f"{c:.2f}"})
        p = c
    return out


def breakout_up(n=100, start=4000.0, seed=1):
    """Flat lalu 5 lompatan +20: trend up + MACD + tembus BB atas -> BUY.
    (Uptrend monoton biasa cuma dapat 5 poin — tidak cukup untuk BUY.)"""
    out, p = [], start
    rnd = random.Random(seed)
    for i in range(n - 5):
        o = p
        c = o + rnd.uniform(-1, 1)
        out.append({"open": f"{o:.2f}", "high": f"{max(o, c) + 0.5:.2f}",
                    "low": f"{min(o, c) - 0.5:.2f}", "close": f"{c:.2f}"})
        p = c
    for _ in range(5):
        o = p
        c = o + 20.0
        out.append({"open": f"{o:.2f}", "high": f"{c + 1:.2f}",
                    "low": f"{o - 1:.2f}", "close": f"{c:.2f}"})
        p = c
    return out


def breakout_down(n=100, start=4000.0, seed=1):
    """Flat lalu 5 jatuh -20: trend down + MACD + tembus BB bawah -> SELL."""
    out, p = [], start
    rnd = random.Random(seed)
    for i in range(n - 5):
        o = p
        c = o + rnd.uniform(-1, 1)
        out.append({"open": f"{o:.2f}", "high": f"{max(o, c) + 0.5:.2f}",
                    "low": f"{min(o, c) - 0.5:.2f}", "close": f"{c:.2f}"})
        p = c
    for _ in range(5):
        o = p
        c = o - 20.0
        out.append({"open": f"{o:.2f}", "high": f"{o + 1:.2f}",
                    "low": f"{c - 1:.2f}", "close": f"{c:.2f}"})
        p = c
    return out


@given(st.integers(min_value=50, max_value=120),
       st.floats(min_value=1000.0, max_value=9000.0,
                 allow_nan=False, allow_infinity=False),
       st.integers(min_value=0, max_value=10**6))
def test_arah_dan_skor_konsisten(n, start, seed):
    """Invariant scoring: arah <-> skor memenuhi definisi threshold."""
    sig = se.compute_signal(CFG, make_candles(n, start=start, seed=seed))
    assert sig["direction"] in ("BUY", "SELL", "WAIT")
    assert sig["trend_bias"] in ("up", "down", "neutral")
    assert 0 <= sig["score"] <= 9
    assert 0 <= sig["score_buy"] <= 9 and 0 <= sig["score_sell"] <= 9
    if sig["direction"] == "BUY":
        assert sig["score_buy"] >= 6 and sig["score"] == sig["score_buy"]
    elif sig["direction"] == "SELL":
        assert sig["score_buy"] < 6
        assert sig["score_sell"] >= 6 and sig["score"] == sig["score_sell"]
    else:
        assert sig["score_buy"] < 6 and sig["score_sell"] < 6
        assert sig["score"] == max(sig["score_buy"], sig["score_sell"])
    assert sig["sl"] >= 0.0 and sig["tp"] >= 0.0
    # Toleransi longgar: sl/tp dibulatkan 2 desimal DARI atr yang juga
    # dibulatkan 2 desimal — dua kali pembulatan bisa meleset ~0,015.
    assert abs(sig["sl"] - sig["atr"] * CFG["atr_sl_mult"]) < 0.02
    assert abs(sig["tp"] - sig["atr"] * CFG["atr_tp_mult"]) < 0.03


def test_harga_adalah_close_terakhir():
    candles = make_candles(100, seed=3)
    sig = se.compute_signal(CFG, candles)
    assert sig["price"] == round(float(candles[-1]["close"]), 2)


@given(st.integers(min_value=0, max_value=49))
def test_candle_kurang_dari_50_ditolak(n):
    """Counterexample lama: candle kosong -> IndexError di ema(); 1-49
    candle -> sinyal dari indikator belum warm-up. Kini ValueError jelas."""
    with pytest.raises(ValueError, match="minimal 50 candle"):
        se.compute_signal(CFG, make_candles(n, seed=n))


def test_candle_kosong_ditolak_bukan_indexerror():
    with pytest.raises(ValueError, match="minimal 50 candle"):
        se.compute_signal(CFG, [])


@given(st.integers(min_value=50, max_value=120))
def test_compute_signal_deterministik(n):
    """Input sama -> output sama (kecuali timestamp)."""
    candles = make_candles(n, seed=5)
    a = se.compute_signal(CFG, candles)
    b = se.compute_signal(CFG, candles)
    a.pop("timestamp")
    b.pop("timestamp")
    assert a == b


def test_rsi_bb_tidak_boleh_beli_di_downtrend_kuat():
    """Regression v3.2 'jangan tangkap pisau jatuh': RSI oversold di tengah
    downtrend kuat TIDAK boleh menyumbang skor BUY sama sekali.
    Downtrend monoton: RSI ~0, harga nempel BB bawah, tapi trend down —
    score_buy harus 0. (Arahnya WAIT, bukan SELL: trend 3 + MACD 2 = 5,
    di bawah threshold 6.)"""
    sig = se.compute_signal(CFG, downtrend())
    assert sig["trend_bias"] == "down"
    assert sig["rsi"] < 40  # oversold — kalau tidak di-gate, ini +2 BUY
    assert sig["score_buy"] == 0


def test_rsi_bb_tidak_boleh_jual_di_uptrend_kuat():
    """Kebalikan: RSI overbought di uptrend kuat tidak menyumbang SELL."""
    sig = se.compute_signal(CFG, uptrend())
    assert sig["trend_bias"] == "up"
    assert sig["rsi"] > 60
    assert sig["score_sell"] == 0


def test_breakout_bb_di_gate_trend():
    """Breakout menembus Bollinger TAPI di-gate trend: harga di atas band
    atas dalam uptrend TIDAK menyumbang SELL (dan sebaliknya). Inilah
    inti v3.2 — Bollinger bukan sinyal kontrarian independen."""
    buy = se.compute_signal(CFG, breakout_up())
    assert buy["trend_bias"] == "up"
    assert buy["price"] > buy["bb_upper"]  # tembus band atas
    assert buy["score_sell"] == 0  # tapi 0 poin SELL karena trend up
    sell = se.compute_signal(CFG, breakout_down())
    assert sell["trend_bias"] == "down"
    assert sell["price"] < sell["bb_lower"]  # tembus band bawah
    assert sell["score_buy"] == 0  # tapi 0 poin BUY karena trend down


def test_rsi_dip_di_uptrend_boleh_beli():
    """RSI dip di dalam uptrend (bukan downtrend) TETAP dihitung BUY.
    Uptrend lalu koreksi 12x -3: trend jadi netral (bukan down),
    RSI 26 (< 45).

    v3.3 mengubah komposisi skornya: score_buy = 3 di ujung dip BUKAN
    lagi "EMA 1 + RSI 2" — RSI dip di dasar dip di-veto (MACD hist masih
    jatuh), jadi yang tersisa kredit tren lambat +3 (EMA21 masih di atas
    EMA50). Satu candle recovery kemudian (+3, hist berbalik naik),
    skor jadi 6 dan arah berubah BUY: slow 3 + RSI 2 + MACD turning 1.
    """
    candles = uptrend(n=90, seed=2)
    p = float(candles[-1]["close"])
    for _ in range(12):
        o = p
        c = o - 3.0
        candles.append({"open": f"{o:.2f}", "high": f"{o + 0.5:.2f}",
                        "low": f"{c - 0.5:.2f}", "close": f"{c:.2f}"})
        p = c
    sig = se.compute_signal(CFG, candles)
    assert sig["trend_bias"] == "neutral"
    assert sig["rsi"] < 40
    assert sig["score_buy"] == 3  # tren lambat 3 (RSI di-veto di dasar)
    # Satu candle recovery: hist berbalik naik -> BUY (3 + 2 + 1).
    o = p
    c = o + 3.0
    candles.append({"open": f"{o:.2f}", "high": f"{c + 0.5:.2f}",
                    "low": f"{o - 0.5:.2f}", "close": f"{c:.2f}"})
    sig = se.compute_signal(CFG, candles)
    assert sig["direction"] == "BUY"
    assert sig["score_buy"] == 6
