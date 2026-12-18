"""Гонка nodriver при холодном старте (03.11 и 08.11.2026): параллельные aopen() на свежем Connection
заводили два слушателя на один сокет, второй падал ConcurrencyError и крутился вхолостую, держа цикл
событий (ping молчал, журнал рос на 100 МБ/мин). Браузер не нужен: локальный websocket-сервер."""
import asyncio
import json
import logging
import time

import pytest

websockets = pytest.importorskip("websockets")
pytest.importorskip("nodriver")

from nodriver.core import connection as c  # noqa: E402

from webengine import farm as F  # noqa: E402

F._patch_nodriver_connection()


def _run(coro, timeout=20):
    async def wrapper():
        return await asyncio.wait_for(coro, timeout)
    return asyncio.run(wrapper())


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, rec):
        self.records.append(rec.getMessage())


def _listeners():
    return [t for t in asyncio.all_tasks() if "_listener" in repr(t.get_coro())]


def test_concurrent_aopen_gives_one_listener():
    async def main():
        async def handler(ws):
            async for raw in ws:
                m = json.loads(raw)
                await ws.send(json.dumps({"id": m["id"], "result": {}}))

        cap = _Capture()
        c.logger.addHandler(cap)
        try:
            async with websockets.serve(handler, "127.0.0.1", 0) as srv:
                conn = c.Connection()
                conn.websocket_url = f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}"
                await asyncio.gather(*[conn.aopen() for _ in range(8)])
                await asyncio.sleep(0.3)
                n = len(_listeners())
                await conn.aclose()
                return n, list(cap.records)
        finally:
            c.logger.removeHandler(cap)

    n, errs = _run(main())
    assert n == 1 and errs == []


def test_second_reader_on_same_socket_exits_quietly():
    """Если всё же два слушателя на одном сокете, второй (ConcurrencyError) выходит, а не крутится."""
    async def main():
        async def handler(ws):
            await asyncio.sleep(5)

        cap = _Capture()
        c.logger.addHandler(cap)
        try:
            async with websockets.serve(handler, "127.0.0.1", 0) as srv:
                conn = c.Connection()
                conn.websocket_url = f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}"
                await conn.aopen()
                second = asyncio.create_task(conn._listener(conn.socket))
                await asyncio.wait_for(second, 3)             # вышел сам
                alive = not conn._listener_task.done()
                await conn.aclose()
                return alive, list(cap.records)
        finally:
            c.logger.removeHandler(cap)

    alive, errs = _run(main())
    assert alive and errs == []


def test_persistent_read_error_does_not_starve_loop_and_closes():
    class BadWS:
        close_code = None
        closed = False

        async def recv(self):
            raise ValueError("boom")                          # мгновенно, без await — как ConcurrencyError

        async def close(self):
            self.closed = True

    async def main():
        conn = c.Connection()
        ws = BadWS()
        conn.socket = ws
        cap = _Capture()
        c.logger.addHandler(cap)
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1
        tk = asyncio.create_task(ticker())
        try:
            t0 = time.monotonic()
            await asyncio.wait_for(conn._listener(ws), 30)
            took = time.monotonic() - t0
        finally:
            tk.cancel()
            c.logger.removeHandler(cap)
        return ws.closed, ticks, took, list(cap.records)

    closed, ticks, took, errs = _run(main())
    assert closed and ticks >= 5                              # цикл событий дышал
    assert len(errs) <= 3                                     # а не по трассировке на круг


def test_listener_reply_still_delivered():
    async def main():
        async def handler(ws):
            async for raw in ws:
                m = json.loads(raw)
                await ws.send(json.dumps({"id": m["id"], "result": {"ok": 1}}))

        async with websockets.serve(handler, "127.0.0.1", 0) as srv:
            conn = c.Connection()
            conn.websocket_url = f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}"
            await conn.aopen()
            fut = asyncio.get_running_loop().create_future()
            conn._mapper[7] = fut
            await conn.socket.send(json.dumps({"id": 7}))
            r = await asyncio.wait_for(fut, 3)
            await conn.aclose()
            return r

    assert _run(main()) == {"id": 7, "result": {"ok": 1}}


# ── журнал демона ────────────────────────────────────────────────────────────
def test_bounded_log_rotates(tmp_path):
    p = tmp_path / "farm-auto.log"
    log = F._BoundedLog(p, run_max=2000, burst=10_000)
    for i in range(200):
        log.write(f"строка {i} " + "x" * 40 + "\n")
    log.flush()
    assert (tmp_path / "farm-auto.log.1").exists()
    assert p.stat().st_size <= 2000 + 200
    assert (tmp_path / "farm-auto.log.1").stat().st_size <= 2000 + 200


def test_bounded_log_burst_is_cut_with_counter(tmp_path):
    p = tmp_path / "farm-auto.log"
    log = F._BoundedLog(p, run_max=10 ** 9, burst=50, window=0.2)
    for i in range(5000):
        log.write(f"спам {i}\n")
    time.sleep(0.25)
    log.write("после окна\n")
    log.flush()
    text = p.read_text(encoding="utf-8")
    assert text.count("спам") <= 60
    assert "подавлено" in text and "после окна" in text


# ── самоисцеление: цикл ошибок при высоком CPU ───────────────────────────────
def _chain(minutes, cpu_per_s, log_per_min, n=12):
    now = time.time()
    t0 = now - minutes * 60
    step = minutes * 60 / n
    return [[t0 + i * step, 100.0 - cpu_per_s * (n - i) * step,
             int(1000 + log_per_min * (i * step / 60))] for i in range(n)], t0


def test_verdict_error_loop_is_killed_even_when_cpu_busy():
    s, t0 = _chain(11, cpu_per_s=0.9, log_per_min=100 << 20)      # почти ядро и 100 МБ/мин
    ok, why = F._heal_verdict({"since": t0, "samples": s}, 10)
    assert ok and "цикл ошибок" in why


def test_verdict_busy_with_quiet_log_is_not_killed():
    s, t0 = _chain(11, cpu_per_s=0.5, log_per_min=500)
    ok, why = F._heal_verdict({"since": t0, "samples": s}, 10)
    assert ok is False and "занят" in why


def test_verdict_rotated_log_is_not_a_loop():
    s, t0 = _chain(11, cpu_per_s=0.5, log_per_min=100 << 20)
    s[-1][2] = 10                                                   # журнал ротировали — размер упал
    assert F._heal_verdict({"since": t0, "samples": s}, 10)[0] is False


def test_silence_note_records_log_size(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBENGINE_FETCHER_PROFILES", str(tmp_path))
    lg = tmp_path / "farm-auto.log"
    lg.write_bytes(b"x" * 123)
    monkeypatch.setattr(F, "_auto_log_path", lambda: lg)
    st = F._silence_note(4321)
    assert st["samples"][0][2] == 123
