"""Память способа по домену.

Для каждого домена помним, какая стратегия сработала последней (requests / curl_cffi /
selenium / undetected / undetected_adblock), чтобы в следующий раз НАЧАТЬ С НЕЁ, а не
перебирать лестницу с самого лёгкого. Если способ перестал работать — core деградирует
к более тяжёлому и обновляет память (record).

Хранилище — простой JSON-файл. Путь: env WEBENGINE_FETCHER_MEMORY, по умолчанию
<корень репо>/fetcher_memory.json. Потокобезопасно (пул гонит несколько фетчей сразу).
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

# Домен, который НЕ отдал контент даже после всей лестницы (включая undetected), считаем
# «глухим» на это время — следующие фетчи пропускаем сразу, не гоняя лестницу и не тратя
# judge-вызовы валидатора. Любой успех снимает метку. 6 часов по умолчанию.
BLOCK_COOLDOWN_SEC = 6 * 3600

# Сглаживание времени стратегии (EMA): свежие замеры весят 30% — тренд виден, шум не рулит.
EMA_ALPHA = 0.3


def domain_of(url: str) -> str:
    """Хост из URL без www. (пустая строка, если не распарсился)."""
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def memory_path() -> Path:
    """Путь к JSON-файлу памяти. Кит ставится через pip, поэтому файл живёт в
    пользовательской папке данных, а не рядом с кодом — см. `paths.py`."""
    from .paths import memory_path as _p   # noqa: PLC0415 — без цикла на импорте
    return _p()


class DomainMemory:
    """Потокобезопасная память «домен → рабочая стратегия» + СТАТИСТИКА стратегий, на JSON.

    Структура файла: {"<domain>": {
        "strategy": str, "updated": iso, "ok": int, "fail": int,
        "stats": {"<strategy>": {"ok": int, "fail": int, "ema_s": float, "last_ok": iso}},
    }}.
    stats копится на КАЖДУЮ попытку каждой стратегии (пишут лестница, ферма «farm»,
    WB-API «wb_api») — по ней core строит порядок лестницы (см. core.ladder_for) и
    сравниваются движки (nodriver vs uc и т.д.).
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else memory_path()
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            self._data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self._data, dict):
                self._data = {}
        except (OSError, json.JSONDecodeError):
            self._data = {}

    def _save_locked(self) -> None:
        # Атомарно: пишем во временный и заменяем — не оставить битый файл при гонке.
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"[memory] не смог записать {self.path}: {e}")

    def get(self, domain: str) -> Optional[str]:
        """Запомненная рабочая стратегия для домена (или None)."""
        with self._lock:
            rec = self._data.get(domain)
            return rec.get("strategy") if rec else None

    def record(self, domain: str, strategy: str, *, ok: bool,
               elapsed_s: Optional[float] = None) -> None:
        """Зафиксировать исход попытки. ok=True → запомнить strategy как рабочую; счётчики
        растут. elapsed_s (если дан) сглаживается в ema_s стратегии — по нему и ok-доле
        core сортирует лестницу под домен."""
        if not domain:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            rec = self._data.setdefault(domain, {"ok": 0, "fail": 0})
            if ok:
                rec["strategy"] = strategy
                rec["ok"] = rec.get("ok", 0) + 1
                rec.pop("blocked_until", None)   # успех снимает «глухую» метку
            else:
                rec["fail"] = rec.get("fail", 0) + 1
            st = rec.setdefault("stats", {}).setdefault(strategy, {"ok": 0, "fail": 0})
            st["ok" if ok else "fail"] = st.get("ok" if ok else "fail", 0) + 1
            if elapsed_s is not None:
                prev = st.get("ema_s")
                st["ema_s"] = round(float(elapsed_s) if prev is None
                                    else EMA_ALPHA * float(elapsed_s) + (1 - EMA_ALPHA) * prev, 2)
            if ok:
                st["last_ok"] = now_iso
            rec["updated"] = now_iso
            self._save_locked()

    def stats(self, domain: str) -> dict[str, dict]:
        """Статистика стратегий домена: {strategy: {ok, fail, ema_s, last_ok}} (копия)."""
        with self._lock:
            rec = self._data.get(domain) or {}
            return json.loads(json.dumps(rec.get("stats") or {}))

    def mark_blocked(self, domain: str, *, cooldown_sec: int = BLOCK_COOLDOWN_SEC) -> None:
        """Пометить домен «глухим» (вся лестница не отдала контента) на cooldown."""
        if not domain:
            return
        now = datetime.now(timezone.utc)
        with self._lock:
            rec = self._data.setdefault(domain, {"ok": 0, "fail": 0})
            rec["blocked_until"] = (now + timedelta(seconds=cooldown_sec)).isoformat()
            rec["blocked_at"] = now.isoformat()
            self._save_locked()

    def blocked_remaining(self, domain: str) -> float:
        """Сколько секунд ещё действует «глухая» метка домена (0 — не помечен/истёк)."""
        with self._lock:
            rec = self._data.get(domain)
            bu = rec.get("blocked_until") if rec else None
        if not bu:
            return 0.0
        try:
            left = (datetime.fromisoformat(bu) - datetime.now(timezone.utc)).total_seconds()
        except ValueError:
            return 0.0
        return left if left > 0 else 0.0

    def is_blocked(self, domain: str) -> bool:
        """Домен в активном «глухом» периоде — фетч стоит пропустить."""
        return self.blocked_remaining(domain) > 0

    def snapshot(self) -> dict[str, dict]:
        """Копия всей памяти (для дебага/печати)."""
        with self._lock:
            return json.loads(json.dumps(self._data))


# Общий экземпляр на процесс — пул и core пишут в один файл.
_default: Optional[DomainMemory] = None
_default_lock = threading.Lock()


def default_memory() -> DomainMemory:
    global _default
    with _default_lock:
        if _default is None:
            _default = DomainMemory()
        return _default
