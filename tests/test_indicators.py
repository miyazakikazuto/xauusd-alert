"""Property tests untuk fungsi indikator murni (ema, rsi, macd, bollinger, atr).

Rumus lama (sebelum perbaikan pembagi di commit invariant) disertakan
sebagai oracle: untuk window penuh hasilnya HARUS identik (tidak ada
perubahan perilaku sinyal), untuk window pendek hasilnya HARUS beda
(membuktikan bug lama benar ada).
"""
import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

import signal_engine as se
from conftest import make_candles

closes_st = st.lists(
    st.floats(min_value=100.0, max_value=10000.0,
              allow_nan=False, allow_infinity=False),
    min_size=1, max_size=120,
)


# ─── Oracle rumus LAMA (pembagi = period penuh, apa pun jumlah sampel) ───────
def old_rsi(closes, period=14):
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [d if d > 0 else 0 for d in deltas[-period:]]
    losses = [-d if d < 0 else 0 for d in deltas[-period:]]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    return 100 - (100 / (1 + avg_gain / avg_loss))


def old_bollinger(closes, period=20):
    window = closes[-period:]
    mid = sum(window) / period
    std = (sum((x - mid) ** 2 for x in window) / period) ** 0.5
    return mid, mid + 2 * std, mid - 2 * std


def old_atr(candles, period=14):
    trs = []
    for i in range(1, len(candles)):
        h = float(candles[i]["high"])
        l = float(candles[i]["low"])
        pc = float(candles[i - 1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-period:]) / period


# ─── EMA ────────────────────────────────────────────────────────────────────
@given(closes_st)
def test_ema_panjang_sama_dengan_input(closes):
    out = se.ema(closes, 9)
    assert len(out) == len(closes)
    assert out[0] == closes[0]  # seed = close pertama


@given(closes_st)
def test_ema_konstan_tetap_konstan(closes):
    c = closes[0]
    out = se.ema([c] * 50, 9)
    # Float: c*k + c*(1-k) bisa meleset 1 ulp — bandingkan dengan toleransi.
    assert all(abs(v - c) < 1e-9 for v in out)


def test_ema_kosong_raise():
    with pytest.raises(ValueError, match="minimal 1 close"):
        se.ema([], 9)


# ─── RSI ────────────────────────────────────────────────────────────────────
@given(closes_st)
def test_rsi_selalu_0_sampai_100(closes):
    assert 0.0 <= se.rsi(closes) <= 100.0


def test_rsi_semua_gain_100_semua_loss_0():
    assert se.rsi([100.0, 101.0, 102.0, 103.0]) == 100.0
    assert se.rsi([100.0, 99.0, 98.0, 97.0]) == 0.0


def test_rsi_satu_close_100():
    assert se.rsi([100.0]) == 100.0


@given(st.lists(st.floats(min_value=100.0, max_value=10000.0,
                          allow_nan=False, allow_infinity=False),
                min_size=15, max_size=120))
def test_rsi_sama_dengan_rumus_lama_untuk_window_penuh(closes):
    assert abs(se.rsi(closes) - old_rsi(closes)) < 1e-9


def test_rsi_pembagi_meniadakan_diri_untuk_semua_input():
    """Koreksi: pembagi RSI ternyata BUKAN bug — RS adalah rasio
    (avg_gain/avg_loss), jadi pembagi saling meniadakan dan rumus lama
    == rumus baru untuk SEMUA input, pendek maupun penuh. (Berbeda dengan
    bollinger/atr yang pembaginya memengaruhi hasil.) Tes ini mengunci
    kesetaraan itu supaya tidak ada yang 'memperbaiki' RSI secara keliru."""
    import random
    rnd = random.Random(11)
    for n in (1, 2, 3, 5, 14, 15, 50, 100):
        closes = [4000.0 + rnd.uniform(-50, 50) for _ in range(n)]
        assert se.rsi(closes) == old_rsi(closes)


# ─── MACD ───────────────────────────────────────────────────────────────────
@given(closes_st)
def test_macd_kembalikan_3_float(closes):
    line, sig, hist = se.macd(closes)
    assert all(isinstance(v, float) for v in (line, sig, hist))
    assert abs(hist - (line - sig)) < 1e-9


def test_macd_konstan_nol():
    assert se.macd([5000.0] * 60) == (0.0, 0.0, 0.0)


# ─── Bollinger ──────────────────────────────────────────────────────────────
@given(closes_st)
def test_bollinger_mid_adalah_mean_window(closes):
    window = closes[-20:]
    mid, up, lo = se.bollinger(closes)
    assert abs(mid - sum(window) / len(window)) < 1e-9
    assert lo <= mid <= up
    assert abs((up - mid) - (mid - lo)) < 1e-9  # simetris


def test_bollinger_kosong_raise():
    with pytest.raises(ValueError, match="minimal 1 close"):
        se.bollinger([])


@given(st.lists(st.floats(min_value=100.0, max_value=10000.0,
                          allow_nan=False, allow_infinity=False),
                min_size=20, max_size=120))
def test_bollinger_sama_dengan_rumus_lama_untuk_window_penuh(closes):
    a, b = se.bollinger(closes), old_bollinger(closes)
    assert all(abs(x - y) < 1e-9 for x, y in zip(a, b))


def test_bollinger_beda_dengan_rumus_lama_untuk_window_pendek():
    # Bug lama: 3 close mean 101 -> mid 303/20 = 15,15 (salah total).
    closes = [100.0, 102.0, 101.0]
    assert old_bollinger(closes)[0] == pytest.approx(15.15)
    assert se.bollinger(closes)[0] == pytest.approx(101.0)


# ─── ATR ────────────────────────────────────────────────────────────────────
@given(st.integers(min_value=1, max_value=100))
def test_atr_tidak_negatif_dan_nol_tanpa_tr(n):
    candles = make_candles(n, seed=n)
    assert se.atr(candles) >= 0.0
    assert se.atr([]) == 0.0
    assert se.atr(make_candles(1)) == 0.0


def test_atr_konstan_nol():
    flat = [{"open": "10", "high": "10", "low": "10", "close": "10"}] * 20
    assert se.atr(flat) == 0.0


@given(st.integers(min_value=15, max_value=100))
def test_atr_sama_dengan_rumus_lama_untuk_window_penuh(n):
    candles = make_candles(n, seed=n)
    assert abs(se.atr(candles) - old_atr(candles)) < 1e-9


def test_atr_beda_dengan_rumus_lama_untuk_window_pendek():
    # Bug lama: 2 candle (1 TR=5) -> 5/14 = 0,357; benar: 5/1 = 5.
    candles = [
        {"open": "100", "high": "100", "low": "100", "close": "100"},
        {"open": "100", "high": "105", "low": "100", "close": "104"},
    ]
    assert old_atr(candles) == pytest.approx(5 / 14)
    assert se.atr(candles) == pytest.approx(5.0)


@settings(max_examples=30)
@given(st.lists(st.floats(min_value=100.0, max_value=10000.0,
                          allow_nan=False, allow_infinity=False),
                min_size=1, max_size=30))
def test_indikator_tidak_crash_untuk_input_pendek(closes):
    # Invariant: tidak ada crash untuk input pendek (hasil boleh apa pun,
    # compute_signal yang menolak <50 candle — diuji di test_compute_signal).
    se.ema(closes, 9)
    se.rsi(closes)
    se.macd(closes)
    se.bollinger(closes)
    candles = [{"open": str(c), "high": str(c + 1), "low": str(c - 1),
                "close": str(c)} for c in closes]
    assert se.atr(candles) >= 0.0
    assert math.isfinite(se.rsi(closes))
