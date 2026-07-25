"""Офлайн-открываемая копия HTML-снимка (для перегенерации парсера / ручного осмотра).

`make_static(html, base_url)` берёт сырой снимок страницы и делает его «безопасным» для
открытия в браузере:
  - <script> глушатся (type=text/plain, без src) — JS не исполняется и не делает запросов;
  - убираются автозапросы/редиректы (meta refresh, link rel=preload/prefetch/...);
  - проставляется <base href=base_url> — относительные ссылки на CSS/картинки резолвятся
    к реальному сайту, и страница не «убегает» по редиректу.

Чтобы снимок не перерисовывался JS-ом в каптчу/пустышку и годился как стабильный вход
для генератора парсеров. Только bs4 + stdlib (parser_factory не тащит тяжёлых зависимостей).
"""

from __future__ import annotations

from bs4 import BeautifulSoup

_AUTOREQUEST_RELS = ("preload", "prefetch", "dns-prefetch", "preconnect", "modulepreload")


def make_static(html: str, base_url: str | None = None) -> str:
    """Вернуть офлайн-безопасную копию HTML. base_url -> <base href> для абсолютных ссылок."""
    soup = BeautifulSoup(html or "", "html.parser")

    # 1. нейтрализовать скрипты: не исполнять JS, не тянуть внешние файлы
    for tag in soup.find_all("script"):
        tag["type"] = "text/plain"
        if tag.has_attr("src"):
            tag["data-orig-src"] = tag["src"]
            del tag["src"]

    # 2. убрать автозапросы/редиректы
    for m in soup.find_all("meta"):
        if (m.get("http-equiv") or "").lower() == "refresh":
            m.decompose()
    for link in soup.find_all("link"):
        rel = " ".join(link.get("rel") or []).lower()
        if any(k in rel for k in _AUTOREQUEST_RELS):
            link.decompose()

    # 3. <base href> -> относительные ссылки на ресурсы тянутся с реального сайта
    if base_url:
        head = soup.find("head")
        target = head if head is not None else soup
        existing = target.find("base") if hasattr(target, "find") else None
        if existing is not None:
            existing["href"] = base_url
        else:
            base = soup.new_tag("base", href=base_url)
            if hasattr(target, "insert"):
                target.insert(0, base)
            else:
                target.append(base)

    return str(soup)


__all__ = ["make_static"]
