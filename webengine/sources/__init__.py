"""База знаний об источниках — что чем фетчить, какие парсеры, как строить ссылки.

Истина — набор JSON-файлов `webengine/sources/<domain>.json` (по файлу на домен).
Их правят И руками (ты), И система (скилл probe-fetcher дописывает найденную стратегию
через `upsert`). Формат — plain JSON, без схемы-валидатора, чтобы редактировать без боли:

    {
      "domain": "dns-shop.ru",
      "name": "DNS", "kind": "store", "region": "RU",
      "fetch":   {"strategy": "undetected_adblock", "wait_css": null,
                  "scroll": true, "needs_browser": true},
      "parsers": {"detail": "dns_shop_ru", "listing": "dns_shop_ru"},
      "urls": {
        "search":  "https://www.dns-shop.ru/search/?q={q}",
        "catalog": "https://www.dns-shop.ru/catalog/{category}/",
        "filters": {"price_min": "p.5_min={v}", "price_max": "p.5_max={v}"}
      },
      "notes": "..."
    }

`fetch.strategy` — кураторская истина (можно ЗАПИНИТЬ способ); быстрый авто-кэш
способа по домену живёт отдельно в `fetcher_memory.json` (его ведёт сам фетчер).

Зависимостей нет (только stdlib) — модуль импортируется оффлайн, без фетчера/парсеров.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlsplit

_PKG_DIR = Path(__file__).resolve().parent          # примеры, приехавшие с китом


def _dirs() -> list[Path]:
    """Где живёт база знаний о сайтах: сперва ТВОЯ папка (переживает обновление пакета),
    затем встроенные примеры. Одноимённый файл из твоей папки перекрывает встроенный."""
    from ..fetcher.paths import sources_dir
    user = sources_dir()
    return ([user] if user.exists() else []) + [_PKG_DIR]


def _write_dir() -> Path:
    """Куда ПИШЕМ (upsert/set_profile): всегда в свою папку — каталог пакета read-only."""
    from ..fetcher.paths import sources_dir
    d = sources_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _json_files() -> list[Path]:
    """Все файлы базы; при совпадении имён побеждает первый каталог (твой)."""
    seen: dict[str, Path] = {}
    for d in _dirs():
        for p in sorted(d.glob("*.json")):
            seen.setdefault(p.name, p)
    return [seen[k] for k in sorted(seen)]


@dataclass
class Source:
    """Одна запись базы знаний (зеркало JSON). Вложенное держим dict'ами — так проще
    править руками и не падать на незнакомых ключах."""

    domain: str
    name: str = ""
    kind: str = "store"               # marketplace | store | classifieds | search_engine
    region: str = "RU"
    fetch: dict = field(default_factory=dict)     # strategy/wait_css/scroll/scroll_wait_css/captcha
    parsers: dict = field(default_factory=dict)   # detail -> module, listing -> module
    urls: dict = field(default_factory=dict)      # search / catalog / product / filters{}
    flows: dict = field(default_factory=dict)     # detail/listing -> [шаги] (см. fetcher.steps)
    filters_click: dict = field(default_factory=dict)  # имя -> [шаги] (фильтры кликом, не URL)
    # Знания о категориях, накопленные живой разведкой (webengine.session): по слагу категории
    # — её url/native_id, список доступных фильтров, кодировка значений фильтра в URL и т.п.
    # Свободная форма (правится руками и системой), сериализуется как есть.
    categories: dict = field(default_factory=dict)
    # Живой «профиль магазина», который агент копит по ходу подбора: ассортимент (что есть/
    # чего мало), размер сети категорий, ум поиска и — главное — разница между текстовым
    # ПОИСКОМ и походом по КАТАЛОГУ+ФИЛЬТРАМ. Именованные поля обновляются, `log` копит
    # датированные заметки. Заполняется через set_profile()/CLI `sources profile`.
    profile: dict = field(default_factory=dict)
    subdomains: dict = field(default_factory=dict)     # host -> частичный оверрайд (deep-merge)
    notes: str = ""

    # --- удобные геттеры (без падений на отсутствующих ключах) ---
    @property
    def strategy(self) -> str | None:
        return self.fetch.get("strategy")

    @property
    def needs_browser(self) -> bool:
        return bool(self.fetch.get("needs_browser"))

    def parser_module(self, kind: str = "detail") -> str | None:
        return self.parsers.get(kind)

    def flow(self, kind: str) -> list:
        """Шаги сценария (flows.detail / flows.listing) — [] если нет."""
        return self.flows.get(kind) or []

    def filter_steps(self, name: str) -> list:
        """Шаги клик-фильтра по имени — [] если нет."""
        return self.filters_click.get(name) or []

    def to_dict(self) -> dict:
        d = {
            "domain": self.domain, "name": self.name, "kind": self.kind,
            "region": self.region, "fetch": self.fetch, "parsers": self.parsers,
            "urls": self.urls,
        }
        if self.flows:
            d["flows"] = self.flows
        if self.filters_click:
            d["filters_click"] = self.filters_click
        if self.categories:
            d["categories"] = self.categories
        if self.profile:
            d["profile"] = self.profile
        if self.subdomains:
            d["subdomains"] = self.subdomains
        d["notes"] = self.notes
        return d


def _norm_domain(domain: str | None) -> str | None:
    """Хост без схемы/`www.`, нижний регистр. None — если не вытащить."""
    if not domain:
        return None
    s = domain.strip().lower()
    if "://" in s:
        s = urlsplit(s).hostname or s
    elif "/" in s:
        s = s.split("/", 1)[0]
    if not s:
        return None
    return s[4:] if s.startswith("www.") else s


_CACHE: dict[str, Source] | None = None


def _load() -> dict[str, Source]:
    out: dict[str, Source] = {}
    for f in _json_files():
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            # НЕ молчать: битый JSON раньше тихо выключал источник из ВСЕЙ базы (list/show/
            # profile его не видели), а ферма продолжала ходить туда напрямую — расхождение
            # путей загрузки заметили только случайно (2026-07-13, dns-shop.ru.json).
            import sys
            print(f"[sources] БИТЫЙ JSON пропущен: {f.name} — {e}", file=sys.stderr)
            continue
        dom = _norm_domain(data.get("domain")) or f.stem
        out[dom] = Source(
            domain=dom,
            name=data.get("name", ""),
            kind=data.get("kind", "store"),
            region=data.get("region", "RU"),
            fetch=data.get("fetch", {}) or {},
            parsers=data.get("parsers", {}) or {},
            urls=data.get("urls", {}) or {},
            flows=data.get("flows", {}) or {},
            filters_click=data.get("filters_click", {}) or {},
            categories=data.get("categories", {}) or {},
            profile=data.get("profile", {}) or {},
            subdomains=data.get("subdomains", {}) or {},
            notes=data.get("notes", ""),
        )
    return out


def _deep_merge(base: dict, override: dict) -> dict:
    """Рекурсивный мёрж словарей (override поверх base). Списки/скаляры — заменяются."""
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _registry(refresh: bool = False) -> dict[str, Source]:
    global _CACHE
    if _CACHE is None or refresh:
        _CACHE = _load()
    return _CACHE


def _source_from_dict(d: dict) -> Source:
    return Source(
        domain=_norm_domain(d.get("domain")) or d.get("domain", ""),
        name=d.get("name", ""), kind=d.get("kind", "store"), region=d.get("region", "RU"),
        fetch=d.get("fetch", {}) or {}, parsers=d.get("parsers", {}) or {},
        urls=d.get("urls", {}) or {}, flows=d.get("flows", {}) or {},
        filters_click=d.get("filters_click", {}) or {}, categories=d.get("categories", {}) or {},
        profile=d.get("profile", {}) or {}, subdomains=d.get("subdomains", {}) or {},
        notes=d.get("notes", ""),
    )


def get_source(domain: str | None, refresh: bool = False) -> Source | None:
    """Source по домену. Поддомен матчит зарегистрированный (m.avito.ru -> avito.ru), а если
    у базы есть оверрайд для ПОЛНОГО хоста в `subdomains` — он глубоко мёржится поверх базы."""
    d = _norm_domain(domain)
    if not d:
        return None
    reg = _registry(refresh=refresh)
    base = reg.get(d)
    if base is None:
        for dom, src in reg.items():
            if d == dom or d.endswith("." + dom):
                base = src
                break
    if base is None:
        return None
    override = base.subdomains.get(d)
    if override:
        merged = _deep_merge(base.to_dict(), override)
        merged["subdomains"] = {}        # на смёрженном оверрайды уже не нужны
        return _source_from_dict(merged)
    return base


def all_sources(*, kinds: tuple[str, ...] | None = None,
                with_parser: bool | None = None) -> list[Source]:
    """Все источники базы. `kinds` фильтрует по типу; `with_parser=True` — только те,
    у кого есть хоть какой-то парсер (detail|listing)."""
    out = list(_registry().values())
    if kinds is not None:
        out = [s for s in out if s.kind in kinds]
    if with_parser is True:
        out = [s for s in out if s.parsers]
    elif with_parser is False:
        out = [s for s in out if not s.parsers]
    return sorted(out, key=lambda s: s.domain)


def known_domains() -> list[str]:
    return sorted(_registry().keys())


def build_url(source: "Source | str", kind: str = "search", *, query: str | None = None,
              params: dict | None = None, filters: dict | None = None) -> str:
    """Собрать ссылку из шаблона источника.

      build_url(src, "search", query="видеокамера")
      build_url(src, "catalog", params={"category": "videokamery"},
                filters={"price_min": 1000, "price_max": 5000})

    {q} -> URL-энкоднутый query; {name} -> params[name]; filters -> хвост из
    `urls.filters` (каждый фильтр = шаблон с {v}), приклеивается через ? или &.
    URL не выдумываем — только подстановка в заданные шаблоны.
    """
    src = source if isinstance(source, Source) else get_source(source)
    if src is None:
        raise KeyError(f"источник не в базе: {source}")
    tmpl = src.urls.get(kind)
    if not tmpl:
        raise KeyError(f"у {src.domain} нет шаблона '{kind}' (есть: {list(src.urls)})")
    url = tmpl
    if query is not None:
        # некоторые сайты ждут запрос в своей кодировке (OnlineTrade — cp1251), а не UTF-8.
        enc = src.fetch.get("query_encoding") or "utf-8"
        url = url.replace("{q}", quote(query, safe="", encoding=enc, errors="replace"))
    for k, v in (params or {}).items():
        url = url.replace("{" + k + "}", quote(str(v), safe=""))
    if filters:
        ftpl = src.urls.get("filters", {}) or {}
        frags = [ftpl[k].replace("{v}", quote(str(v), safe=""))
                 for k, v in filters.items() if k in ftpl]
        if frags:
            url += ("&" if "?" in url else "?") + "&".join(frags)
    return url


def build_search_url(source: "Source | str", query: str) -> str:
    """Короткий хелпер для самого частого кейса (поиск по строке)."""
    return build_url(source, "search", query=query)


def build_category_url(source: "Source | str", category: str,
                       filters: dict | None = None) -> str:
    """Собрать URL категории С ФИЛЬТРАМИ из разведанных параметров (categories.<cat>).

      build_category_url(src, "processory", {"Сокет": "AM4"})
      → https://www.dns-shop.ru/catalog/.../processory/?f[1zs]=1p2j

    Фильтр на сайтах = параметр URL; хеши значений добываются живой сессией один раз
    (session.record_filter) и кэшируются. Без браузера — просто сборка ссылки.
    """
    src = source if isinstance(source, Source) else get_source(source)
    if src is None:
        raise KeyError(f"источник не в базе: {source}")
    cat = src.categories.get(category)
    if not cat:
        raise KeyError(f"у {src.domain} не разведана категория '{category}' "
                       f"(есть: {[c for c in src.categories if not c.startswith('_')]})")
    url = cat.get("url")
    if not url:
        raise KeyError(f"у категории '{category}' нет url")
    fd = cat.get("filters_detail", {}) or {}
    frags: list[str] = []
    for group, value in (filters or {}).items():
        g = fd.get(group)
        if not g:
            raise KeyError(f"фильтр '{group}' не разведан для '{category}' (есть: {list(fd)})")
        key, vals = g.get("param_key"), g.get("values", {}) or {}
        h = vals.get(str(value))
        if h is None:
            raise KeyError(f"значение '{value}' фильтра '{group}' не разведано "
                           f"(есть: {list(vals)}); добудь его session.record_filter")
        frags.append(f"{key}={h}")
    if frags:
        url += ("&" if "?" in url else "?") + "&".join(frags)
    return url


def upsert(source: Source) -> Path:
    """Записать/обновить JSON источника (probe-fetcher сюда сохраняет находки).
    Возвращает путь к файлу. Инвалидирует кэш."""
    global _CACHE
    dom = _norm_domain(source.domain) or source.domain
    path = _write_dir() / f"{dom}.json"
    path.write_text(json.dumps(source.to_dict(), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    _CACHE = None
    return path


PROFILE_KEYS = ("assortment", "category_tree", "search_smart", "search_vs_catalog")


def set_profile(domain: str, *, assortment: str | None = None,
                category_tree: str | None = None, search_smart: str | None = None,
                search_vs_catalog: str | None = None, note: str | None = None) -> Path:
    """Обновить «профиль магазина» и записать. Именованные измерения (что есть/чего мало,
    размер сети категорий, ум поиска, разница поиск↔каталог+фильтры) перезаписываются, если
    заданы; `note` — добавляется в датированный `log`. Возвращает путь к файлу."""
    from datetime import date
    src = get_source(domain, refresh=True)
    if src is None:
        raise KeyError(f"источник не в базе: {domain}")
    prof = src.profile
    for key, val in (("assortment", assortment), ("category_tree", category_tree),
                     ("search_smart", search_smart), ("search_vs_catalog", search_vs_catalog)):
        if val:
            prof[key] = val.strip()
    if note:
        prof.setdefault("log", []).append(f"{date.today().isoformat()}: {note.strip()}")
    prof["updated_at"] = date.today().isoformat()
    return upsert(src)


def validate() -> list[tuple[str, str]]:
    """Пройти по всем sources/*.json, вернуть [(имя_файла, текст_ошибки), …] для битых —
    для `python -m webengine.sources validate` и ручной проверки после правок агентом."""
    bad: list[tuple[str, str]] = []
    for f in _json_files():
        try:
            json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            bad.append((f.name, str(e)))
    return bad


__all__ = [
    "Source", "get_source", "all_sources", "known_domains",
    "build_url", "build_search_url", "build_category_url", "set_profile", "upsert",
    "validate",
]
