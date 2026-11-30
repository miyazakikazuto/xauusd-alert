"""Tests reachability sinyal v3.3 (PR #6).

v3.2: BUY/SELL hampir tidak pernah tercapai — skor maks 5/9 di 20.000
random walk + 1.160 window emas real (Yahoo GC=F daily 2021–2026), 0 sinyal.
Akarnya: fast-stack (price>EMA9>EMA21>EMA50) patah di tiap pullback,
sementara kredit timing (RSI dip / MACD positif) tidak pernah berbarengan
dalam satu window.

v3.3 mengubah cara skor dihitung — tren LAMBAT (EMA21 vs EMA50) sebagai
gerbang + kredit, RSI 45/55 + recovery +1, MACD turning +1, veto momentum
untuk kredit timing — sehingga sinyal tercapai pada setup koheren tapi
tetap jarang (orde beberapa persen) + tidak flip-flop. Tes-tes di sini
mengunci perilaku itu dengan data deterministik (tanpa network).
"""
import random

import pytest

import signal_engine as se

CFG = se.SYMBOLS["xau"]


def _series(closes):
    return [
        {"open": f"{c:.2f}", "high": f"{c + 3:.2f}", "low": f"{c - 3:.2f}",
         "close": f"{c:.2f}", "datetime": "2026-01-01 00:00:00"}
        for c in closes
    ]


def _uptrend(n=150, start=4000.0, step=6.0, seed=2):
    out, p, rnd = [], start, random.Random(seed)
    for _ in range(n):
        p += step + rnd.uniform(0, 1)
        out.append(p)
    return out


def _downtrend(n=150, start=4000.0, step=6.0, seed=2):
    out, p, rnd = [], start, random.Random(seed)
    for _ in range(n):
        p -= step + rnd.uniform(0, 1)
        out.append(p)
    return out


def _rolling_dirs(closes, window=100):
    return [
        se.compute_signal(CFG, _series(closes[i - window:i]))["direction"]
        for i in range(window, len(closes) + 1)
    ]


def test_buy_tercapai_pullback_dangkal():
    """Uptrend + koreksi dangkal 12x -3 + recovery: BUY muncul saat harga
    berbalik (bukan di dasar dip — di sana veto momentum memblokir RSI).
    Di v3.2 window ini mentok skor 5 dan tidak pernah BUY."""
    closes = _uptrend(150)
    p = closes[-1]
    for _ in range(12):
        p -= 3.0
        closes.append(p)
    for _ in range(12):
        p += 3.0
        closes.append(p)
    dirs = _rolling_dirs(closes)
    assert "BUY" in dirs
    # Tapi bukan spam: BUY hanya segelintir window di sekitar titik balik.
    assert dirs.count("BUY") < len(dirs) * 0.10


def test_sell_tercapai_rally_dalam_downtrend():
    """Kebalikan BUY: downtrend + rally 12x +3 + fade 12x -3 -> SELL muncul
    saat rally memudar (MACD berbalik negatif, RSI masih > 55)."""
    closes = _downtrend(150)
    p = closes[-1]
    for _ in range(12):
        p += 3.0
        closes.append(p)
    for _ in range(12):
        p -= 3.0
        closes.append(p)
    dirs = _rolling_dirs(closes)
    assert "SELL" in dirs
    assert dirs.count("SELL") < len(dirs) * 0.10


def test_tidak_flip_flop_di_sideways():
    """Sideways 300 candle, 5 seed: tidak ada satu pun flip langsung
    BUY -> SELL (atau sebaliknya) antar window berurutan. Sinyal boleh
    muncul di sideways (orde beberapa persen), tapi tidak boleh
    berbalik arah tiap run — itu alert spam."""
    for seed in (1, 2, 3, 4, 5):
        rnd = random.Random(seed)
        closes, p = [], 4000.0
        for _ in range(300):
            p += rnd.gauss(0, 5.0)
            p = 4000.0 + max(-40, min(40, p - 4000.0))
            closes.append(p)
        dirs = _rolling_dirs(closes)
        flips = sum(
            1 for a, b in zip(dirs, dirs[1:])
            if {a, b} == {"BUY", "SELL"})
        assert flips == 0, f"seed {seed}: {flips} flip langsung"


def test_veto_blokir_sell_di_tengah_rally():
    """Regresi temuan Yahoo (PR #6): SELL lama menembak di tengah rally
    vertikal — RSI > 55, harga di atas band atas, MACD hist sangat positif
    — hanya karena tren lambat masih 'down' (lagging). Fwd return 10 bar
    setelah SELL seperti itu malah +1,1% s.d. +5,8% (harga lanjut naik).
    Dengan veto momentum, setup ini harus WAIT, bukan SELL."""
    closes = _downtrend(90)
    p = closes[-1]
    for _ in range(5):
        p += 20.0
        closes.append(p)
    sig = se.compute_signal(CFG, _series(closes))
    closes_f = [float(c["close"]) for c in _series(closes)]
    _, bb_upper, bb_lower = se.bollinger(closes_f)
    pctb = (closes_f[-1] - bb_lower) / (bb_upper - bb_lower)
    # Kondisi jebakan terpenuhi semua: RSI overbought, harga di ujung atas
    # band (%B > 0,9), MACD hist sangat positif, tren lambat masih down...
    assert sig["rsi"] > 55
    assert pctb > 0.9
    assert sig["macd_hist"] > 0
    assert sig["ema21"] < sig["ema50"]  # tren lambat masih down
    # ...tapi SELL tidak terpicu karena momentum berlawanan (veto).
    assert sig["direction"] == "WAIT"
    assert sig["score_sell"] < 6


