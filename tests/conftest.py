"""Shared fixtures/helpers untuk tests bot alert XAU.

Import signal_engine butuh secret di env — di sini diisi dummy (modul
membacanya via os.environ.get, jadi import aman tanpa secret asli).
"""
import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-bot-token")
os.environ.setdefault("TELEGRAM_CHAT_ID", "12345")
os.environ.setdefault("TWELVEDATA_API_KEY", "test-twelvedata-key")
os.environ.setdefault("STATE_GIST_ID", "test-gist-id")
os.environ.setdefault("GH_PAT_GIST", "test-gist-pat")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import signal_engine as se  # noqa: E402


def make_candles(n, start=4000.0, seed=1, trend=0.0):
    """Candle sintetis: random walk di sekitar `start`, high/low wajar."""
    rnd = random.Random(seed)
    out, p = [], start
    for _ in range(n):
        o = p
        c = o + rnd.uniform(-8, 8) + trend
        h = max(o, c) + rnd.uniform(0, 3)
        l = min(o, c) - rnd.uniform(0, 3)
        out.append({
            "open": f"{o:.2f}", "high": f"{h:.2f}",
            "low": f"{l:.2f}", "close": f"{c:.2f}",
        })
        p = c
    return out


class FakeDT(datetime):
    """Pengganti se.datetime: now() mengembalikan waktu yang dibekukan."""
    _fixed = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)  # Senin jam market

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls._fixed.replace(tzinfo=None)
        return cls._fixed.astimezone(tz)


def freeze_time(monkeypatch, fixed):
    """Bekukan waktu modul ke `fixed` (datetime aware). Kembalikan ke
    waktu nyata otomatis saat tes selesai (via monkeypatch)."""
    FakeDT._fixed = fixed
    monkeypatch.setattr(se, "datetime", FakeDT)


class Resp:
    """Respons tiruan untuk se._http (status_code / text / json /
    raise_for_status — sama seperti se._Response)."""

    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise se.HTTPError(self.status_code, self.text)


class FakeAPI:
    """Fake se._http: TwelveData, Gist, dan Telegram tanpa jaringan.

    - `values`: candle TwelveData (urutan terbaru-dulu, seperti API asli).
    - `gist_files`: dict nama file -> isi dict (disajikan lewat field
      `content`, seperti respons Get-a-gist).
    - `calls`: semua (method, url, json_body) untuk assertion.
    - `fail_telegram`: kalau True, POST Telegram raise HTTPError.
    """

    def __init__(self, values=None, gist_files=None):
        self.values = values if values is not None else make_candles(100)
        self.gist_files = gist_files if gist_files is not None else {}
        self.calls = []
        self.fail_telegram = False

    def __call__(self, method, url, headers=None, json_body=None,
                 params=None, timeout=10):
        self.calls.append((method, url, json_body))
        if "twelvedata" in url:
            return Resp(200, {"values": list(reversed(self.values))})
        if "api.github.com" in url and method == "GET":
            files = {
                name: {"content": __import__("json").dumps(content),
                       "truncated": False,
                       "raw_url": f"https://raw/{name}"}
                for name, content in self.gist_files.items()
            }
            return Resp(200, {"files": files})
        if "api.github.com" in url and method == "PATCH":
            for name, f in (json_body or {}).get("files", {}).items():
                self.gist_files[name] = __import__("json").loads(f["content"])
            return Resp(200, {})
        if "api.telegram.org" in url:
            if self.fail_telegram:
                raise se.HTTPError(400, "Bad Request: message text is empty")
            return Resp(200, {"ok": True})
        return Resp(200, text="{}")

    def patch_calls(self):
        return [c for c in self.calls if c[0] == "PATCH"]

    def post_calls(self):
        return [c for c in self.calls if c[0] == "POST"]

    def telegram_texts(self):
        return [c[2]["text"] for c in self.post_calls()]
