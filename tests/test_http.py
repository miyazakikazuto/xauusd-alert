"""Tests untuk lapisan HTTP stdlib (_http) dan perilaku retry TwelveData.

_http diuji melawan server HTTP lokal sungguhan (bukan mock), supaya
migrasi requests -> urllib terbukti bekerja di level socket.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import signal_engine as se
from conftest import Resp, make_candles

CFG = se.SYMBOLS["xau"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, bytes):
            raw = body
        elif ctype == "application/json":
            raw = json.dumps(body).encode()
        else:
            raw = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/ok"):
            self._send(200, {"values": [{"close": "1.5"}], "echo": self.path})
        elif self.path.startswith("/slow"):
            time.sleep(2)
            self._send(200, {})
        elif self.path.startswith("/err429"):
            self._send(429, {"code": 429, "message": "rate limit"})
        elif self.path.startswith("/txt"):
            self._send(200, "bukan json", "text/plain")
        else:
            self._send(404, {"message": "nope"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self._send(200, {"got": json.loads(self.rfile.read(n)),
                         "ct": self.headers.get("Content-Type")})

    def do_PATCH(self):
        n = int(self.headers.get("Content-Length", 0))
        self._send(200, {"patched": json.loads(self.rfile.read(n))})


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_http_get_params(server):
    r = se._http("GET", server + "/ok",
                 params={"symbol": "XAU/USD", "apikey": "demo"})
    assert r.status_code == 200
    assert r.json()["values"][0]["close"] == "1.5"
    assert "symbol=XAU%2FUSD" in r.json()["echo"]
    assert "apikey=demo" in r.json()["echo"]


def test_http_post_json(server):
    r = se._http("POST", server + "/post",
                 json_body={"chat_id": "1", "text": "hi"})
    assert r.json()["got"] == {"chat_id": "1", "text": "hi"}
    assert r.json()["ct"] == "application/json"


def test_http_patch_json(server):
    r = se._http("PATCH", server + "/p",
                 json_body={"files": {"a": {"content": "{}"}}})
    assert r.json()["patched"]["files"]["a"]["content"] == "{}"


def test_http_status_dan_raise(server):
    r = se._http("GET", server + "/err429")
    assert r.status_code == 429
    with pytest.raises(se.HTTPError) as e:
        r.raise_for_status()
    assert e.value.status_code == 429
    assert se._http("GET", server + "/missing").status_code == 404


def test_http_non_json_raise_value_error(server):
    with pytest.raises(ValueError):
        se._http("GET", server + "/txt").json()


def test_http_timeout(server):
    with pytest.raises(se.HTTPTimeout):
        se._http("GET", server + "/slow", timeout=0.3)


# ─── fetch_ohlcv retry (PR #4, kini di atas urllib) ──────────────────────────
def _fake_seq(responses):
    """Buat fake se._http yang mengembalikan respons berurutan."""
    state = {"i": 0}
    calls = {"n": 0}

    def fake(method, url, **kw):
        calls["n"] += 1
        item = responses[min(state["i"], len(responses) - 1)]
        state["i"] += 1
        if isinstance(item, Exception):
            raise item
        return item

    fake.calls = calls
    return fake


def test_fetch_retry_429_lalu_sukses(monkeypatch):
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    vals = make_candles(100, seed=8)
    monkeypatch.setattr(se, "_http", _fake_seq([
        Resp(429, {"code": 429, "message": "slow down"}),
        Resp(429, {"code": 429, "message": "slow down"}),
        Resp(200, {"values": vals}),
    ]))
    out = se.fetch_ohlcv(CFG, 100)
    assert len(out) == 100
    assert se._http.calls["n"] == 3


def test_fetch_429_permanen_gagal_setelah_3x(monkeypatch):
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    monkeypatch.setattr(se, "_http", _fake_seq([Resp(429, {})] * 5))
    with pytest.raises(RuntimeError, match="3 percobaan"):
        se.fetch_ohlcv(CFG, 100)
    assert se._http.calls["n"] == 3


def test_fetch_http_400_langsung_gagal_tanpa_retry(monkeypatch):
    """HTTP 4xx (bukan 429) langsung gagal tanpa retry — raise HTTPError,
    bukan ValueError. (ValueError hanya untuk respons 200 yang isinya
    error JSON TwelveData — lihat tes berikutnya.)"""
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    monkeypatch.setattr(se, "_http", _fake_seq([
        Resp(400, {"code": 400, "message": "bad symbol"}),
    ]))
    with pytest.raises(se.HTTPError):
        se.fetch_ohlcv(CFG, 100)
    assert se._http.calls["n"] == 1


def test_fetch_error_body_200_jadi_valueerror(monkeypatch):
    """Respons 200 tanpa 'values' (error JSON TwelveData) -> ValueError
    yang menyebut code + message, tanpa retry."""
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    monkeypatch.setattr(se, "_http", _fake_seq([
        Resp(200, {"code": 400, "message": "bad symbol"}),
    ]))
    with pytest.raises(ValueError, match="code=400"):
        se.fetch_ohlcv(CFG, 100)
    assert se._http.calls["n"] == 1


def test_fetch_timeout_di_retry(monkeypatch):
    monkeypatch.setattr(se.time, "sleep", lambda s: None)
    vals = make_candles(100, seed=9)
    monkeypatch.setattr(se, "_http", _fake_seq([
        se.HTTPTimeout("timed out"),
        Resp(200, {"values": vals}),
    ]))
    assert len(se.fetch_ohlcv(CFG, 100)) == 100
    assert se._http.calls["n"] == 2


def test_fetch_bukan_json_di_retry(monkeypatch):
    monkeypatch.setattr(se.time, "sleep", lambda s: None)

    class BadJson(Resp):
        def json(self):
            raise ValueError("No JSON object")

    monkeypatch.setattr(se, "_http", _fake_seq([BadJson(200)] * 5))
    with pytest.raises(RuntimeError, match="3 percobaan"):
        se.fetch_ohlcv(CFG, 100)
    assert se._http.calls["n"] == 3


# ─── Gist 401 -> pesan GH_PAT_GIST (PR #4) ───────────────────────────────────
def test_gist_401_sebut_gh_pat_gist(monkeypatch):
    monkeypatch.setattr(se, "_http",
                        lambda m, u, **kw: Resp(401, text="Bad credentials"))
    with pytest.raises(RuntimeError) as e:
        se.gist_read("s.json")
    assert "GH_PAT_GIST" in str(e.value)
    assert "Bad credentials" not in str(e.value)  # tidak bocor body mentah


def test_gist_read_pakai_content_tanpa_raw(monkeypatch):
    """Optimasi commit 3: field content -> 1 call; tanpa content -> 2 call."""
    calls = {"n": 0}

    def fake(method, url, **kw):
        calls["n"] += 1
        if "api.github.com" in url:
            return Resp(200, {"files": {"s.json": {
                "content": '{"a": 1}', "truncated": False,
                "raw_url": "https://raw/s"}}})
        return Resp(200, text='{"b": 2}')

    monkeypatch.setattr(se, "_http", fake)
    assert se.gist_read("s.json") == {"a": 1}
    assert calls["n"] == 1

    def fake2(method, url, **kw):
        calls["n"] += 1
        if "api.github.com" in url:
            return Resp(200, {"files": {"s.json": {"raw_url": "https://raw/s"}}})
        return Resp(200, text='{"b": 2}')

    calls["n"] = 0
    monkeypatch.setattr(se, "_http", fake2)
    assert se.gist_read("s.json") == {"b": 2}
    assert calls["n"] == 2
