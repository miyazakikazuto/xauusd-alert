"""
Multi-Asset Signal Engine v3.2
- v2.0: state persistence via Gist, anti-spam logic
- v3.0: tambah --mode daily-summary untuk rekap harian jam 21:00 UTC
- v3.1: config-driven multi-symbol (XAU/USD + BTC/USD via Binance),
        per-symbol ATR multiplier, per-symbol Gist state key,
        24/7 market hours untuk crypto
- v3.2: INTERVAL 5min → 15min (latensi cron ±10 menit membuat M5 tidak
        andal — window trigger bisa melompati satu candle penuh di M5,
        tapi masih di dalam satu candle yang sama di M15); RSI & Bollinger
        Bands diubah dari sinyal kontrarian independen menjadi timing
        signal yang di-gate oleh trend_bias (EMA9/21/50) — mencegah
        sistem "menangkap pisau jatuh" (mis. BUY saat RSI oversold di
        tengah downtrend kuat). Lihat README bagian "Aturan Entry" untuk
        spesifikasi skor lengkap — kode ini WAJIB selalu match dengan
        spek di README tersebut.
- v3.3: skor dihitung dari tren LAMBAT (EMA21 vs EMA50), bukan fast-stack
        — fast-stack patah di tiap pullback sehingga BUY/SELL tidak pernah
        tercapai (skor maks 5/9; 0 sinyal di 20.000 random walk + 1.160
        window emas real). RSI 40/60 -> 45/55 + kredit recovery +1, MACD
        turning +1, veto momentum untuk kredit timing. Threshold tetap 6,
        anti-spam tidak berubah.
"""

import os
import re
import sys
import json
import time
import argparse
import html
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone, timedelta

# ─── TIMEZONE ─────────────────────────────────────────────────────────────────
WIB = timezone(timedelta(hours=7))

def now_wib() -> datetime:
    return datetime.now(WIB)


# ─── TRADING DAY (cutoff 04:00 WIB, mengikuti London Close) ───────────────────
DAILY_CUTOFF_HOUR = 4  # 04:00 WIB

def trading_day_key(dt_wib: datetime) -> str:
    """
    Key 'hari trading': dimulai jam 04:00 WIB, berakhir 03:59 WIB besok.
    Contoh: entry jam 00:01-03:59 WIB masuk ke trading day KEMARIN
    (karena trading day kemarin belum ditutup, masih berjalan sampai jam 04:00).
    Entry jam 04:00 WIB ke atas masuk ke trading day HARI INI (baru mulai).
    """
    cutoff_today = dt_wib.replace(hour=DAILY_CUTOFF_HOUR, minute=0, second=0, microsecond=0)
    if dt_wib < cutoff_today:
        trading_date = dt_wib.date() - timedelta(days=1)
    else:
        trading_date = dt_wib.date()
    return trading_date.strftime("%Y-%m-%d")


def just_closed_trading_day(dt_wib: datetime) -> str:
    """
    Dipakai khusus saat run_daily_summary (dijadwalkan ~04:00 WIB / 21:00 UTC).
    Return key trading day yang BARU SAJA DITUTUP (mulai kemarin jam 04:00,
    berakhir hari ini jam 04:00) — bukan trading day yang baru saja dimulai.
    """
    return (dt_wib.date() - timedelta(days=1)).strftime("%Y-%m-%d")


# ─── CONFIG (SECRETS) ──────────────────────────────────────────────────────────
# Dibaca dengan .get() supaya secret yang hilang dilaporkan jelas oleh
# _require_secrets() di main() (bukan crash KeyError saat import).
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID")
TWELVEDATA_API_KEY = os.environ.get("TWELVEDATA_API_KEY")
STATE_GIST_ID      = os.environ.get("STATE_GIST_ID")
GH_PAT_GIST        = os.environ.get("GH_PAT_GIST")


def _scrub_secrets(text: str) -> str:
    """Hapus nilai secret yang mungkin nyangkut di pesan error.

    Pesan exception dari `requests` bisa berisi URL lengkap — termasuk
    `apikey=` TwelveData dan token bot di URL Telegram. Bersihkan dulu
    sebelum teks itu masuk log atau pesan Telegram.
    """
    text = re.sub(r"apikey=[^&\s\"']+", "apikey=<hidden>", text)
    text = re.sub(r"(api\.telegram\.org/bot)[^/\s\"']+", r"\1<hidden>", text)
    text = re.sub(r"(Bearer\s+)\S+", r"\1<hidden>", text)
    return text


def _require_secrets():
    """Pastikan semua secret ter-set. Raise dengan NAMA secret yang hilang
    (bukan nilainya) supaya penyebabnya langsung ketahuan di log/alert."""
    missing = [
        name for name, val in (
            ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
            ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID),
            ("TWELVEDATA_API_KEY", TWELVEDATA_API_KEY),
            ("STATE_GIST_ID", STATE_GIST_ID),
            ("GH_PAT_GIST", GH_PAT_GIST),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            "Secret GitHub Actions belum di-set: " + ", ".join(missing)
        )

