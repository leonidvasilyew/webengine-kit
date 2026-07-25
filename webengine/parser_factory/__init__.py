"""Parser factory — парсеры страниц по доменам + генерация и самолечение.

Публичный контракт (на него опирается Researcher):
    from webengine.parser_factory import parse_detail, parse_listing
    product = parse_detail(html, url)     # карточка товара -> ParsedProduct (dict)
    offers  = parse_listing(html, url)    # страница выдачи  -> list[dict]

Диспетчер по домену сам находит нужный парсер в реестре (registry). Нет парсера ->
NoParserError (или запуск генерации при auto_generate=True). После парсинга проверяем
полноту по KEY_FIELDS и, если есть baseline и пакет страниц, детектим дрейф вёрстки
(drift) — при дрейфе зовём перегенерацию (самолечение).

Подробности и тестирование: webengine/parser_factory/README.md.
"""

from __future__ import annotations

from . import drift, generator, registry, schema
from .drift import DriftReport, detect_drift, record_baseline
from .static_snapshot import make_static
from .schema import (
    FIELDS,
    KEY_FIELDS,
    ensure_fields,
    make_product,
    non_empty_fields,
    validate,
)


class NoParserError(LookupError):
    """Для домена нет парсера в реестре."""

    def __init__(self, domain: str | None):
        self.domain = domain
        known = ", ".join(registry.known_domains()) or "(пусто)"
        super().__init__(
            f"нет парсера для домена {domain!r}. Известные домены: {known}. "
            f"Сгенерируй парсер: generator.generate({domain!r}, html_snapshot)."
        )


def parse_detail(
    html: str,
    url: str,
    *,
    log=None,
    auto_generate: bool = False,
    html_snapshot_path=None,
) -> dict:
    """Карточка товара -> ParsedProduct (плоский dict канонической формы).

    Нет парсера для домена -> NoParserError (или генерация при auto_generate=True,
    нужен html_snapshot_path). Результат добивается до канонической формы; пустота
    KEY_FIELDS логируется событием missing_fields."""
    domain = registry.domain_of(url)
    if log is not None:
        log.event("parse_start", mode="detail", url=url, domain=domain)

    parser = registry.get_parser(domain)
    if parser is None:
        if auto_generate and html_snapshot_path is not None:
            if log is not None:
                log.event("regenerate", reason="no_parser", domain=domain)
            generator.generate(domain, html_snapshot_path, log=log)
            parser = registry.get_parser(domain, refresh=True)
        if parser is None:
            if log is not None:
                log.event("parse_error", url=url, domain=domain, error="no_parser")
            raise NoParserError(domain)

    raw = parser.parse_detail(html, url)
    product = ensure_fields(raw)

    missing = [f for f in KEY_FIELDS if schema.is_empty(product.get(f))]
    if missing and log is not None:
        log.event("missing_fields", url=url, domain=domain, fields=missing)
    if log is not None:
        log.event("parse_done", mode="detail", url=url, domain=domain,
                  non_empty=sorted(non_empty_fields(product)), missing_key=missing)
    return product


def parse_listing(html: str, url: str, *, log=None) -> list[dict]:
    """Страница выдачи -> список кратких офферов."""
    domain = registry.domain_of(url)
    if log is not None:
        log.event("parse_start", mode="listing", url=url, domain=domain)

    parser = registry.get_parser(domain)
    if parser is None:
        if log is not None:
            log.event("parse_error", url=url, domain=domain, error="no_parser")
        raise NoParserError(domain)

    fn = getattr(parser, "parse_listing", None)
    offers = fn(html, url) if callable(fn) else []
    if log is not None:
        log.event("parse_done", mode="listing", url=url, domain=domain,
                  offers=len(offers))
    return offers


def check_drift(domain: str, products: list[dict], *, log=None,
                auto_regenerate: bool = False, html_snapshot_path=None) -> DriftReport:
    """Сверить пакет распарсенных продуктов с baseline домена. При дрейфе —
    залогировать и (опц.) запустить перегенерацию парсера."""
    rep = detect_drift(domain, products)
    if log is not None:
        log.event("drift_check", **rep.to_dict())
    if rep.drifted:
        if log is not None:
            log.event("drift", domain=domain, reason=rep.reason,
                      lost_key_fields=rep.lost_key_fields)
        if auto_regenerate and html_snapshot_path is not None:
            if log is not None:
                log.event("regenerate", reason="drift", domain=domain)
            generator.generate(domain, html_snapshot_path, regenerate=True, log=log)
    return rep


__all__ = [
    "parse_detail", "parse_listing", "check_drift",
    "NoParserError",
    "make_product", "ensure_fields", "validate", "non_empty_fields",
    "FIELDS", "KEY_FIELDS",
    "DriftReport", "detect_drift", "record_baseline",
    "make_static",
    "registry", "generator", "schema", "drift",
]
