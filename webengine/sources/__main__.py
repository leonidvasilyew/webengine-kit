"""CLI базы знаний об источниках.

  python -m webengine.sources                       список всех записей
  python -m webengine.sources show dns-shop.ru      показать запись (+ какие шаблоны есть)
  python -m webengine.sources url dns-shop.ru --kind search --q "видеокамера" \
        --filter price_range=3000-9000               собрать ссылку из шаблона+фильтров

Печатает в utf-8. JSON-файлы базы лежат рядом (webengine/sources/<domain>.json) — правь руками.
"""

from __future__ import annotations

import argparse
import json
import sys

from . import all_sources, build_url, get_source, known_domains, set_profile, validate


def _kv(items):
    out = {}
    for it in items or []:
        if "=" in it:
            k, v = it.split("=", 1)
            out[k] = v
    return out


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    p = argparse.ArgumentParser(prog="python -m webengine.sources",
                                description="База знаний об источниках.")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("list", help="список всех записей (по умолчанию)")

    s_show = sub.add_parser("show", help="показать запись источника")
    s_show.add_argument("domain")

    s_url = sub.add_parser("url", help="собрать ссылку из шаблона")
    s_url.add_argument("domain")
    s_url.add_argument("--kind", default="search", help="search|catalog|product|... (по умолч. search)")
    s_url.add_argument("--q", "--query", help="строка запроса ({q})")
    s_url.add_argument("--param", action="append", metavar="name=value",
                       help="подстановка {name} (можно несколько)")
    s_url.add_argument("--filter", action="append", metavar="name=value",
                       help="фильтр из urls.filters (можно несколько)")

    s_prof = sub.add_parser("profile", help="записать «профиль магазина» (что есть/чего мало, "
                                            "категории, ум поиска, поиск vs каталог+фильтры)")
    s_prof.add_argument("domain")
    s_prof.add_argument("--assortment", help="что есть / чего мало (ассортимент)")
    s_prof.add_argument("--categories", dest="category_tree", help="размер/устройство сети категорий")
    s_prof.add_argument("--search", dest="search_smart", help="насколько умный поиск")
    s_prof.add_argument("--search-vs-catalog", dest="search_vs_catalog",
                        help="разница между текст-поиском и каталогом+фильтрами")
    s_prof.add_argument("--note", help="свободная датированная заметка (в log)")

    sub.add_parser("validate", help="проверить все sources/*.json на валидный JSON — "
                                    "битый файл молча выпадает из базы, без этого не видно")

    args = p.parse_args(argv)
    cmd = args.cmd or "list"

    if cmd == "list":
        print(f"{'домен':<22} {'kind':<13} {'стратегия':<20} парсеры")
        print("-" * 70)
        for s in all_sources():
            strat = s.strategy or "(ладдер)"
            pars = ",".join(f"{k}:{v}" for k, v in s.parsers.items()) or "—"
            print(f"{s.domain:<22} {s.kind:<13} {strat:<20} {pars}")
        return 0

    if cmd == "show":
        src = get_source(args.domain)
        if not src:
            print(f"нет в базе: {args.domain}. Известны: {known_domains()}", file=sys.stderr)
            return 1
        print(json.dumps(src.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if cmd == "url":
        src = get_source(args.domain)
        if not src:
            print(f"нет в базе: {args.domain}", file=sys.stderr)
            return 1
        try:
            url = build_url(src, args.kind, query=args.q,
                            params=_kv(args.param), filters=_kv(args.filter))
        except KeyError as e:
            print(f"не собрать: {e}", file=sys.stderr)
            return 1
        print(url)
        return 0

    if cmd == "profile":
        try:
            path = set_profile(args.domain, assortment=args.assortment,
                               category_tree=args.category_tree, search_smart=args.search_smart,
                               search_vs_catalog=args.search_vs_catalog, note=args.note)
        except KeyError as e:
            print(e, file=sys.stderr)
            return 1
        print(f"профиль {args.domain} обновлён: {path}")
        print(json.dumps(get_source(args.domain, refresh=True).profile, ensure_ascii=False, indent=2))
        return 0

    if cmd == "validate":
        bad = validate()
        if not bad:
            print(f"OK — все {len(known_domains())} источников валидны")
            return 0
        for name, err in bad:
            print(f"[БИТ] {name}: {err}", file=sys.stderr)
        print(f"\n{len(bad)} битых файлов — не видны ни в list/show, ни агенту через "
              f"source-db (хотя ферма может ходить туда напрямую по домену — расхождение "
              f"путей загрузки).", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
