import asyncio
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest

from webengine import farm, sources
from webengine.parser_factory import parse_listing


@pytest.mark.parametrize("domain", [
    "google.com", "yandex.ru", "bing.com", "duckduckgo.com", "github.com", "stackoverflow.com",
])
def test_search_by_template(domain):
    browser = farm.Farm(browser=None, headless=True)
    browser.visit = AsyncMock(return_value={"html": "private", "els": []})
    query = "C++ & тест"
    result = asyncio.run(browser.search(domain, query))
    url = sources.build_search_url(domain, query)
    assert query in unquote(url) and "%2B%2B%20%26" in url
    browser.visit.assert_awaited_once_with(domain, url, flow=None, observe=True)
    assert result == {"ok": True, "els": []}


def test_search_by_flow():
    browser = farm.Farm(browser=None, headless=True)
    browser.do_steps = AsyncMock(return_value={"ok": True})
    asyncio.run(browser.search("ru.wikipedia.org", "Москва"))
    assert browser.do_steps.await_args.args[1][0]["value"] == "Москва"


def test_yandex_parser():
    html = '<li class="serp-item"><h2><a href="https://example.com/">Example</a></h2></li>'
    rows = parse_listing(html, "https://yandex.ru/search/?text=example")
    assert rows[0]["url"] == "https://example.com/"


def test_yandex_captcha():
    html = "<title>Are you not a robot?</title>"
    assert farm.is_blocked(html, "yandex.ru")
    assert not farm.is_blocked(html, "example.com")
