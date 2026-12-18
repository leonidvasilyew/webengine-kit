"""Заголовки, ссылки, домены и сниппеты выдачи Яндекса. При смене разметки используем внешние ссылки."""

from __future__ import annotations

from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from ..schema import make_product

DOMAINS = ("yandex.ru",)

# Хосты самого Яндекса/служебные — не результаты.
_SKIP = ("yandex.", "ya.ru", "yastatic.", "yabs.", "yadi.sk", "kinopoisk.",
         "dzen.ru", "translated.turbopages.org")


def _text(node) -> str | None:
    return node.get_text(" ", strip=True) or None if node is not None else None


def _host(url: str | None) -> str | None:
    if not url or not url.startswith("http"):
        return None
    h = (urlsplit(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h or None


def _is_result_host(host: str | None) -> bool:
    return bool(host) and not any(s in host for s in _SKIP)


def parse_listing(html: str, url: str | None = None) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[dict] = []
    seen_urls: set[str] = set()

    for li in soup.select('li.serp-item, .serp-item, [data-fast-name="organic"]'):
        a = (li.select_one('a.OrganicTitle-Link')
             or li.select_one('h2 a[href^="http"], h3 a[href^="http"]')
             or li.select_one('a.Link[href^="http"]')
             or li.select_one('a[href^="http"]'))
        if not a:
            continue
        href = a.get("href")
        host = _host(href)
        if not _is_result_host(host) or href in seen_urls:
            continue
        seen_urls.add(href)
        snippet = _text(li.select_one(
            '.OrganicTextContentSpan, .Organic-ContentWrapper, '
            '.organic__content-wrapper, .TextContainer, .ExtendedText'))
        out.append({
            "name": _text(a),
            "url": href,
            "domain": host,
            "snippet": snippet,
            "position": len(out) + 1,
        })

    # Фолбэк: вёрстка serp-item не распозналась — берём все внешние ссылки, по одной на домен.
    if not out:
        seen_hosts: set[str] = set()
        for a in soup.select('a[href^="http"]'):
            href = a.get("href")
            host = _host(href)
            if not _is_result_host(host) or host in seen_hosts:
                continue
            seen_hosts.add(host)
            out.append({
                "name": _text(a),
                "url": href,
                "domain": host,
                "snippet": None,
                "position": len(out) + 1,
            })
    return out


def parse_detail(html: str, url: str | None = None) -> dict:
    # Поисковик — не карточка товара; отдаём лишь заголовок страницы.
    soup = BeautifulSoup(html, "html.parser")
    t = soup.find("title")
    return make_product(name=_text(t), url=url)


__all__ = ["DOMAINS", "parse_detail", "parse_listing"]