INTERVAL   = "15min"
EMA_FAST   = 9
EMA_MID    = 21
EMA_SLOW   = 50
RSI_PERIOD = 14
SCORE_THRESHOLD = 6
# v3.3 — ambang timing (diukur, lihat PR #6): RSI dip/rally 45/55 (dulu
# 40/60 — pullback uptrend umumnya bottom di 40–50).
RSI_DIP_MAX   = 45
RSI_RALLY_MIN = 55
# Sinyal hanya valid kalau semua indikator punya window penuh — yang paling
# panjang adalah EMA50. Di bawah ini compute_signal menolak data pendek
# (dulu: diam-diam menghitung dengan angka yang salah / crash IndexError).
MIN_CANDLES = EMA_SLOW

# ─── CONFIG (PER-SYMBOL) ────────────────────────────────────────────────────────
# Setiap symbol punya: parameter TwelveData, nama file Gist sendiri (state +
# history terpisah supaya tidak saling timpa di Gist yang sama), ATR multiplier
# sendiri (BTC lebih volatile → SL lebih lebar), threshold anti-spam sendiri,
# dan flag trades_24_7 (BTC tidak libur weekend/jam market seperti forex/gold).
SYMBOLS = {
    "xau": {
        "td_symbol":            "XAU/USD",
        "td_exchange":          None,
        "display":              "XAU/USD",
        "asset_emoji":          "🥇",
        "gist_state":           "xauusd_state.json",
        "gist_history":         "xauusd_daily_history.json",
        "atr_sl_mult":          1.5,
        "atr_tp_mult":          3.0,
        "price_move_threshold": 5.0,
        "trades_24_7":          False,
    },
    "btc": {
        "td_symbol":            "BTC/USD",
        "td_exchange":          "Binance",
        "display":              "BTC/USD",
        "asset_emoji":          "₿",
        "gist_state":           "btcusd_state.json",
        "gist_history":         "btcusd_daily_history.json",
        "atr_sl_mult":          2.5,
        "atr_tp_mult":          3.0,
        "price_move_threshold": 50.0,
        "trades_24_7":          True,
    },
}


def get_symbol_config(symbol_key: str) -> dict:
    if symbol_key not in SYMBOLS:
        raise ValueError(f"Unknown symbol '{symbol_key}'. Pilihan: {list(SYMBOLS.keys())}")
    return SYMBOLS[symbol_key]


# ─── HTTP (stdlib, tanpa dependency eksternal) ────────────────────────────────
# Dulu pakai `requests` (butuh `pip install` di tiap run Actions — terukur
# ~6,6 detik untuk fresh install tanpa cache). Sekarang urllib stdlib: nol
# dependency, tidak ada lagi step pip install di workflow.
# Antarmuka di bawah meniru subset requests yang dipakai engine ini
# (status_code / text / json() / raise_for_status), supaya call site
# tidak berubah maknanya.
class HTTPError(Exception):
    """HTTP error dengan status code (pengganti requests.exceptions.HTTPError)."""
    def __init__(self, status: int, body: str = ""):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status_code = status
        self.body = body


class HTTPTimeout(Exception):
    """Timeout / koneksi putus (pengganti requests Timeout)."""
    pass


class HTTPConnectionError(Exception):
    """Gagal koneksi (pengganti requests ConnectionError)."""
    pass


class _Response:
    """Respons HTTP minimal ala requests.Response."""
    def __init__(self, status: int, body: bytes):
        self.status_code = status
        self._body = body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(self.status_code, self.text)


def _http(method: str, url: str, headers=None, json_body=None,
          params=None, timeout: int = 10) -> _Response:
    """Satu request HTTP. HTTP 4xx/5xx TIDAK raise di sini (seperti
    requests.get biasa) — pemanggil yang memutuskan via raise_for_status()
    atau cek status_code. Timeout/koneksi putus raise HTTPTimeout /
    HTTPConnectionError."""
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    data = None
    hdrs = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _Response(resp.status, resp.read())
    except urllib.error.HTTPError as e:
        # HTTPError adalah subclass URLError — tangkap dulu, kembalikan
        # sebagai respons supaya pemanggil bisa cek status_code-nya.
        try:
            body = e.read()
        except Exception:
            body = b""
        return _Response(e.code, body)
    except urllib.error.URLError as e:
        reason = e.reason
        if isinstance(reason, TimeoutError) or "timed out" in str(reason):
            raise HTTPTimeout(str(e)) from e
        raise HTTPConnectionError(str(e)) from e
    except TimeoutError as e:
        raise HTTPTimeout(str(e)) from e


