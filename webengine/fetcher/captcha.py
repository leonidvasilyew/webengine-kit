"""Детекция блока/капчи и ПЕРЕДАЧА УПРАВЛЕНИЯ пользователю.

Два разных вопроса, не путать:

* `detect()` — «это блок?». Судит по ЯВНЫМ признакам (HTTP 403/429/503, пустой ответ) и по
  посайтовой сигнатуре из базы источников (`fetch.captcha`). Глобально по тексту НЕ судим:
  обычные страницы тащат слово «captcha» в скриптах. Настоящий арбитр живости страницы —
  парсер (данные есть → страница живая).
* `handoff()` — «позвать человека». Ферма headed, окно уже открыто и уже прошло антибот, так
  что человеку достаточно решить капчу или войти в аккаунт в этом окне. После Enter куки
  уезжают в общий пул (см. cookies.py) и работают у ВСЕХ движков, включая HTTP-ступени.

Пауза глушится `WEBENGINE_FETCHER_NO_PAUSE=1` (CI/автопрогоны) — тогда режим капчи = skip.
Приглашения сериализованы локом: при параллельном фетче Enter спрашивают по одному.
"""

from __future__ import annotations

import os
import sys
import threading
from typing import Optional

# Приглашения input() — по одному за раз (параллельный фетч не должен спрашивать хором).
PAUSE_LOCK = threading.Lock()
_DEBUG_PAUSE_LOCK = PAUSE_LOCK          # историческое имя


def detect(html: Optional[str], status: Optional[int] = None,
           extra_patterns: Optional[list] = None) -> tuple[bool, list[str]]:
    """(заблокировано?, сигналы). По УМОЛЧАНИЮ — только ЯВНЫЕ блокировки:
    HTTP 403/429/503 и пустой/крошечный ответ. По СОДЕРЖИМОМУ судим ТОЛЬКО если передана
    сигнатура капчи домена (`extra_patterns` — из базы источников, fetch.captcha)."""
    signals: list[str] = []
    if status in (403, 429, 503):
        signals.append(f"HTTP {status}")
    if not html or len(html) < 500:
        signals.append("Пустой/крошечный ответ (<500 символов)")
        return True, signals
    if extra_patterns:
        low = html.lower()
        for p in extra_patterns:
            if p and str(p).lower() in low:
                signals.append(f"капча-сигнатура «{str(p)[:40]}»")
                break
    return bool(signals), signals


def _beep() -> None:
    try:
        import winsound  # noqa: PLC0415 — только Windows
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:  # noqa: BLE001
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass


def pause_enabled(opt_pause: bool) -> bool:
    """Пауза разрешена опцией И не задавлена env WEBENGINE_FETCHER_NO_PAUSE."""
    if os.environ.get("WEBENGINE_FETCHER_NO_PAUSE") == "1":
        return False
    return opt_pause


CAPTCHA_MODES = ("wait", "skip", "service")


def resolve_mode(captcha_pause: bool, captcha_mode: Optional[str]) -> str:
    """Режим обработки капчи: 'wait' (позвать человека в окно фермы), 'skip' (не ждать —
    источник отваливается), 'service' (отдать внешнему решателю; без решателя → skip).

    Приоритет: env WEBENGINE_FETCHER_NO_PAUSE=1 (CI) → skip; явный captcha_mode; env
    WEBENGINE_CAPTCHA_MODE; captcha_pause=False → skip; иначе wait."""
    if os.environ.get("WEBENGINE_FETCHER_NO_PAUSE") == "1":
        return "skip"
    m = (captcha_mode or os.environ.get("WEBENGINE_CAPTCHA_MODE") or "").lower()
    if m in CAPTCHA_MODES:
        return m
    if captcha_pause is False:
        return "skip"
    return "wait"


def interactive_stdin() -> bool:
    """Есть ли кому нажать Enter. Агент запускает команды без TTY — тогда звать некого,
    и правильный ответ пользователю: «сделай `webengine farm unblock <домен>` сам»."""
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except Exception:  # noqa: BLE001
        return False


def handoff(domain: str, *, url: Optional[str] = None, reason: str = "captcha",
            signals: Optional[list] = None, port: Optional[int] = None) -> dict:
    """Передать управление человеку в окне фермы и забрать результат.

    Открывает (или фокусирует) вкладку домена, зовёт звуком и текстом, блокирует на Enter,
    затем снимает куки и localStorage в общий пул. Возвращает отчёт-словарь; `ok=False` с
    полем `hint`, если помочь нельзя (ферма не поднята / headless / некому нажать Enter) —
    вызывающий должен показать `hint` пользователю, а не молча падать.
    """
    from ..farm import DEFAULT_PORT, send  # ленивый импорт: fetcher не тянет ферму на старте

    port = port or DEFAULT_PORT
    what = "ЛОГИН" if reason == "login" else "КАПЧА / БЛОК"
    target = url or f"https://{domain}/"

    opened = send({"op": "login", "domain": domain, "url": url}, port=port, timeout=180.0)
    if not opened.get("ok"):
        err = opened.get("error") or "ферма недоступна"
        return {"ok": False, "domain": domain, "reason": reason, "error": err,
                "hint": f"подними ферму headed (`webengine farm serve`) и повтори; {err}"}
    if not interactive_stdin():
        return {"ok": False, "domain": domain, "reason": reason, "tab_open": True,
                "error": "нет интерактивного stdin",
                "hint": f"вкладка {target} открыта в окне фермы — попроси пользователя "
                        f"решить это в окне и выполнить `webengine farm login {domain}`"}

    with PAUSE_LOCK:
        _beep()
        print("\n" + "=" * 70)
        print(f"[webengine] {what}: {target}")
        if signals:
            print(f"  сигналы: {', '.join(str(s) for s in signals)}")
        print("  Вкладка открыта в окне фермы — сделай это руками "
              f"({'войди в аккаунт' if reason == 'login' else 'реши капчу'}).")
        try:
            input("  Enter, когда готово — сниму куки в общий пул... ")
        except EOFError:
            return {"ok": False, "domain": domain, "reason": reason, "tab_open": True,
                    "error": "stdin закрыт", "hint": f"`webengine farm login {domain}`"}

    saved = send({"op": "login_save", "domain": domain}, port=port, timeout=60.0)
    return {"ok": bool(saved.get("ok")), "domain": domain, "reason": reason,
            "cookies_saved": saved.get("cookies_saved"),
            "local_storage_saved": saved.get("local_storage_saved"),
            "url": target}


__all__ = ["detect", "pause_enabled", "resolve_mode", "handoff", "interactive_stdin",
           "CAPTCHA_MODES", "PAUSE_LOCK"]
