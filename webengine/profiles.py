"""Управление Chrome-профилями фетчера — способы НА ВЫБОР (без единственно-верного).

Профиль на домен живёт в `.fetcher_profiles/<domain>` (его греет пул и login()). Эталоны —
в `.fetcher_profiles/_masters/<domain>`. Команды дают выбрать стратегию хранения логинов:

  python -m webengine.profiles list                       что есть (рабочие + эталоны), размеры
  python -m webengine.profiles where <domain>             пути рабочего профиля и эталона
  python -m webengine.profiles seed <domain> --from PATH  завести профиль из готовой папки Chrome
  python -m webengine.profiles master <domain>            снять эталон с рабочего профиля (snapshot)
  python -m webengine.profiles restore <domain>           откатить рабочий профиль из эталона
  python -m webengine.profiles wipe <domain> [--master]   удалить рабочий (и/или эталон)

Логиниться удобнее интерактивно: `python -m webengine.fetcher --login <domain>` или
`python -m webengine.scrape <url> --login` (прерывает автофетч, окно для входа).
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from .fetcher.paths import _safe, profile_path_for, profiles_root
from .fetcher import profile_maint
from .sources import _norm_domain


def masters_root() -> Path:
    return profiles_root() / "_masters"


def master_path_for(domain: str) -> Path:
    return masters_root() / _safe(_norm_domain(domain) or domain)


def _work_path(domain: str) -> Path:
    return profile_path_for(_norm_domain(domain) or domain)


def cmd_list() -> int:
    root = profiles_root()
    print(f"корень профилей: {root}")
    if not root.exists():
        print("  (пусто)")
        return 0
    print(f"\n{'домен':<24} {'рабочий, МБ':>12} {'эталон, МБ':>12}")
    print("-" * 52)
    work = sorted(p for p in root.iterdir() if p.is_dir() and p.name not in ("_drivers", "_masters"))
    mroot = masters_root()
    for p in work:
        m = mroot / p.name
        msz = f"{profile_maint.dir_size_mb(m):.0f}" if m.exists() else "—"
        print(f"{p.name:<24} {profile_maint.dir_size_mb(p):>12.0f} {msz:>12}")
    # эталоны без рабочего
    if mroot.exists():
        for m in sorted(mroot.iterdir()):
            if m.is_dir() and not (root / m.name).exists():
                print(f"{m.name:<24} {'—':>12} {profile_maint.dir_size_mb(m):>12.0f}")
    return 0


def cmd_where(domain: str) -> int:
    w, m = _work_path(domain), master_path_for(domain)
    print(f"рабочий: {w}  ({'есть' if w.exists() else 'нет'})")
    print(f"эталон:  {m}  ({'есть' if m.exists() else 'нет'})")
    return 0


def cmd_seed(domain: str, src: str, *, force: bool) -> int:
    source = Path(src)
    if not source.is_dir():
        print(f"нет папки-источника: {source}", file=sys.stderr)
        return 1
    dst = _work_path(domain)
    if dst.exists():
        if not force:
            print(f"профиль уже есть: {dst}\nдобавь --force, чтобы перезаписать", file=sys.stderr)
            return 1
        shutil.rmtree(dst, ignore_errors=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, dst)
    print(f"профиль {domain} заведён из {source}\n  -> {dst} ({profile_maint.dir_size_mb(dst):.0f} МБ)")
    return 0


def cmd_master(domain: str, *, force: bool) -> int:
    w, m = _work_path(domain), master_path_for(domain)
    if not w.exists():
        print(f"нет рабочего профиля: {w}", file=sys.stderr)
        return 1
    if m.exists():
        if not force:
            print(f"эталон уже есть: {m}\nдобавь --force, чтобы перезаписать", file=sys.stderr)
            return 1
        shutil.rmtree(m, ignore_errors=True)
    m.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(w, m)
    print(f"эталон снят: {m} ({profile_maint.dir_size_mb(m):.0f} МБ)")
    return 0


def cmd_restore(domain: str) -> int:
    w, m = _work_path(domain), master_path_for(domain)
    if not m.exists():
        print(f"нет эталона: {m} (сначала `master {domain}`)", file=sys.stderr)
        return 1
    profile_maint.restore_from_master(w, m)
    print(f"рабочий профиль {domain} восстановлен из эталона ({profile_maint.dir_size_mb(w):.0f} МБ)")
    return 0


def cmd_wipe(domain: str, *, also_master: bool) -> int:
    w, m = _work_path(domain), master_path_for(domain)
    profile_maint.wipe(w)
    print(f"рабочий профиль удалён: {w}")
    if also_master:
        profile_maint.wipe(m)
        print(f"эталон удалён: {m}")
    return 0


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    p = argparse.ArgumentParser(prog="python -m webengine.profiles",
                                description="Профили фетчера: seed / master / restore / wipe.")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("list")
    s_where = sub.add_parser("where"); s_where.add_argument("domain")
    s_seed = sub.add_parser("seed"); s_seed.add_argument("domain")
    s_seed.add_argument("--from", dest="src", required=True); s_seed.add_argument("--force", action="store_true")
    s_master = sub.add_parser("master"); s_master.add_argument("domain"); s_master.add_argument("--force", action="store_true")
    s_restore = sub.add_parser("restore"); s_restore.add_argument("domain")
    s_wipe = sub.add_parser("wipe"); s_wipe.add_argument("domain"); s_wipe.add_argument("--master", action="store_true")
    args = p.parse_args(argv)

    cmd = args.cmd or "list"
    if cmd == "list":
        return cmd_list()
    if cmd == "where":
        return cmd_where(args.domain)
    if cmd == "seed":
        return cmd_seed(args.domain, args.src, force=args.force)
    if cmd == "master":
        return cmd_master(args.domain, force=args.force)
    if cmd == "restore":
        return cmd_restore(args.domain)
    if cmd == "wipe":
        return cmd_wipe(args.domain, also_master=args.master)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
