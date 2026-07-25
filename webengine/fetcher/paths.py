"""Где кит хранит СВОИ данные: профиль браузера, куки-джар, память доменов, снимки.

Кит ставится через pip, поэтому писать рядом с кодом (в site-packages) нельзя — всё
состояние живёт в пользовательской папке данных:

  Windows   %LOCALAPPDATA%\\webengine
  прочие    $XDG_DATA_HOME/webengine   либо  ~/.local/share/webengine

`WEBENGINE_HOME` перекрывает корень целиком (удобно держать состояние рядом с проектом).
Отдельные env-переменные перекрывают конкретные пути и имеют приоритет над HOME.

Здесь НЕТ тяжёлых импортов — модуль грузится где угодно, в том числе в CLI-путях,
которым важен быстрый старт.
"""

from __future__ import annotations

import os
from pathlib import Path


def home() -> Path:
    """Корень состояния кита. Создаётся по требованию (mkdir делают вызывающие)."""
    env = os.environ.get("WEBENGINE_HOME")
    if env:
        return Path(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")
    return Path(base) / "webengine"


def profiles_root() -> Path:
    """Корень Chrome-профилей (`WEBENGINE_FETCHER_PROFILES` перекрывает)."""
    env = os.environ.get("WEBENGINE_FETCHER_PROFILES")
    return Path(env) if env else home() / "profiles"


def cookies_root() -> Path:
    """Общий куки-пул: один джар на домен (см. cookies.py)."""
    return profiles_root() / "_cookies"


def memory_path() -> Path:
    """Файл памяти доменов и статистики стратегий (`WEBENGINE_FETCHER_MEMORY`)."""
    env = os.environ.get("WEBENGINE_FETCHER_MEMORY")
    return Path(env) if env else home() / "fetcher_memory.json"


def debug_root() -> Path:
    """Дебаг-архив прогонов (`WEBENGINE_DEBUG_DIR`)."""
    env = os.environ.get("WEBENGINE_DEBUG_DIR")
    return Path(env) if env else home() / "debug"


def shots_dir() -> Path:
    """Куда ферма кладёт PNG интерактива — их читает агент (`WEBENGINE_FARM_SHOTS`)."""
    env = os.environ.get("WEBENGINE_FARM_SHOTS")
    d = Path(env) if env else debug_root() / "farm"
    d.mkdir(parents=True, exist_ok=True)
    return d


def parsers_dir() -> Path:
    """Куда кладутся парсеры, написанные ПОД ТЕБЯ (`WEBENGINE_PARSERS`).

    Отдельно от кода намеренно: пакет обновляется через pip и его каталог может быть
    read-only, а твои парсеры должны это пережить. Реестр смотрит сюда ПЕРВЫМ делом,
    а во встроенную папку пакета — вторым."""
    env = os.environ.get("WEBENGINE_PARSERS")
    return Path(env) if env else home() / "parsers"


def sources_dir() -> Path:
    """Куда кладётся ТВОЯ база знаний о сайтах (`WEBENGINE_SOURCES`) — по той же причине,
    что и парсеры. Встроенные примеры лежат в пакете и служат образцом."""
    env = os.environ.get("WEBENGINE_SOURCES")
    return Path(env) if env else home() / "sources"


def safe(name: str) -> str:
    """Имя домена → безопасное имя файла/папки."""
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name) or "x"


def profile_path_for(key: str) -> Path:
    """Папка профиля браузера под домен/ключ. Ферма живёт в `_farm`."""
    return profiles_root() / safe(key)


# Историческое имя (код фермы звал pool._safe) — оставлено, чтобы не плодить diff.
_safe = safe

__all__ = ["home", "profiles_root", "cookies_root", "memory_path", "debug_root",
           "shots_dir", "parsers_dir", "sources_dir", "safe", "_safe", "profile_path_for"]
