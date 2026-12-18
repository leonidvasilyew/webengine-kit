"""Реанимация браузера фермы (31.10.2026): провал не должен плодить «Новые вкладки» в живом Chrome.

Браузер и nodriver подменены — ничего не запускаем."""
import asyncio

import pytest

from webengine import farm as F


def _farm(monkeypatch, start_exc=None):
    calls = {"start": 0, "kill_stale": 0, "kill_tree": 0}

    class _B:
        def stop(self):
            pass

    async def fake_start(*args, **kw):
        calls["start"] += 1
        if start_exc:
            raise start_exc
        return _B()

    monkeypatch.setattr(F, "_start_browser", fake_start)
    monkeypatch.setattr(F, "_kill_stale_profile_chrome", lambda p=None: calls.__setitem__("kill_stale", calls["kill_stale"] + 1))
    monkeypatch.setattr(F, "_kill_browser_tree", lambda b: calls.__setitem__("kill_tree", calls["kill_tree"] + 1))
    import webengine.fetcher.profile_maint as pm
    monkeypatch.setattr(pm, "sanitize_profile", lambda p: None)
    return F.Farm(browser=_B(), headless=True), calls


def test_revive_kills_orphan_profile_chrome_before_start(monkeypatch):
    farm, calls = _farm(monkeypatch)
    asyncio.run(farm._revive_browser())
    assert calls["start"] == 1 and calls["kill_stale"] == 1 and calls["kill_tree"] == 1
    assert farm._revive_gen == 1 and farm._revive_failed_at == 0.0


def test_failed_revive_cleans_up_and_blocks_retries_for_cooldown(monkeypatch):
    farm, calls = _farm(monkeypatch, start_exc=Exception("Failed to connect to browser"))

    async def run():
        with pytest.raises(Exception, match="Failed to connect"):
            await farm._revive_browser()
        # убрали и осиротевший Chrome после провала (до старта 1 раз + после провала 1 раз)
        assert calls["kill_stale"] == 2
        # очередь визитов, ждавшая лок: новых запусков (= новых окон) нет
        for _ in range(5):
            with pytest.raises(RuntimeError, match="следующая попытка"):
                await farm._revive_browser()

    asyncio.run(run())
    assert calls["start"] == 1
    assert farm._revive_gen == 0


def test_revive_retries_after_cooldown(monkeypatch):
    farm, calls = _farm(monkeypatch, start_exc=Exception("boom"))

    async def run():
        with pytest.raises(Exception, match="boom"):
            await farm._revive_browser()
        farm._revive_failed_at -= F.REVIVE_COOLDOWN_SEC + 1     # кулдаун прошёл
        with pytest.raises(Exception, match="boom"):
            await farm._revive_browser()

    asyncio.run(run())
    assert calls["start"] == 2
