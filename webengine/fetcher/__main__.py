"""CLI фетчера.

  python -m webengine.fetcher <url> [url2 ...]         достать страницы (лестница)
  python -m webengine.fetcher <url> --strategy farm    принудительная ступень
  python -m webengine.fetcher --stats [домен]          статистика ступеней по доменам
  python -m webengine.fetcher --login <домен>          войти в аккаунт в окне фермы
  python -m webengine.fetcher cookies …                общий пул кук (см. ниже)

Пул кук:
  cookies list                     что лежит в пуле (без значений)
  cookies show <домен> [--reveal]  куки домена по одной; значения замаскированы
  cookies rm <домен> [--name N …]  удалить домен целиком или отдельные куки
  cookies prune [домен]            выкинуть протухшие
  cookies clear --yes              стереть пул целиком

Печатает таблицу (домен, ступень, статус, размер HTML, время); HTML-снимки и events.jsonl
складываются в дебаг-архив.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from ..common import RunLog
from . import cookies as cookie_pool
from .core import FetchOptions, fetch_many, login
from .memory import default_memory, domain_of


def _print_stats(domain: str | None) -> None:
    """Таблица статистики ступеней из памяти доменов (пишут и лестница, и ферма). По ней
    видно, какой способ для домена лучший по успеху и скорости."""
    snap = default_memory().snapshot()
    items = sorted(snap.items()) if domain is None else [(domain, snap.get(domain) or {})]
    W = 88
    print("-" * W)
    print(f"  {'домен':<24} {'ступень':<18} {'ok':>4} {'fail':>5} {'доля':>6} "
          f"{'ema,с':>7}  last_ok")
    print("-" * W)
    shown = 0
    for dom, rec in items:
        stats = (rec or {}).get("stats") or {}
        for strat, st in sorted(stats.items()):
            n = st.get("ok", 0) + st.get("fail", 0)
            rate = f"{st.get('ok', 0) / n:.0%}" if n else "-"
            ema = f"{st['ema_s']:.1f}" if st.get("ema_s") is not None else "-"
            last = (st.get("last_ok") or "")[:16].replace("T", " ")
            print(f"  {dom:<24} {strat:<18} {st.get('ok', 0):>4} {st.get('fail', 0):>5} "
                  f"{rate:>6} {ema:>7}  {last}")
            shown += 1
    if not shown:
        print("  (статистики ещё нет — накопится по мере фетчей)")
    print("-" * W)


def _ts(v) -> str:
    if not v:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(v)))


def _cookies_cli(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="python -m webengine.fetcher cookies",
                                description="Общий пул кук: посмотреть и почистить.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="что лежит в пуле (без значений)")
    sh = sub.add_parser("show", help="куки домена по одной")
    sh.add_argument("domain")
    sh.add_argument("--reveal", action="store_true",
                    help="показать значения ЦЕЛИКОМ (это доступ к аккаунту — не вставляй "
                         "вывод в переписку и логи)")
    sh.add_argument("--json", action="store_true")
    rm = sub.add_parser("rm", help="удалить домен целиком или отдельные куки")
    rm.add_argument("domain")
    rm.add_argument("--name", action="append", default=[],
                    help="имя куки (можно несколько); без него удаляется весь домен")
    rm.add_argument("--local-storage", action="store_true",
                    help="при выборочном удалении вычистить и localStorage домена")
    pr = sub.add_parser("prune", help="выкинуть протухшие куки")
    pr.add_argument("domain", nargs="?")
    cl = sub.add_parser("clear", help="стереть пул целиком")
    cl.add_argument("--yes", action="store_true", help="подтверждение (без него ничего не делаю)")
    a = p.parse_args(argv)

    if a.cmd == "list":
        rows = cookie_pool.summary()
        if not rows:
            print("пул пуст — залогинься: `webengine farm login <домен>`")
            return 0
        W = 84
        print("-" * W)
        print(f"  {'домен':<28} {'кук':>4} {'протух':>7} {'сессион':>8} {'LS':>4}  обновлён")
        print("-" * W)
        for r in rows:
            print(f"  {r['domain']:<28} {r['cookies']:>4} {r['expired']:>7} "
                  f"{r['session']:>8} {r['local_storage']:>4}  {_ts(r['updated'])}")
        print("-" * W)
        return 0

    if a.cmd == "show":
        rows = cookie_pool.describe(a.domain, reveal=a.reveal)
        if not rows:
            print(f"по домену {a.domain} в пуле пусто")
            return 1
        if a.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0
        if a.reveal:
            print("[!] значения показаны целиком — это доступ к аккаунту", file=sys.stderr)
        W = 96
        print("-" * W)
        print(f"  {'имя':<26} {'значение':<22} {'домен':<20} {'до':<17} флаги")
        print("-" * W)
        for c in rows:
            flags = ",".join(f for f, on in (("secure", c["secure"]), ("httpOnly", c["httpOnly"]),
                                             ("expired", c["expired"]), ("session", c["session"]))
                             if on) or "-"
            print(f"  {str(c['name'])[:26]:<26} {str(c['value'])[:22]:<22} "
                  f"{str(c['domain'] or '-')[:20]:<20} {_ts(c['expiry']):<17} {flags}")
        print("-" * W)
        return 0

    if a.cmd == "rm":
        res = cookie_pool.remove(a.domain, a.name or None, local_storage=a.local_storage)
        print(json.dumps(res, ensure_ascii=False))
        if res.get("not_found"):
            print(f"[note] не нашёл в пуле: {', '.join(res['not_found'])}", file=sys.stderr)
        return 0

    if a.cmd == "prune":
        rep = cookie_pool.prune(a.domain)
        if not rep:
            print("нечего чистить")
            return 0
        for r in rep:
            print(f"{r['domain']}: выкинуто {r['dropped']}, осталось {r['left']}")
        return 0

    if a.cmd == "clear":
        if not a.yes:
            print("это сотрёт ВСЕ логины из пула; повтори с --yes", file=sys.stderr)
            return 2
        print(f"удалено файлов: {cookie_pool.clear_all()}")
        return 0
    return 2


def _print_table(urls, results) -> None:
    # ASCII-only: консоль на Windows бывает cp1251 и давится box-drawing символами.
    W = 92
    print("\n" + "-" * W)
    print(f"  {'домен':<26} {'ступень':<20} {'статус':>6} {'HTML':>10} {'время':>7}  ok")
    print("-" * W)
    for url, r in zip(urls, results):
        dom = domain_of(url) or url[:24]
        status = str(r.status) if r.status is not None else "-"
        size = f"{len(r.html):,}" if r.html else "-"
        t = f"{r.meta.get('elapsed_s', 0):.1f}s"
        ok = "OK" if r.ok else "FAIL"
        print(f"  {dom:<26} {r.strategy:<20} {status:>6} {size:>10} {t:>7}  {ok}")
        if not r.ok and r.error:
            print(f"  {'':<26} -> {r.error[:60]}")
    print("-" * W)


def _write_html(urls, results, out: str) -> None:
    """Сохранить HTML результатов. 1 URL -> в файл `out`; несколько -> в папку `out`
    (по файлу на домен). Пути печатаем в stderr — stdout остаётся под таблицу."""
    ok = [(u, r) for u, r in zip(urls, results) if r.html]
    if not ok:
        return
    if len(ok) == 1 and not out.endswith(("/", "\\")):
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(ok[0][1].html, encoding="utf-8")
        print(f"HTML -> {path}", file=sys.stderr)
        return
    d = Path(out)
    d.mkdir(parents=True, exist_ok=True)
    for u, r in ok:
        name = (domain_of(u) or "page").replace(".", "_")
        path = d / f"{name}.html"
        path.write_text(r.html, encoding="utf-8")
        print(f"HTML -> {path}", file=sys.stderr)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001 — не-tty/старый Python: печатаем как есть
        pass
    if argv and argv[0] == "cookies":
        return _cookies_cli(argv[1:])

    p = argparse.ArgumentParser(
        prog="python -m webengine.fetcher",
        description="Фетчер: лестница requests → curl_cffi → ферма, память способа по домену.",
        epilog="управление пулом кук: python -m webengine.fetcher cookies --help",
    )
    p.add_argument("urls", nargs="*", help="URL(ы) для фетча")
    p.add_argument("--login", metavar="DOMAIN", help="войти в аккаунт сайта в окне фермы")
    p.add_argument("--stats", nargs="?", const="", metavar="DOMAIN",
                   help="печать статистики ступеней (по домену или вся) и выход")
    p.add_argument("--strategy", choices=("requests", "curl_cffi", "farm"),
                   help="принудительная ступень (игнор памяти/лестницы)")
    p.add_argument("--flow", help="рецепт из базы источников для фермы (listing/detail)")
    p.add_argument("--wait-css", help="CSS-селектор, которого дождаться (ферма)")
    p.add_argument("--scroll", action="store_true", help="прокрутить страницу (ленивый контент)")
    p.add_argument("--no-pause", action="store_true", help="не звать пользователя на капчу")
    p.add_argument("--no-memory", action="store_true", help="игнорировать память домена")
    p.add_argument("--workers", type=int, default=5, help="параллельных фетчей (по умолчанию 5)")
    p.add_argument("--out", metavar="PATH", help="сохранить HTML: для 1 URL — в файл; "
                   "для нескольких — в папку (по файлу на домен)")
    args = p.parse_args(argv)

    if args.stats is not None:
        _print_stats(args.stats or None)
        return 0

    if args.login:
        res = login(args.login)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok") and res.get("hint"):
            print(f"\n{res['hint']}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    if not args.urls:
        p.error("укажи хотя бы один URL, --login DOMAIN или подкоманду cookies")

    log = RunLog("fetcher")
    opts = FetchOptions(
        wait_css=args.wait_css,
        scroll=args.scroll,
        flow=args.flow,
        captcha_pause=not args.no_pause,
        force_strategy=args.strategy,
        use_memory=not args.no_memory,
        log=log,
    )
    ok_all = False
    try:
        results = fetch_many(args.urls, opts, max_workers=args.workers)
        _print_table(args.urls, results)
        ok_all = all(r.ok for r in results)
        if args.out:
            _write_html(args.urls, results, args.out)
        if any(r.meta.get("farm_down") for r in results):
            print("[!] ферма не поднята — браузерная ступень пропущена. "
                  "Подними: `webengine farm serve`", file=sys.stderr)
    finally:
        log.close(ok=ok_all)

    print(f"\nдебаг-архив: {log.dir}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