# ─── GIST HELPERS ─────────────────────────────────────────────────────────────
def _gist_headers():
    return {
        "Authorization": f"Bearer {GH_PAT_GIST}",
        "Accept": "application/vnd.github.v3+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _gist_raise_for_status(r, action: str):
    """raise_for_status dengan pesan jelas saat token Gist bermasalah.
    401 hampir pasti berarti GH_PAT_GIST expired / tidak punya akses —
    sebut itu secara eksplisit, tanpa pernah mencetak tokennya."""
    try:
        r.raise_for_status()
    except HTTPError as e:
        if r.status_code == 401:
            raise RuntimeError(
                f"Gist API 401 Unauthorized saat {action} — secret GH_PAT_GIST "
                "kemungkinan expired atau tidak punya akses ke gist ini. "
                "Buat PAT baru (scope gist) dan update secret GH_PAT_GIST."
            ) from e
        raise


def gist_read(filename: str) -> dict:
    """Baca satu file dari Gist, return {} jika tidak ada atau parse error.

    Pakai field `content` dari respons API kalau ada — GitHub menyertakan
    isi file kecil di respons ini, jadi hemat 1 request ke raw_url per
    baca (terukur: 1 round-trip ~0,35 detik). Fallback ke raw_url kalau
    content tidak ada / terpotong (file besar)."""
    url = f"https://api.github.com/gists/{STATE_GIST_ID}"
    r = _http("GET", url, headers=_gist_headers(), timeout=10)
    _gist_raise_for_status(r, "baca gist")
    files = r.json().get("files", {})
    if filename not in files:
        return {}
    entry = files[filename]
    if not entry.get("truncated") and "content" in entry:
        raw = entry["content"]
    else:
        raw_url = entry["raw_url"]
        r2 = _http("GET", raw_url, timeout=10)
        raw = r2.text
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    # File Gist ditulis bot sendiri, tapi isinya bisa rusak (edit manual).
    # Kalau JSON-nya valid tapi bukan object, perlakukan sebagai kosong —
    # pemanggil sudah punya default untuk {}.
    return data if isinstance(data, dict) else {}


def _gist_patch(payload: dict):
    """Satu PATCH ke Gist, retry sekali jika 409 Conflict."""
    url = f"https://api.github.com/gists/{STATE_GIST_ID}"
    for attempt in range(2):
        r = _http("PATCH", url, headers=_gist_headers(), json_body=payload, timeout=10)
        if r.status_code == 409 and attempt == 0:
            print(f"Gist 409 conflict — retry setelah 2 detik...")
            time.sleep(2)
            continue
        _gist_raise_for_status(r, "tulis gist")
        break


def gist_write(filename: str, data: dict):
    """Tulis / update satu file di Gist. Retry sekali jika 409 Conflict."""
    _gist_patch({"files": {filename: {"content": json.dumps(data, indent=2)}}})


def gist_write_multi(files: dict):
    """Tulis beberapa file ke Gist dalam SATU request (hindari 409 race condition).
    files = {filename: data_dict, ...}
    """
    _gist_patch({
        "files": {
            fname: {"content": json.dumps(fdata, indent=2)}
            for fname, fdata in files.items()
        }
    })


# ─── TELEGRAM ────────────────────────────────────────────────────────────────
def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    r = _http("POST", url, json_body=payload, timeout=10)
    r.raise_for_status()
    return r.json()


# ─── ERROR ALERT ──────────────────────────────────────────────────────────────
def _send_error_alert(mode: str, symbol_key: str, exc: BaseException):
    """Kirim alert error singkat ke Telegram saat engine gagal.

    Isi: mode, symbol, tipe + pesan exception (sudah di-scrub dari secret).
    Kalau pengiriman alert-nya sendiri gagal, jangan lempar exception baru —
    cukup tulis ke log supaya exit code asli tetap 1.
    """
    try:
        text = (
            f"🚨 <b>XAU Alert — Error</b>\n"
            f"Mode: {mode} | Symbol: {symbol_key}\n"
            # Escape HTML: pesan exception bisa berisi <, >, & (mis. URL
            # dengan & atau potongan JSON) — tanpa escape, Telegram menolak
            # pesan (parse_mode HTML, 400) dan alert errornya hilang.
            f"Error: {type(exc).__name__}: {html.escape(_scrub_secrets(str(exc)))}"
        )
        send_telegram(text)
        print("[error-alert] Alert error terkirim ke Telegram")
    except Exception as e:
        print(f"[error-alert] Gagal kirim alert error: "
              f"{type(e).__name__}: {_scrub_secrets(str(e))}")


# ─── MARKET DATA ──────────────────────────────────────────────────────────────
def fetch_ohlcv(cfg: dict, outputsize=100) -> list[dict]:
    """Ambil candle dari TwelveData dengan retry untuk error transient.

    Retry 3x (backoff 2 detik, 4 detik) untuk: HTTP 429, HTTP 5xx,
    timeout, koneksi putus, dan respons bukan JSON. Error 4xx lain dan
    respons error TwelveData yang bukan rate-limit langsung gagal —
    retry tidak akan membantu.
    """
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": cfg["td_symbol"],
        "interval": INTERVAL,
        "outputsize": outputsize,
        "apikey": TWELVEDATA_API_KEY,
    }
    if cfg.get("td_exchange"):
        params["exchange"] = cfg["td_exchange"]

    last_error = None
    for attempt in range(1, 4):
        try:
            r = _http("GET", url, params=params, timeout=15)
            if r.status_code == 429 or r.status_code >= 500:
                last_error = RuntimeError(
                    f"TwelveData HTTP {r.status_code} [{cfg['display']}]"
                )
            else:
                r.raise_for_status()
                try:
                    data = r.json()
                except ValueError as e:
                    last_error = RuntimeError(
                        f"TwelveData respons bukan JSON [{cfg['display']}]: {e}"
                    )
                    data = None
                if data is not None:
                    if "values" in data:
                        # Diurutkan dari terlama ke terbaru
                        candles = list(reversed(data["values"]))
                        _validate_candles(candles, cfg)
                        return candles
                    code = data.get("code", "?")
                    message = data.get("message", data)
                    if str(code) == "429":
                        last_error = RuntimeError(
                            f"TwelveData rate limit [{cfg['display']}]: {message}"
                        )
                    else:
                        raise ValueError(
                            f"TwelveData error [{cfg['display']}]: "
                            f"code={code} message={message}"
                        )
        except (HTTPTimeout, HTTPConnectionError) as e:
            last_error = e
        if attempt < 3:
            wait = 2 * attempt
            print(f"[{cfg['display']}] TwelveData percobaan {attempt}/3 gagal "
                  f"({type(last_error).__name__}), retry dalam {wait} detik...")
            time.sleep(wait)
    raise RuntimeError(
        f"TwelveData gagal setelah 3 percobaan [{cfg['display']}]: {last_error}"
    ) from last_error


