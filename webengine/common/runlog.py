"""RunLog — единый дебаг-архив для всех модулей.

Требование проекта: каждый модуль тестируется в одиночку и оставляет следы, по
которым видно, что он делал. RunLog даёт на каждый прогон папку
`debug/<module>/<run_id>/` со:

  events.jsonl   — поток структурированных событий (по строке-JSON на событие);
  <артефакты>    — произвольные файлы (HTML-снимки, скриншоты, дампы).

Зависимостей нет (стандартная библиотека) — чтобы импортировался в любом модуле.
Параллельная запись событий из нескольких потоков защищена локом (fetcher гонит
несколько драйверов сразу).

Пример:
    log = RunLog("fetcher")
    log.event("fetch_start", url=url, strategy="undetected")
    path = log.artifact("page.html", html, url=url)
    log.event("fetch_done", url=url, status=200, html_ref=str(path))
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path


def debug_root() -> Path:
    """Корень дебаг-архива (env WEBENGINE_DEBUG_DIR). По умолчанию — пользовательская папка
    данных кита, а не каталог пакета: при установке через pip писать туда нельзя."""
    from ..fetcher.paths import debug_root as _p   # noqa: PLC0415 — без цикла на импорте
    return _p()


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_name(name: str) -> str:
    keep = "-_.() "
    return "".join(c if c.isalnum() or c in keep else "_" for c in name).strip() or "x"


class RunLog:
    """Архив одного прогона модуля."""

    def __init__(
        self,
        module: str,
        run_id: str | None = None,
        root: Path | None = None,
        echo: bool = True,
    ):
        self.module = module
        self.run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]
        self.echo = echo  # дублировать события в stdout (удобно при ручном тесте)
        base = (root or debug_root()) / module / self.run_id
        base.mkdir(parents=True, exist_ok=True)
        self.dir = base
        self._events_path = base / "events.jsonl"
        self._lock = threading.Lock()
        self.event("run_start", module=module, run_id=self.run_id)

    # --- события ---
    def event(self, kind: str, **fields) -> None:
        rec = {"ts": _ts(), "kind": kind, **fields}
        line = json.dumps(rec, ensure_ascii=False)
        with self._lock:
            with self._events_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        if self.echo:
            print(f"[{self.module}] {kind}: " +
                  ", ".join(f"{k}={v}" for k, v in fields.items()))

    # --- артефакты ---
    def artifact(self, name: str, data: bytes | str, **event_fields) -> Path:
        """Сохранить файл в папку прогона; залогировать событие 'artifact'."""
        path = self.dir / _safe_name(name)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)
        self.event("artifact", name=path.name, bytes=path.stat().st_size, **event_fields)
        return path

    def child(self, name: str) -> Path:
        """Подпапка прогона (например, под конкретный домен/URL)."""
        p = self.dir / _safe_name(name)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def close(self, **fields) -> None:
        self.event("run_end", **fields)

    # контекст-менеджер: with RunLog("fetcher") as log: ...
    def __enter__(self) -> "RunLog":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(ok=exc is None, error=repr(exc) if exc else None)
