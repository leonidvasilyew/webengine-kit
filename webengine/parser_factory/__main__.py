"""CLI парсер-фабрики — тестирование в одиночку, без сети.

  python -m webengine.parser_factory page.html --url https://citilink.ru/product/...
  python -m webengine.parser_factory page.html --listing
  python -m webengine.parser_factory a.html b.html --record-baseline --domain citilink.ru
  python -m webengine.parser_factory a.html b.html --drift --domain citilink.ru

Печатает JSON (ensure_ascii=False) и пишет дебаг-архив debug/parser_factory/<run_id>/
через RunLog (события parse_start/parse_done/missing_fields/drift/regenerate).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..common import RunLog
from . import (
    NoParserError,
    check_drift,
    parse_detail,
    parse_listing,
    record_baseline,
    registry,
    schema,
)


def _url_for(path: Path, explicit: str | None, domain: str | None) -> str:
    # приоритет: явный --url; иначе домен из --domain; иначе заглушка из имени файла
    if explicit:
        return explicit
    if domain:
        return f"https://{domain}/{path.stem}"
    return f"https://{path.stem.replace('_', '.')}/"


def main(argv=None) -> int:
    # консоль на Windows бывает cp1251 и давится кириллицей — печатаем через utf-8
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    p = argparse.ArgumentParser(
        prog="python -m webengine.parser_factory",
        description="Парсер-фабрика: разбор сохранённого HTML в ParsedProduct.",
    )
    p.add_argument("files", nargs="+", help="HTML-файл(ы) для разбора")
    p.add_argument("--url", help="URL страницы (для определения домена и поля url)")
    p.add_argument("--domain", help="домен явно (для --record-baseline/--drift)")
    p.add_argument("--listing", action="store_true", help="разобрать как страницу выдачи")
    p.add_argument("--record-baseline", action="store_true",
                   help="записать baseline ожидаемых полей по этим страницам")
    p.add_argument("--drift", action="store_true",
                   help="проверить дрейф вёрстки против baseline домена")
    args = p.parse_args(argv)

    log = RunLog("parser_factory", echo=False)
    rc = 0
    try:
        files = [Path(f) for f in args.files]
        products: list[dict] = []
        domain = args.domain

        for f in files:
            if not f.exists():
                print(f"нет файла: {f}", file=sys.stderr)
                rc = 1
                continue
            html = f.read_text(encoding="utf-8", errors="replace")
            url = _url_for(f, args.url, domain)
            log.artifact(f"input_{f.name}", html, source=str(f))
            domain = domain or registry.domain_of(url)

            try:
                if args.listing:
                    offers = parse_listing(html, url, log=log)
                    print(json.dumps(offers, ensure_ascii=False, indent=2))
                else:
                    product = parse_detail(html, url, log=log)
                    products.append(product)
                    log.artifact(f"parsed_{f.stem}.json",
                                 json.dumps(product, ensure_ascii=False, indent=2))
                    if not (args.record_baseline or args.drift):
                        print(json.dumps(product, ensure_ascii=False, indent=2))
                        missing = [k for k in schema.KEY_FIELDS
                                   if schema.is_empty(product.get(k))]
                        if missing:
                            print(f"\n[!] пустые ключевые поля: {', '.join(missing)}",
                                  file=sys.stderr)
            except NoParserError as e:
                print(f"\n[нет парсера] {e}", file=sys.stderr)
                log.event("parse_error", file=str(f), error=str(e))
                rc = 1

        if args.record_baseline and products and domain:
            data = record_baseline(domain, products)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            log.event("baseline_recorded", domain=domain,
                      expected=data.get("expected_fields"))

        if args.drift and products and domain:
            rep = check_drift(domain, products, log=log)
            print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
            if rep.drifted:
                rc = 2  # дрейф — отдельный код возврата
    finally:
        log.close(ok=(rc == 0))

    print(f"\nдебаг-архив: {log.dir}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