# ─── INDICATORS ───────────────────────────────────────────────────────────────
# Pembagi memakai JUMLAH SAMPEL AKTUAL, bukan period penuh. Untuk bollinger
# dan atr hasilnya IDENTIK dengan rumus lama untuk window penuh, dan benar
# untuk window pendek (rumus lama diam-diam salah, mis. bollinger membagi
# 20 padahal cuma ada 3 close). Untuk rsi pembaginya saling meniadakan
# (RS = rasio gain/loss), jadi hasilnya sama persis dengan rumus lama untuk
# semua input — diseragamkan demi konsistensi. compute_signal menolak input
# < MIN_CANDLES, jadi perbaikan ini hanya berpengaruh pada pemanggilan
# langsung dengan data pendek.
def ema(closes: list[float], period: int) -> list[float]:
    if not closes:
        raise ValueError("ema butuh minimal 1 close")
    k = 2 / (period + 1)
    result = [closes[0]]
    for price in closes[1:]:
        result.append(price * k + result[-1] * (1 - k))
    return result


def rsi(closes: list[float], period: int = 14) -> float:
    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    window = deltas[-period:]
    if not window:
        return 100.0
    gains  = [d if d > 0 else 0 for d in window]
    losses = [-d if d < 0 else 0 for d in window]
    n = len(window)
    avg_gain = sum(gains) / n
    avg_loss = sum(losses) / n
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def macd(closes: list[float]):
    fast = ema(closes, 12)
    slow = ema(closes, 26)
    macd_line = [f - s for f, s in zip(fast, slow)]
    signal    = ema(macd_line, 9)
    hist      = macd_line[-1] - signal[-1]
    return macd_line[-1], signal[-1], hist


def bollinger(closes: list[float], period: int = 20):
    window = closes[-period:]
    if not window:
        raise ValueError("bollinger butuh minimal 1 close")
    n = len(window)
    mid = sum(window) / n
    std = (sum((x - mid) ** 2 for x in window) / n) ** 0.5
    return mid, mid + 2 * std, mid - 2 * std


def atr(candles: list[dict], period: int = 14) -> float:
    trs = []
    for i in range(1, len(candles)):
        h = float(candles[i]["high"])
        l = float(candles[i]["low"])
        pc = float(candles[i - 1]["close"])
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    window = trs[-period:]
    if not window:
        return 0.0
    return sum(window) / len(window)


def _validate_candles(candles: list, cfg: dict):
    """Pastikan tiap candle TwelveData punya OHLC numerik. Tanpa ini, candle
    cacat baru ketahuan jauh di dalam compute_signal sebagai KeyError yang
    samar — di sini pesannya langsung menyebut candle yang bermasalah."""
    for c in candles:
        if not isinstance(c, dict):
            raise ValueError(
                f"TwelveData candle bukan object [{cfg['display']}]: {c!r}")
        for k in ("open", "high", "low", "close"):
            try:
                float(c[k])
            except (KeyError, TypeError, ValueError):
                raise ValueError(
                    f"TwelveData candle tidak valid [{cfg['display']}]: "
                    f"key {k} hilang/bukan angka: {c!r}")


