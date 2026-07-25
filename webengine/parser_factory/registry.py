"""Реестр парсеров: домен -> модуль parsers/<domain>.

Каждый парсер в пакете `parsers` объявляет кортеж DOMAINS и функции
`parse_detail(html, url)` / `parse_listing(html, url)`. Реестр при первом обращении
импортирует все модули пакета и строит карту домен -> модуль. Подбор учитывает
поддомены: зарегистрированный домен матчит, если он суффикс хоста
(`m.citilink.ru` -> парсер для `citilink.ru`).

`domain_of` намеренно локальный и лёгкий (только stdlib): parser_factory должен
тестироваться в одиночку, без тяжёлых зависимостей фетчера (selenium/uc).
"""

from __future__ import annotations

import importlib
import pkgutil
from types import ModuleType
from urllib.parse import urlsplit


def domain_of(url: str) -> str | None:
    """Хост из URL без `www.`, в нижнем регистре. None — если не вытащить."""
    if not url:
        return None
    s = url.strip()
    if "://" not in s:
        s = "http://" + s
    host = urlsplit(s).hostname
    if not host:
        return None
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def domain_to_module(domain: str) -> str:
    """`citilink.ru` -> `citilink_ru` (имя модуля парсера)."""
    return domain.replace(".", "_").replace("-", "_")


_CACHE: dict[str, ModuleType] | None = None


def _discover() -> dict[str, ModuleType]:
    """Импортировать все модули parsers/* и собрать карту домен -> модуль.

    Ищем в ДВУХ местах: сперва твои парсеры (`paths.parsers_dir()` — переживают обновление
    пакета), затем встроенные в пакет. Одноимённый модуль из твоей папки перекрывает
    встроенный: правки под твой сайт всегда сильнее того, что приехало с китом."""
    from . import parsers  # локальный импорт, чтобы избежать циклов
    from ..fetcher.paths import parsers_dir

    # Своя папка подмешивается в путь пакета — так модули видны как parsers.<имя>
    # и им доступны обычные относительные импорты.
    user = parsers_dir()
    search = list(parsers.__path__)
    if user.exists() and str(user) not in search:
        parsers.__path__.insert(0, str(user))
        search.insert(0, str(user))

    mapping: dict[str, ModuleType] = {}
    for info in pkgutil.iter_modules(search):
        if info.name.startswith("_"):
            continue
        mod = importlib.import_module(f"{parsers.__name__}.{info.name}")
        for dom in getattr(mod, "DOMAINS", ()):
            mapping[dom.lower()] = mod
    return mapping


def _registry(refresh: bool = False) -> dict[str, ModuleType]:
    global _CACHE
    if _CACHE is None or refresh:
        _CACHE = _discover()
    return _CACHE


def get_parser(domain: str | None, refresh: bool = False) -> ModuleType | None:
    """Модуль-парсер для домена (с учётом поддоменов) или None."""
    if not domain:
        return None
    domain = domain.lower()
    reg = _registry(refresh=refresh)
    if domain in reg:
        return reg[domain]
    # поддомен: ищем зарегистрированный домен как суффикс хоста
    for dom, mod in reg.items():
        if domain == dom or domain.endswith("." + dom):
            return mod
    return None


def parser_for_url(url: str, refresh: bool = False) -> ModuleType | None:
    return get_parser(domain_of(url), refresh=refresh)


def known_domains(refresh: bool = False) -> list[str]:
    return sorted(_registry(refresh=refresh).keys())


__all__ = [
    "domain_of", "domain_to_module", "get_parser", "parser_for_url", "known_domains",
]
