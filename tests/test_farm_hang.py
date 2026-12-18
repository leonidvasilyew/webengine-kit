"""Сторож зависшего браузера (_hang_watch_loop) — без настоящего браузера."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from webengine import farm as F  # noqa: E402


class _Fake:
    def __init__(self, answers):
        self.answers = list(answers)
        self.revived = 0
        self._revive_lock = asyncio.Lock()

    async def _probe(self, timeout):
        return self.answers.pop(0) if self.answers else True

    async def _revive_browser(self):
        self.revived += 1


def _run(answers, ticks):
    async def go():
        fake = _Fake(answers)
        stop = asyncio.Event()
        task = asyncio.create_task(F._hang_watch_loop(fake, stop))
        await asyncio.sleep(F.HANG_CHECK_SEC * ticks + 0.02)
        stop.set()
        await task
        return fake.revived
    return asyncio.run(go())


def test_two_failed_probes_revive_browser(monkeypatch):
    monkeypatch.setattr(F, "HANG_CHECK_SEC", 0.01)
    assert _run([False, False], 3) == 1        # два провала подряд — перезапуск браузера
    assert _run([False, True, False], 3) == 0  # провалы не подряд — не трогаем


class _Tab:
    def __init__(self, ok=True):
        self.ok = ok

    async def send(self, cmd):
        if not self.ok:
            await asyncio.sleep(5)
        return []

    async def evaluate(self, js):
        return 1


class _Pool:
    def __init__(self, tabs, busy=()):
        self.tabs, self.busy = tabs, {id(t) for t in busy}


def _probe(pools):
    class B:
        connection = None          # так у nodriver на самом деле (20.10.2026: проба падала всегда)
    fake = type("F", (), {})()
    fake.browser, fake._pools = B(), pools
    return asyncio.run(F.Farm._probe(fake, 0.1))


def test_probe_without_browser_connection():
    t = _Tab()
    assert _probe({"avito.ru": _Pool([t])}) is True
    assert _probe({"avito.ru": _Pool([t], busy=[t])}) is True     # занятая вкладка: только список целей
    assert _probe({}) is True
    assert _probe({"avito.ru": _Pool([_Tab(ok=False)])}) is False  # браузер молчит — провал