# ─── SCORING ──────────────────────────────────────────────────────────────────
def compute_signal(cfg: dict, candles: list[dict]) -> dict:
    if len(candles) < MIN_CANDLES:
        # Dulu: candle kosong -> IndexError di ema(); candle 1-49 -> sinyal
        # dihitung dari indikator yang belum punya window penuh (EMA50,
        # RSI, Bollinger semuanya bias). Sekarang gagal dengan pesan jelas
        # supaya masuk alert error Telegram (PR #4), bukan sinyal sampah.
        raise ValueError(
            f"Butuh minimal {MIN_CANDLES} candle untuk sinyal yang valid, "
            f"dapat {len(candles)} — TwelveData mungkin mengembalikan data "
            "tidak lengkap."
        )
    closes = [float(c["close"]) for c in candles]
    price  = closes[-1]

    ema9_vals  = ema(closes, EMA_FAST)
    ema21_vals = ema(closes, EMA_MID)
    ema50_vals = ema(closes, EMA_SLOW)

    ema9  = ema9_vals[-1]
    ema21 = ema21_vals[-1]
    ema50 = ema50_vals[-1]

    rsi_val = rsi(closes, RSI_PERIOD)
    rsi_prev = rsi(closes[:-1], RSI_PERIOD)
    macd_line, macd_signal, macd_hist = macd(closes)
    _, _, macd_hist_prev = macd(closes[:-1])
    bb_mid, bb_upper, bb_lower = bollinger(closes)
    atr_val = atr(candles)

    score_buy  = 0
    score_sell = 0

    # ─── TREND BIAS (gerbang arah) ──────────────────────────────────────────
    # trend_bias dihitung SEKALI dari EMA stack, lalu dipakai sebagai gate
    # untuk RSI & Bollinger di bawah. Ini satu-satunya sumber kebenaran arah
    # trend — jangan duplikasi logika "naik/turun" di indikator lain.
    if price > ema9 > ema21 > ema50:
        trend_bias = "up"
    elif price < ema9 < ema21 < ema50:
        trend_bias = "down"
    else:
        trend_bias = "neutral"

    # ─── TREND (v3.3): tren LAMBAT (EMA21 vs EMA50) sebagai gerbang + kredit ──
    # Bukti ukur (PR #6): fast-stack (price>EMA9>EMA21>EMA50) patah di tiap
    # pullback — pullback yang koheren justru kehilangan kredit tren +3 dan
    # gerbang RSI/BB tepat saat sinyal dibutuhkan, sehingga skor maks mentok
    # 5/9 (20.000 random walk + 1.160 window emas real 2021–2026: 0 BUY/SELL).
    # Tren lambat bertahan melewati pullback normal (EMA21 vs EMA50 = tren
    # ~5–12 jam di M15), jadi dipakai untuk kredit + gerbang. trend_bias
    # (fast-stack) TETAP dihitung dan ditampilkan apa adanya — hanya tidak
    # lagi dipakai sebagai gerbang scoring.
    slow_up   = ema21 > ema50
    slow_down = ema21 < ema50

    # ─── VETO MOMENTUM (v3.3): kredit timing RSI/BB hanya dihitung kalau
    # momentum (MACD histogram) tidak bergerak melawan arahnya ─────────────
    # Bukti ukur: SELL lama menembak di tengah rally vertikal (RSI 70+,
    # harga di atas band atas, MACD hist +50) hanya karena tren lambat masih
    # "down" — fwd return 10 bar setelah SELL malah +1,1% s.d. +5,8% (harga
    # lanjut naik). Veto lunak: BUY butuh hist >= 0 ATAU hist sedang naik;
    # SELL butuh hist <= 0 ATAU hist sedang turun. Veto tidak berlaku untuk
    # kredit MACD sendiri (MACD sudah mengukur arah momentum).
    mom_ok_buy  = macd_hist >= 0 or macd_hist > macd_hist_prev
    mom_ok_sell = macd_hist <= 0 or macd_hist < macd_hist_prev

    # Kredit tren (maks 3, dari tren lambat; +1 parsial kalau tren lambat
    # datar tapi EMA9 sudah di atas/di bawah EMA21).
    if slow_up:
        score_buy += 3
    elif slow_down:
        score_sell += 3
    elif ema9 > ema21:
        score_buy += 1
    elif ema9 < ema21:
        score_sell += 1

    # RSI — TIMING signal, di-gate tren lambat + veto momentum.
    # Ambang dilonggarkan 40/60 -> 45/55: pullback di dalam uptrend
    # umumnya bottom di RSI 40–50, bukan < 40. Kredit recovery +1 untuk
    # RSI yang sedang berbalik (45–50 naik / 50–55 turun) — jembatan
    # timing antara RSI dip dan MACD yang lag ~5 candle.
    if rsi_val < RSI_DIP_MAX and slow_up and mom_ok_buy:
        score_buy += 2
    elif rsi_val > RSI_RALLY_MIN and slow_down and mom_ok_sell:
        score_sell += 2
    elif RSI_DIP_MAX <= rsi_val <= 50 and rsi_val > rsi_prev \
            and slow_up and mom_ok_buy:
        score_buy += 1
    elif 50 <= rsi_val <= RSI_RALLY_MIN and rsi_val < rsi_prev \
            and slow_down and mom_ok_sell:
        score_sell += 1

    # MACD — konfirmasi momentum, tidak di-gate tren (independen by design).
    # v3.3: kredit turning +1 kalau histogram sedang berbalik arah ke sisi
    # yang sama dengan tren lambat — tapi HANYA kalau sisi itu belum dapat
    # kredit penuh. (Pelajaran dari pengukuran: turning yang ditulis
    # sebagai `elif` sesudah cabang penuh tidak pernah tercapai, karena
    # hist>0 / hist<0 selalu mengaktifkan salah satu cabang penuh. Turning
    # yang ditumpuk di atas kredit penuh juga salah: uptrend biasa jadi
    # 3+2+1 = 6 dan menembak tiap bar.)
    macd_buy_full = macd_line > macd_signal and macd_hist > 0
    macd_sell_full = macd_line < macd_signal and macd_hist < 0
    if macd_buy_full:
        score_buy += 2
    elif macd_sell_full:
        score_sell += 2
    if not macd_buy_full and macd_hist > macd_hist_prev and slow_up:
        score_buy += 1
    if not macd_sell_full and macd_hist < macd_hist_prev and slow_down:
        score_sell += 1

    # Bollinger Bands — TIMING signal, di-gate tren lambat + veto momentum.
    # v3.3: sentuhan band tetap +2 (bukan %B parsial — %B diuji dan
    # ditolak: setelah kredit MACD-turning diperbaiki, %B tidak lagi
    # menambah apa pun selain noise di sideways; lihat PR #6).
    if price <= bb_lower and slow_up and mom_ok_buy:
        score_buy += 2
    elif price >= bb_upper and slow_down and mom_ok_sell:
        score_sell += 2

    # Determine signal
    if score_buy >= SCORE_THRESHOLD:
        direction = "BUY"
        score = score_buy
    elif score_sell >= SCORE_THRESHOLD:
        direction = "SELL"
        score = score_sell
    else:
        direction = "WAIT"
        score = max(score_buy, score_sell)

    sl = atr_val * cfg["atr_sl_mult"]
    tp = atr_val * cfg["atr_tp_mult"]

    return {
        "direction": direction,
        "trend_bias": trend_bias,
        "score": score,
        "score_buy": score_buy,
        "score_sell": score_sell,
        "price": round(price, 2),
        "rsi": round(rsi_val, 2),
        "ema9": round(ema9, 2),
        "ema21": round(ema21, 2),
        "ema50": round(ema50, 2),
        "macd_hist": round(macd_hist, 4),
        "bb_upper": round(bb_upper, 2),
        "bb_lower": round(bb_lower, 2),
        "atr": round(atr_val, 2),
        "sl": round(sl, 2),
        "tp": round(tp, 2),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ─── ALERT SIGNAL (mode default) ──────────────────────────────────────────────
def _normalize_state(state, cfg: dict) -> dict:
    """Validasi state anti-spam dari Gist. State ditulis bot sendiri, tapi
    isinya bisa rusak (edit manual / file korup): bukan dict, direction
    tidak dikenal, atau entry_price bukan angka. Dulu itu crash run_alert
    (AttributeError/TypeError) sehingga tidak ada alert sama sekali.
    Sekarang: pakai default aman + tulis peringatan ke log."""
    if not isinstance(state, dict):
        print(f"[{cfg['display']}] State Gist rusak (bukan object) — pakai default")
        return {}
    clean = dict(state)
    direction = clean.get("direction", "WAIT")
    if direction not in ("BUY", "SELL", "WAIT"):
        print(f"[{cfg['display']}] State Gist rusak (direction {direction!r}) — pakai WAIT")
        clean["direction"] = "WAIT"
    entry = clean.get("entry_price")
    if entry is None:
        clean.pop("entry_price", None)
    elif isinstance(entry, bool) or not isinstance(entry, (int, float)):
        print(f"[{cfg['display']}] State Gist rusak (entry_price {entry!r}) — pakai harga sekarang")
        clean.pop("entry_price", None)
    return clean


def run_alert(cfg: dict):
    now_utc = datetime.now(timezone.utc)

    if not cfg["trades_24_7"]:
        if now_utc.weekday() >= 5:
            print(f"[{cfg['display']}] Weekend — skip")
            return
        if not (7 <= now_utc.hour < 21):
            print(f"[{cfg['display']}] Outside market hours — skip")
            return

    candles = fetch_ohlcv(cfg, 100)
    sig     = compute_signal(cfg, candles)
    state   = _normalize_state(gist_read(cfg["gist_state"]), cfg)

    prev_direction = state.get("direction", "WAIT")
    prev_entry     = state.get("entry_price", sig["price"])

    direction_changed = sig["direction"] != prev_direction
    price_moved       = abs(sig["price"] - prev_entry) >= cfg["price_move_threshold"]
    has_signal        = sig["direction"] in ("BUY", "SELL")

    should_alert = has_signal and (direction_changed or price_moved)

    # Timestamp WIB untuk display
    wib_now = now_wib()
    wib_time_str = wib_now.strftime("%H:%M")

    if should_alert:
        emoji = "🟢" if sig["direction"] == "BUY" else "🔴"
        msg = (
            f"{emoji} {cfg['asset_emoji']} <b>{cfg['display']} Signal: {sig['direction']}</b>\n"
            f"━━━━━━━━━━━━━━\n"
            f"💰 Price : <b>${sig['price']}</b>\n"
            f"📊 Score : {sig['score']}/10\n"
            f"🧭 Trend : {sig['trend_bias']}\n"
            f"📈 RSI   : {sig['rsi']}\n"
            f"📉 MACD  : {sig['macd_hist']:+.4f}\n"
            f"━━━━━━━━━━━━━━\n"
            f"🛡️ SL    : ${round(sig['price'] - sig['sl'], 2) if sig['direction']=='BUY' else round(sig['price'] + sig['sl'], 2)}\n"
            f"🎯 TP    : ${round(sig['price'] + sig['tp'], 2) if sig['direction']=='BUY' else round(sig['price'] - sig['tp'], 2)}\n"
            f"⏰ {wib_time_str} WIB"
        )
        send_telegram(msg)
        print(f"[{cfg['display']}] Alert sent: {sig['direction']} @ {sig['price']}")

    else:
        print(f"[{cfg['display']}] No alert: {sig['direction']} score={sig['score']} price={sig['price']}")

    # SL/TP dalam bentuk price level aktual (bukan jarak ATR mentah), sama
    # seperti yang ditampilkan di pesan Telegram — biar konsisten untuk audit.
    if sig["direction"] == "BUY":
        sl_price = round(sig["price"] - sig["sl"], 2)
        tp_price = round(sig["price"] + sig["tp"], 2)
    elif sig["direction"] == "SELL":
        sl_price = round(sig["price"] + sig["sl"], 2)
        tp_price = round(sig["price"] - sig["tp"], 2)
    else:
        sl_price = None
        tp_price = None

    # ✅ FIX 409: Gabung state + history dalam SATU gist_write_multi call
    new_state = {
        "direction": sig["direction"],
        "entry_price": sig["price"] if should_alert else prev_entry,
        "score": sig["score"],
        "sl": sl_price,
        "tp": tp_price,
        "time": wib_now.strftime("%Y-%m-%d %H:%M") + " WIB",
        "alerted": should_alert,
    }
    updated_history = _build_history_update(cfg, sig, alerted=should_alert)

    if updated_history is not None:
        # Tulis state + history sekaligus → satu PATCH request
        gist_write_multi({
            cfg["gist_state"]: new_state,
            cfg["gist_history"]: updated_history,
        })
    else:
        # History di-throttle, tulis state saja
        gist_write(cfg["gist_state"], new_state)


# ─── HISTORY HELPER ───────────────────────────────────────────────────────────
def _build_history_update(cfg: dict, sig: dict, alerted: bool) -> dict | None:
    """
    Bangun dict history yang sudah diupdate.
    Return None jika throttled (tidak perlu write).
    Timestamp disimpan dalam WIB.
    """
    now_utc = datetime.now(timezone.utc)

    if not alerted:
        # Throttle: simpan tiap 10 menit (menit 0,10,20,30,40,50)
        if now_utc.minute % 10 not in range(0, 3):
            print(f"[{cfg['display']}] History throttled (non-alert) — skip write")
            return None

    wib_now    = now_utc.astimezone(WIB)
    today      = trading_day_key(wib_now)         # key trading day (cutoff 04:00 WIB)
    time_str   = wib_now.strftime("%H:%M")         # jam WIB

    history = gist_read(cfg["gist_history"])

    if today not in history:
        history[today] = []

    history[today].insert(0, {
        "time": time_str,
        "direction": sig["direction"],
        "trend_bias": sig["trend_bias"],
        "price": sig["price"],
        "score": sig["score"],
        "rsi": sig["rsi"],
        "sl": sig["sl"],
        "tp": sig["tp"],
        "alerted": alerted,
    })

    # Newest-first: entry terbaru selalu di index 0. Ambil N TERBARU
    # (bukan N terakhir dari urutan lama) → slice dari depan.
    # Trading day sekarang 24 jam penuh (04:00 WIB -> 04:00 WIB besok).
    # Non-alert history di-throttle ~tiap 10 menit -> ±144 entri/hari maksimal.
    # Cap dinaikkan ke 200 supaya seluruh entri 1 trading day tertampung
    # (dulu cap 50 cukup karena window lama cuma 4 jam/hari).
    MAX_HISTORY_PER_DAY = 200
    history[today] = history[today][:MAX_HISTORY_PER_DAY]
    cutoff = (wib_now - timedelta(days=7)).strftime("%Y-%m-%d")
    history = {k: v for k, v in history.items() if k >= cutoff}

    return history


# ─── DAILY SUMMARY (mode baru) ────────────────────────────────────────────────
def run_daily_summary(cfg: dict):
    """
    Mode daily summary: baca history hari ini dari Gist, hitung stats,
    kirim rekap ke Telegram. Dipanggil jam 21:00 UTC (= 04:00 WIB besok).
    History key sudah dalam WIB, jadi pakai today WIB.
    """
    today = just_closed_trading_day(now_wib())   # ← trading day yg baru ditutup (04:00 WIB)
    history = gist_read(cfg["gist_history"])
    entries = history.get(today, [])
    if not isinstance(entries, list):
        # Isi history korup (bukan list) — perlakukan sebagai hari kosong.
        print(f"[{cfg['display']}] History Gist rusak untuk {today} (bukan list) — pakai kosong")
        entries = []

    # Ambil harga penutup saat ini untuk referensi
    try:
        candles = fetch_ohlcv(cfg, 5)
        current_price = float(candles[-1]["close"])
    except Exception:
        current_price = None

    if not entries:
        msg = (
            f"📋 {cfg['asset_emoji']} <b>{cfg['display']} Daily Summary</b>\n"
            f"📅 {today} 04:00 WIB → besok 04:00 WIB\n"
            f"━━━━━━━━━━━━━━\n"
            f"Tidak ada sinyal aktif hari ini.\n"
        )
        if current_price:
            msg += f"💰 Harga penutup : <b>${current_price:,.2f}</b>"
        send_telegram(msg)
        print(f"[{cfg['display']}] Daily summary sent: no signals today")
        return

    # Hitung statistik
    buy_signals  = [e for e in entries if e["direction"] == "BUY"]
    sell_signals = [e for e in entries if e["direction"] == "SELL"]
    wait_signals = [e for e in entries if e["direction"] == "WAIT"]
    total        = len(entries)

    # ✅ FIX: Handle kasus semua WAIT
    alerted_entries = [e for e in entries if e["direction"] in ("BUY", "SELL")]

    if not alerted_entries:
        dominant = "WAIT"
        dominant_pct = 100
        bias_emoji = "⚪"
    else:
        dominant = "BUY" if len(buy_signals) >= len(sell_signals) else "SELL"
        dominant_pct = round(
            (len(buy_signals) / len(alerted_entries) * 100) if dominant == "BUY"
            else (len(sell_signals) / len(alerted_entries) * 100)
        )
        bias_emoji = "🟢" if dominant == "BUY" else "🔴"

    # entries sekarang newest-first (index 0 = paling baru)
    # → first entry kronologis = paling akhir di list, last entry = index 0
    first = entries[-1]
    last  = entries[0]

    # Average score
    avg_score = round(sum(e["score"] for e in entries) / total, 1)

    # Price range dari entries
    prices = [e["price"] for e in entries]
    high_price = max(prices)
    low_price  = min(prices)

    # ✅ FIX: Emoji WAIT di timeline
    def dir_emoji(d):
        return "🟢" if d == "BUY" else ("🔴" if d == "SELL" else "⚪")

    # Format signal timeline (5 terbaru, urutan newest-first — sama dengan Gist)
    timeline_entries = entries[:5]
    timeline_lines = []
    for e in timeline_entries:
        timeline_lines.append(
            f"  {e['time']} {dir_emoji(e['direction'])} {e['direction']} @ ${e['price']}"
        )
    timeline_str = "\n".join(timeline_lines)

    msg = (
        f"📊 {cfg['asset_emoji']} <b>{cfg['display']} Daily Summary</b>\n"
        f"📅 {today} 04:00 WIB → besok 04:00 WIB (London Close)\n"
        f"━━━━━━━━━━━━━━\n"
        f"{bias_emoji} <b>Bias Hari Ini: {dominant}</b> ({dominant_pct}%)\n"
        f"\n"
        f"📈 Total Tercatat : {total} data\n"
        f"🟢 BUY Signal     : {len(buy_signals)}x\n"
        f"🔴 SELL Signal    : {len(sell_signals)}x\n"
        f"⚪ WAIT           : {len(wait_signals)}x\n"
        f"⭐ Avg Score      : {avg_score}/10\n"
        f"\n"
        f"💰 Range Harga    : ${low_price:,.2f} – ${high_price:,.2f}\n"
    )

    if current_price:
        msg += f"📍 Harga Sekarang : <b>${current_price:,.2f}</b>\n"

    msg += (
        f"\n"
        f"⏱️ <b>5 Data Terakhir:</b>\n"
        f"{timeline_str}\n"
        f"━━━━━━━━━━━━━━\n"
        f"🕘 First: {first['time']} WIB | Last: {last['time']} WIB"
    )

    send_telegram(msg)
    print(f"[{cfg['display']}] Daily summary sent: {total} entries, dominant={dominant}")


# ─── ENTRYPOINT ───────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Multi-Asset Signal Engine v3.2")
    parser.add_argument(
        "--mode",
        choices=["alert", "daily-summary"],
        default="alert",
        help="Mode: 'alert' (default) atau 'daily-summary'",
    )
    parser.add_argument(
        "--symbol",
        choices=list(SYMBOLS.keys()),
        default="xau",
        help="Symbol: 'xau' (default, XAU/USD) atau 'btc' (BTC/USD via Binance)",
    )
    args = parser.parse_args(argv)

    try:
        _require_secrets()
        symbol_cfg = get_symbol_config(args.symbol)
        if args.mode == "daily-summary":
            run_daily_summary(symbol_cfg)
        else:
            run_alert(symbol_cfg)
    except Exception as e:
        # JANGAN biarkan error mati diam-diam: kirim dulu ke Telegram,
        # baru return 1 supaya Actions tetap menandai run sebagai gagal.
        print(f"[fatal] {type(e).__name__}: {_scrub_secrets(str(e))}")
        _send_error_alert(args.mode, args.symbol, e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
