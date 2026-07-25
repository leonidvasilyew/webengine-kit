"""Одношаговый scrape: URL → JSON готовым парсером домена.

  python -m webengine.scrape <url>                карточка → JSON
  python -m webengine.scrape <url> --listing      выдача/каталог → список JSON
  python -m webengine.scrape <url> --strategy farm --out page.html

Связывает три части движка: берёт из `sources` подсказки по сайту (чем фетчить, чего
дождаться, какой рецепт применить), тянет страницу `fetcher`'ом (лестница + память),
разбирает `parser_factory`.

Аномалии печатаются в stderr, чтобы их видел вызывающий (в том числе агент):
  [нет парсера]  — для домена парсера ещё нет (HTML сохранён — повод позвать make-parser);
  [пустые поля]  — парсер отработал, но ключевые поля пусты (вероятен дрейф вёрстки);
  [fetch FAIL]   — страницу не достали (сеть/антибот/ферма не поднята).
JSON уходит в stdout (ensure_ascii=False), поэтому вывод можно пайпить дальше.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from . import parser_factory, sources  # noqa: F401 — parser_factory нужен как пакет
from .common import RunLog
from .parser_factory import NoParserError, parse_detail, parse_listing, registry, schema


def _og_image(html: str | None) -> str | None:
    """Главная картинка страницы из og:image / twitter:image (порядок атрибутов любой).
    Универсальный запасной вариант, когда парсер не достал галерею."""
    if not html:
        return None
    for prop in (r"og:image", r"twitter:image"):
        for pat in (rf'<meta[^>]+(?:property|name)=["\']{prop}["\'][^>]+content=["\']([^"\']+)',
                    rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{prop}["\']'):
            m = re.search(pat, html, re.I)
            if m and m.group(1).startswith("http"):
                return m.group(1)
    return None


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    p = argparse.ArgumentParser(
        prog="python -m webengine.scrape",
        description="Фетч + разбор готовым парсером домена → JSON.",
    )
    p.add_argument("url", help="URL страницы")
    p.add_argument("--listing", action="store_true", help="разобрать как страницу выдачи")
    p.add_argument("--strategy", choices=("requests", "curl_cffi", "farm"),
                   help="принудительная ступень (в обход памяти и базы источников)")
    p.add_argument("--out", metavar="FILE", help="сохранить полученный HTML в файл")
    p.add_argument("--no-pause", action="store_true", help="не звать пользователя на капчу")
    p.add_argument("--captcha", choices=("wait", "skip", "service"), default=None,
                   help="режим капчи: wait позвать тебя в окно фермы | skip пропустить | "
                        "service отдать решателю (по умолч.: env WEBENGINE_CAPTCHA_MODE)")
    args = p.parse_args(argv)

    # Фетчер импортируем здесь, чтобы --help был мгновенным.
    from .fetcher import FetchOptions, fetch

    log = RunLog("scrape", echo=False)
    src = sources.get_source(args.url)
    kind = "listing" if args.listing else "detail"

    # Рецепт сайта (flows) исполняет ФЕРМА — ей и передаём его имя. Если рецепт есть, а
    # ступень не задана явно, лестница всё равно попробует HTTP: рецепт нужен не всегда
    # (часть сайтов отдаёт нужную страницу прямой ссылкой).
    flow = kind if (src and src.flow(kind)) else None

    opts = FetchOptions(
        force_strategy=args.strategy or (src.strategy if src else None),
        flow=flow,
        wait_css=(src.fetch.get("wait_css") if src else None),
        scroll=bool(src.fetch.get("scroll")) if src else False,
        captcha_pause=not args.no_pause,
        captcha_mode=args.captcha,
        captcha_patterns=(src.fetch.get("captcha") if src else None),
        log=log,
    )

    rc = 0
    try:
        res = fetch(args.url, opts)
        if args.out and res.html:
            op = Path(args.out)
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(res.html, encoding="utf-8")
            print(f"HTML -> {args.out}", file=sys.stderr)
        if not res.html:
            print(f"[fetch FAIL] {res.strategy}: {res.error or 'нет HTML'}", file=sys.stderr)
            if res.meta.get("farm_down"):
                print("  ферма не поднята — подними её: `webengine farm serve`", file=sys.stderr)
            return 1
        # НЕ полагаемся на res.ok: детект блока ненадёжен (обычные страницы тащат слово
        # captcha в скриптах). Арбитр — ПАРСЕР: есть данные → страница живая.
        if not res.ok:
            print(f"[note] фетчер пометил блок ({res.strategy}); проверяю парсером…",
                  file=sys.stderr)

        url = res.final_url or args.url
        domain = registry.domain_of(url)
        try:
            if args.listing:
                offers = parse_listing(res.html, url, log=log)
                print(json.dumps(offers, ensure_ascii=False, indent=2))
                if offers:
                    print(f"[ok] выдача: {len(offers)} позиций ({res.strategy})", file=sys.stderr)
                else:
                    rc = 2
                    print(f"[пусто] 0 позиций ({res.strategy}) — "
                          f"{'вероятен реальный блок/капча' if not res.ok else 'не та страница или дрейф вёрстки'}",
                          file=sys.stderr)
            else:
                product = parse_detail(res.html, url, log=log)
                if not product.get("images"):
                    og = _og_image(res.html)
                    if og:
                        product["images"] = [og]
                print(json.dumps(product, ensure_ascii=False, indent=2))
                missing = [k for k in schema.KEY_FIELDS if schema.is_empty(product.get(k))]
                if missing:
                    rc = 2
                    print(f"[пустые поля] {domain}: {', '.join(missing)} — вероятен дрейф вёрстки",
                          file=sys.stderr)
                else:
                    print(f"[ok] карточка ({res.strategy})", file=sys.stderr)
        except NoParserError as e:
            print(f"[нет парсера] {e} — HTML получен ({res.strategy}); "
                  f"напиши парсер (навык make-parser) и повтори", file=sys.stderr)
            if args.out:
                print(f"HTML лежит: {args.out}", file=sys.stderr)
            rc = 3
    finally:
        log.close(ok=(rc == 0))

    print(f"\nдебаг-архив: {log.dir}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
