"""ОБЩИЙ ПУЛ КУК: один логин работает во всех ступенях лестницы.

Устройство простое и человекочитаемое — один JSON на домен:

    <profiles>/_cookies/<домен>.json      куки
    <profiles>/_cookies/<домен>.ls.json   localStorage (у части сайтов сессия живёт там)

Кто пишет: ферма — после успешного визита и после `login_save` (человек вошёл руками).
Кто читает: ферма сеет пул во вкладку ДО первого запроса на домен; HTTP-ступени
(requests/curl_cffi) шлют куки прямо в запросе. Поэтому «войти» достаточно ОДИН раз и
в одном месте.

Канонический формат куки — selenium-стиль:
  {name, value, domain, path, secure, httpOnly, expiry(int, опц.), sameSite(опц.)}
`save_list` нормализует и CDP-стиль nodriver (http_only/expires) к этому виду.

УПРАВЛЕНИЕ (см. `python -m webengine.fetcher cookies …`): посмотреть, что лежит, удалить
выборочно одну куку или весь домен, выкинуть протухшие. Значения по умолчанию МАСКИРУЮТСЯ:
кука сессии — это доступ к аккаунту, ей не место в логах и переписке.

Ограничение: обычные сессионные куки переносимы между движками, а антибот-куки, привязанные
к JS/TLS-фингерпринту, к голому HTTP могут не подойти — тогда лестница эскалирует к ферме.
Зависимостей нет (stdlib) — модуль грузится где угодно.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Iterable, Optional

from .paths import cookies_root, safe as _safe


def _jar_path(domain: str | None) -> Path:
    return cookies_root() / f"{_safe(domain or 'x')}.json"


def _ls_path(domain: str | None) -> Path:
    return cookies_root() / f"{_safe(domain or 'x')}.ls.json"


def _norm_cookie(c: dict) -> dict | None:
    """Нормализовать куку к каноническому (selenium-стилю) виду. None — если мусор.
    Принимает и CDP-стиль nodriver: http_only → httpOnly, expires(float, -1=сессионная) →
    expiry(int)."""
    if not isinstance(c, dict):
        return None
    name, value = c.get("name"), c.get("value")
    if name is None or value is None:
        return None
    out: dict = {"name": name, "value": value}
    for k in ("domain", "path", "sameSite"):
        if c.get(k):
            out[k] = c[k]
    for k in ("secure",):
        if c.get(k) is not None:
            out[k] = bool(c[k])
    ho = c.get("httpOnly", c.get("http_only"))
    if ho is not None:
        out["httpOnly"] = bool(ho)
    exp = c.get("expiry", c.get("expires"))
    try:
        if exp is not None and float(exp) > 0:
            out["expiry"] = int(float(exp))
    except (TypeError, ValueError):
        pass
    return out


def _write(domain: str | None, cks: list) -> int | None:
    p = _jar_path(domain)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cks, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return None
    return len(cks)


# ─────────────────────────────── запись / чтение ───────────────────────────────

def save_list(domain: str | None, cks: list) -> int | None:
    """Сохранить список кук (selenium- или CDP-словари) в пул домена.
    Возвращает число сохранённых или None при сбое записи."""
    norm = [n for n in (_norm_cookie(c) for c in (cks or [])) if n]
    if not norm:
        return 0
    return _write(domain, norm)


def load_full(domain: str | None) -> list[dict]:
    """Полные словари кук (для сидинга браузера: домен/путь/expiry сохранены)."""
    p = _jar_path(domain)
    if not p.exists():
        return []
    try:
        cks = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [n for n in (_norm_cookie(c) for c in cks) if n] if isinstance(cks, list) else []


def load_jar(domain: str | None) -> dict:
    """{name: value} для requests/curl_cffi (простая форма; домен/путь опускаем)."""
    return {c["name"]: c["value"] for c in load_full(domain)}


def has_jar(domain: str | None) -> bool:
    return _jar_path(domain).exists()


def save_local_storage(domain: str | None, items: dict) -> int | None:
    """Сохранить localStorage домена (у части сайтов сессия частично живёт там)."""
    if not isinstance(items, dict) or not items:
        return 0
    p = _ls_path(domain)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return None
    return len(items)


def load_local_storage(domain: str | None) -> dict:
    p = _ls_path(domain)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


# ─────────────────────────────── управление пулом ───────────────────────────────

def mask(value: str, *, keep: int = 3) -> str:
    """Кука в отчёте показывается замаскированной: видно, что она есть и не пустая, но само
    значение (= доступ к аккаунту) не утекает в лог, вывод команды и переписку."""
    v = str(value or "")
    if len(v) <= keep:
        return "…" * bool(v)
    return f"{v[:keep]}…({len(v)} симв.)"


def is_expired(cookie: dict, *, now: Optional[float] = None) -> bool:
    """Протухла ли кука. Сессионная (без expiry) — не протухшая: она живёт до закрытия
    браузера, а у нас браузер постоянный."""
    exp = cookie.get("expiry")
    if not exp:
        return False
    return float(exp) < (now if now is not None else time.time())


def domains() -> list[str]:
    """Домены, для которых в пуле что-то лежит (по именам файлов)."""
    root = cookies_root()
    if not root.exists():
        return []
    return sorted({p.name[:-len(".ls.json")] if p.name.endswith(".ls.json") else p.stem
                   for p in root.glob("*.json")})


def summary(domain: Optional[str] = None) -> list[dict]:
    """Сводка по пулу: сколько кук, сколько протухших, есть ли localStorage, когда обновляли.
    Без значений — сводку безопасно печатать куда угодно."""
    now = time.time()
    out = []
    for d in ([domain] if domain else domains()):
        cks = load_full(d)
        jar = _jar_path(d)
        expired = [c for c in cks if is_expired(c, now=now)]
        session = [c for c in cks if not c.get("expiry")]
        upcoming = [int(c["expiry"]) for c in cks
                    if c.get("expiry") and not is_expired(c, now=now)]
        out.append({
            "domain": d,
            "cookies": len(cks),
            "expired": len(expired),
            "session": len(session),
            "next_expiry": min(upcoming) if upcoming else None,
            "local_storage": len(load_local_storage(d)),
            "updated": int(jar.stat().st_mtime) if jar.exists() else None,
        })
    return out


def describe(domain: str, *, reveal: bool = False) -> list[dict]:
    """Куки домена по одной: имя, откуда, срок, флаги. Значение замаскировано, если явно не
    попросили `reveal` (см. mask())."""
    now = time.time()
    out = []
    for c in load_full(domain):
        out.append({
            "name": c.get("name"),
            "value": c.get("value") if reveal else mask(c.get("value", "")),
            "domain": c.get("domain"),
            "path": c.get("path"),
            "secure": c.get("secure"),
            "httpOnly": c.get("httpOnly"),
            "expiry": c.get("expiry"),
            "expired": is_expired(c, now=now),
            "session": not c.get("expiry"),
        })
    return out


def remove(domain: str, names: Optional[Iterable[str]] = None,
           *, local_storage: bool = False) -> dict:
    """Удалить из пула. `names` — выборочно по именам кук; без него — ВЕСЬ домен (файл
    целиком, вместе с localStorage). `local_storage=True` при выборочном удалении дополнительно
    чистит localStorage домена.

    Выборочность нужна чаще, чем кажется: сайт может отдать битую/просроченную куку согласия
    или A/B-флаг, из-за которого страница начинает отдаваться иначе, — убираем ОДНУ куку, а
    не весь логин."""
    removed: list[str] = []
    if names is None:
        n = len(load_full(domain))
        for p in (_jar_path(domain), _ls_path(domain)):
            try:
                p.unlink()
            except OSError:
                pass
        return {"domain": domain, "removed": n, "dropped_jar": True}
    wanted = {str(x) for x in names}
    keep = []
    for c in load_full(domain):
        if c.get("name") in wanted:
            removed.append(c["name"])
        else:
            keep.append(c)
    if removed:
        _write(domain, keep)
    if local_storage:
        try:
            _ls_path(domain).unlink()
        except OSError:
            pass
    missing = sorted(wanted - set(removed))
    return {"domain": domain, "removed": len(removed), "names": removed,
            "not_found": missing, "left": len(keep)}


def prune(domain: Optional[str] = None) -> list[dict]:
    """Выкинуть протухшие куки (по одному домену или по всему пулу). Сессионные не трогаем."""
    now = time.time()
    report = []
    for d in ([domain] if domain else domains()):
        cks = load_full(d)
        if not cks:
            continue
        keep = [c for c in cks if not is_expired(c, now=now)]
        dropped = len(cks) - len(keep)
        if dropped:
            _write(d, keep)
        report.append({"domain": d, "dropped": dropped, "left": len(keep)})
    return report


def clear_all() -> int:
    """Стереть пул целиком (все домены). Возвращает число удалённых файлов."""
    root = cookies_root()
    if not root.exists():
        return 0
    n = 0
    for p in root.glob("*.json"):
        try:
            p.unlink()
            n += 1
        except OSError:
            pass
    return n


__all__ = ["save_list", "load_jar", "load_full", "has_jar",
           "save_local_storage", "load_local_storage",
           "domains", "summary", "describe", "remove", "prune", "clear_all",
           "mask", "is_expired"]