def test_tren_lambat_memberi_kredit_saat_pullback():
    """Di ujung dip 12x -3: fast-stack sudah patah (trend_bias netral)
    tapi EMA21 masih di atas EMA50 — kredit tren +3 dari tren lambat
    tetap ada, sehingga score_buy = 3 (bukan 1 seperti v3.2: EMA 1 +
    RSI 2 yang di-veto). RSI dip di dasar tidak dihitung karena veto
    momentum (hist masih jatuh) — beli pisau jatuh dicegah."""
    closes = _uptrend(90)
    p = closes[-1]
    for _ in range(12):
        p -= 3.0
        closes.append(p)
    sig = se.compute_signal(CFG, _series(closes))
    assert sig["trend_bias"] == "neutral"
    assert sig["ema21"] > sig["ema50"]
    assert sig["rsi"] < 40
    assert sig["score_buy"] == 3


def test_macd_turning_memberi_poin():
    """Satu candle setelah dasar dip: BUY dengan skor 6 — slow 3 + RSI 2
    + MACD turning 1. Histogram masih negatif (kredit penuh +2 mustahil)
    dan harga tidak menyentuh band bawah (BB 0), jadi poin ke-6 hanya
    bisa datang dari turning. Regresi bug v3.3-awal: turning yang ditulis
    sebagai `elif` sesudah cabang MACD penuh tidak pernah tercapai,
    karena hist>0 / hist<0 selalu mengaktifkan salah satu cabang penuh."""
    closes = _uptrend(90)
    p = closes[-1]
    for _ in range(12):
        p -= 3.0
        closes.append(p)
    p += 3.0
    closes.append(p)
    sig = se.compute_signal(CFG, _series(closes))
    assert sig["direction"] == "BUY"
    assert sig["score_buy"] == 6
    assert sig["macd_hist"] < 0  # kredit penuh mustahil di sini
    assert sig["price"] > sig["bb_lower"]  # BB tidak menyentuh


def test_rsi_recovery_memberi_poin():
    """Window emas real (Yahoo GC=F daily, 100 candle terakhir berakhir
    2022-05-17): BUY skor 6 dengan komposisi slow 3 + MACD penuh 2 +
    RSI recovery 1. RSI 45,97 (di [45, 50], naik dari 41,8), hist +0,54,
    %B 0,51 (BB tidak menyumbang). Tanpa recovery, skor ini 5 -> WAIT.
    Data di-embed supaya tes tidak butuh network."""
    closes = [
        1686.0, 1677.5, 1677.0, 1648.9, 1664.0, 1655.8, 1634.2, 1636.8,
        1656.3, 1654.1, 1658.0, 1669.2, 1665.6, 1644.8, 1640.7, 1649.7,
        1650.0, 1630.9, 1676.6, 1680.5, 1716.0, 1713.7, 1753.7, 1769.4,
        1776.9, 1776.8, 1775.8, 1763.0, 1754.4, 1739.6, 1739.9, 1745.6,
        1754.0, 1740.3, 1748.4, 1746.0, 1815.2, 1809.6, 1781.3, 1782.4,
        1798.0, 1801.5, 1810.7, 1792.3, 1825.5, 1818.7, 1787.8, 1800.2,
        1797.7, 1825.4, 1825.4, 1795.3, 1804.2, 1823.1, 1815.8, 1826.0,
        1826.2, 1846.1, 1859.0, 1840.6, 1869.7, 1877.8, 1876.5, 1878.9,
        1898.8, 1921.7, 1909.9, 1907.0, 1923.9, 1928.2, 1928.6, 1935.4,
        1942.6, 1930.0, 1929.4, 1922.9, 1929.5, 1942.8, 1930.8, 1876.6,
        1879.5, 1884.8, 1890.7, 1878.5, 1874.5, 1863.5, 1865.4, 1845.3,
        1851.8, 1850.2, 1842.5, 1841.5, 1826.8, 1817.1, 1824.9, 1836.7,
        1845.4, 1840.5, 1854.6, 1854.6,
    ]
    assert len(closes) == 100
    sig = se.compute_signal(CFG, _series(closes))
    assert sig["direction"] == "BUY"
    assert sig["score_buy"] == 6
    assert 45 <= sig["rsi"] <= 50
    assert sig["macd_hist"] > 0
