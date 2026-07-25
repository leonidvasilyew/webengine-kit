"""Фетчер: «дай страницу по URL», а КАК — решает он сам.

Лестница из трёх ступеней (requests → curl_cffi → тёплая ферма на nodriver), порядок под
домен строится из накопленной статистики, общий пул кук делает один логин доступным всем
ступеням, блок/капчу можно передать человеку в окно фермы.

Публичный контракт:
    from webengine.fetcher import fetch, FetchResult, FetchOptions
    res = fetch(url, opts=None)              # один URL
    results = fetch_many([url1, url2, ...])  # параллельно
    login("example.com")                     # вход в аккаунт руками, куки → в общий пул

Пул кук — `webengine.fetcher.cookies` (и CLI `python -m webengine.fetcher cookies`).
"""

from .core import (
    DEFAULT_LADDER,
    FetchOptions,
    FetchResult,
    fetch,
    fetch_many,
    login,
)
from .memory import DomainMemory, default_memory, domain_of
from .paths import home, profiles_root

__all__ = [
    "fetch",
    "fetch_many",
    "login",
    "FetchResult",
    "FetchOptions",
    "DEFAULT_LADDER",
    "DomainMemory",
    "default_memory",
    "domain_of",
    "home",
    "profiles_root",
]
