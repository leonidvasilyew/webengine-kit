import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from webengine import farm as F


def test_screen_change(monkeypatch):
    monkeypatch.setattr(F, "WINDOW_SIZE", (0, 0), raising=False)
    monkeypatch.setattr(F, "_screen_size", lambda: (1920, 1080))
    assert F._window_args() == ["--start-maximized"]
    monkeypatch.setattr(F, "_screen_size", lambda: (3440, 1440))
    assert F._window_args() == ["--window-size=1920,1080"]


def test_stale_error(monkeypatch):
    farm = F.Farm(Mock())
    farm._revive_browser_locked = AsyncMock()
    farm._revive_gen = 1
    asyncio.run(farm._revive_browser(0))
    farm._revive_browser_locked.assert_not_awaited()


def test_no_foreground_retry():
    browser = Mock(send=AsyncMock(side_effect=ConnectionError))
    with pytest.raises(ConnectionError):
        asyncio.run(F.Farm(browser)._new_tab("about:blank"))
    browser.get.assert_not_called()


def test_closed_chrome(monkeypatch):
    monkeypatch.setattr(F, "EXIT_ON_BROWSER_CLOSE", True)
    monkeypatch.setattr(F, "_pid_alive", lambda pid: False)
    farm = F.Farm(Mock(_process_pid=123))
    farm._revive_browser_locked = AsyncMock()
    with pytest.raises(RuntimeError, match="Chrome"):
        asyncio.run(farm._revive_browser())
    farm._revive_browser_locked.assert_not_awaited()


def test_external_chrome_pid(monkeypatch):
    monkeypatch.setattr(F, "_CHROME_PROC", Mock(pid=456))
    assert F._browser_pid(object()) == 456
