"""Генерация и перегенерация парсеров через Claude Code.

Обобщение прототипа `LLM Claude Code/run_parser_agent.ps1`: на вход домен +
HTML-снимок -> на выход `parsers/<domain>.py` с parse_detail/parse_listing. Claude
пишет файл сам (acceptEdits). Промт-шаблон — parser_task_prompt.txt (UTF-8);
вызываем claude через короткий ASCII-бутстрап, чтобы кодировка консоли не побила
русский текст (наследие PowerShell 5.1 / cp1251).

Перегенерация = тот же путь на свежем снимке, но старый парсер сперва бэкапим
(parsers/_backups/<domain>.<ts>.py), не затирая молча.

Реального claude в self-тестах не зовём: build_invocation() собирает команду/промт
(их можно проверить), а generate(..., dry_run=True) ничего не запускает.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import registry

_PKG_DIR = Path(__file__).resolve().parent
_PROMPT_TEMPLATE = _PKG_DIR / "parser_task_prompt.txt"

DEFAULT_MODEL = "claude-sonnet-5"
DEFAULT_EFFORT = "medium"


def _parsers_dir() -> Path:
    """Пишем парсеры в ПОЛЬЗОВАТЕЛЬСКУЮ папку, а не в каталог пакета: при установке через
    pip тот может быть read-only и затирается обновлением (см. fetcher/paths.py)."""
    from ..fetcher.paths import parsers_dir
    d = parsers_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _genwork_dir() -> Path:
    from ..fetcher.paths import home
    return home() / "_genwork"

# Бутстрап (ASCII): Claude сам прочитает UTF-8 промт своим Read-инструментом.
_BOOTSTRAP = (
    "Read the file task_prompt.txt (UTF-8) in the current directory and fully "
    "complete the task described in it. Work until the parser is written and verified."
)


@dataclass
class GenSpec:
    """Что и как генерируем."""
    domain: str
    html_path: Path
    workdir: Path
    module_name: str
    out_path: Path
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    cmd: list[str] = field(default_factory=list)


def _read_template(domain: str, module_name: str) -> str:
    tpl = _PROMPT_TEMPLATE.read_text(encoding="utf-8")
    return tpl.replace("{DOMAIN}", domain).replace("{MODULE}", module_name)


def build_invocation(
    domain: str,
    html_path: str | Path,
    *,
    workdir: str | Path | None = None,
    model: str = DEFAULT_MODEL,
    effort: str = DEFAULT_EFFORT,
) -> GenSpec:
    """Подготовить рабочую папку (snapshot.html + task_prompt.txt) и команду claude.
    Ничего не запускает — удобно для проверки/тестов."""
    domain = domain.lower()
    module_name = registry.domain_to_module(domain)
    html_path = Path(html_path)

    work = Path(workdir) if workdir else (_genwork_dir() / module_name)
    work.mkdir(parents=True, exist_ok=True)

    # материализуем вход агента
    (work / "snapshot.html").write_text(
        html_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8"
    )
    (work / "task_prompt.txt").write_text(
        _read_template(domain, module_name), encoding="utf-8"
    )

    cmd = [
        "claude", "-p", _BOOTSTRAP,
        "--model", model,
        "--effort", effort,
        "--permission-mode", "acceptEdits",
        "--allowedTools", "Write", "Edit", "Read",
        "Bash(python:*)", "Bash(py:*)", "Bash(pip:*)",
        "--add-dir", str(work),
    ]
    return GenSpec(
        domain=domain, html_path=html_path, workdir=work,
        module_name=module_name, out_path=_parsers_dir() / f"{module_name}.py",
        model=model, effort=effort, cmd=cmd,
    )


def backup_existing(module_name: str, log=None) -> Path | None:
    """Сохранить копию существующего парсера перед перезаписью."""
    src = _parsers_dir() / f"{module_name}.py"
    if not src.exists():
        return None
    backup_dir = _parsers_dir() / "_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = backup_dir / f"{module_name}.{ts}.py"
    shutil.copy2(src, dst)
    if log is not None:
        log.event("parser_backup", module=module_name, backup=str(dst))
    return dst


def generate(
    domain: str,
    html_path: str | Path,
    *,
    model: str = DEFAULT_MODEL,
    effort: str = DEFAULT_EFFORT,
    workdir: str | Path | None = None,
    regenerate: bool = False,
    dry_run: bool = False,
    timeout: int = 1800,
    log=None,
) -> GenSpec:
    """Сгенерировать (или перегенерировать) парсер домена.

    dry_run=True — только собрать команду/рабочую папку, claude не звать.
    regenerate=True — забэкапить существующий парсер перед запуском.
    Реальный запуск пишет parsers/<module>.py (Claude, acceptEdits)."""
    spec = build_invocation(domain, html_path, workdir=workdir, model=model, effort=effort)
    kind = "regenerate" if regenerate else "generate"

    if log is not None:
        log.event(f"{kind}_start", domain=domain, module=spec.module_name,
                  model=model, effort=effort, workdir=str(spec.workdir),
                  html=str(spec.html_path), dry_run=dry_run)

    if regenerate:
        backup_existing(spec.module_name, log=log)

    if dry_run:
        if log is not None:
            log.event(f"{kind}_skip", reason="dry_run", cmd=" ".join(spec.cmd))
        return spec

    try:
        proc = subprocess.run(
            spec.cmd, cwd=str(spec.workdir), timeout=timeout,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        ok = proc.returncode == 0 and spec.out_path.exists()
        if log is not None:
            log.event(f"{kind}_done", domain=domain, module=spec.module_name,
                      returncode=proc.returncode, wrote=spec.out_path.exists(),
                      out=str(spec.out_path))
            if proc.stdout:
                log.artifact(f"{spec.module_name}.claude.stdout.txt", proc.stdout)
            if proc.stderr:
                log.artifact(f"{spec.module_name}.claude.stderr.txt", proc.stderr)
        # сбросить кеш реестра — новый парсер должен подхватиться
        registry._registry(refresh=True)
        if not ok:
            raise RuntimeError(
                f"генерация парсера для {domain} не дала {spec.out_path.name} "
                f"(returncode={proc.returncode})"
            )
    except FileNotFoundError as e:
        if log is not None:
            log.event(f"{kind}_error", domain=domain, error=f"claude не найден: {e}")
        raise RuntimeError(
            "claude CLI не найден в PATH — генерация парсера невозможна"
        ) from e

    return spec


__all__ = [
    "GenSpec", "build_invocation", "backup_existing", "generate",
    "DEFAULT_MODEL", "DEFAULT_EFFORT",
]


def main(argv=None) -> int:
    """CLI: делегировать написание парсера ОТДЕЛЬНОМУ агенту (Claude Code, по умолч. sonnet).

      python -m webengine.parser_factory.generator <domain> <snapshot.html>
      python -m webengine.parser_factory.generator dns-shop.ru page.html --regenerate
      python -m webengine.parser_factory.generator <domain> page.html --dry-run   # только показать план

    Это «отдельный агент» из скилла make-parser. Альтернатива — пусть парсер напишет
    ТОТ Claude Code, что уже работает (см. скилл make-parser, способ A).
    """
    import argparse
    import sys

    p = argparse.ArgumentParser(prog="python -m webengine.parser_factory.generator",
                                description="Сгенерировать парсер домена отдельным агентом.")
    p.add_argument("domain")
    p.add_argument("html", help="HTML-снимок (карточка или выдача)")
    p.add_argument("--model", default=DEFAULT_MODEL, help=f"модель (по умолч. {DEFAULT_MODEL})")
    p.add_argument("--effort", default=DEFAULT_EFFORT)
    p.add_argument("--regenerate", action="store_true", help="забэкапить старый парсер и переписать")
    p.add_argument("--dry-run", action="store_true", help="не звать агента — показать команду/папку")
    args = p.parse_args(argv)

    from ..common import RunLog
    log = RunLog("generator")
    try:
        spec = generate(args.domain, args.html, model=args.model, effort=args.effort,
                        regenerate=args.regenerate, dry_run=args.dry_run, log=log)
    finally:
        log.close(ok=True)
    print(("[dry-run] " if args.dry_run else "") + f"парсер: {spec.out_path}")
    if args.dry_run:
        print("команда:", " ".join(spec.cmd))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
