"""Браузер-ферма: ОДИН always-on nodriver-браузер, ПУЛ вкладок на домен, общий профиль.

Зачем именно так (замер 2026-07-03): nodriver проходит Qrator (в отличие от patchright) и
умеет нативный мультитаб в одном процессе; куки доменные → общий профиль держит логины
разных сайтов без смешения. Ферма держит браузер тёплым весь прогон, ходит по сайтам во
ВКЛАДКАХ (не плодя процессы-браузеры) и авто-проводит сквозь антибот-заставку (Qrator/
ServicePipe) — «зашли раз, дальше готово».

ПАРАЛЛЕЛЬНОСТЬ: разные домены — конкурентно всегда; ВНУТРИ домена визиты идут в пуле
вкладок (лимит: sources fetch.tabs → env WEBENGINE_FARM_TABS → 3; у капчеватых, как
aliexpress, в базе меньше). Интерактив (observe/act/do/login) всегда живёт на ОСНОВНОЙ
вкладке [0] — ref-номера и «текущая страница» детерминированы при параллельных визитах.

АРХИТЕКТУРА — ОДНОПОТОЧНЫЙ asyncio-ДЕМОН (не поточный мост!). nodriver держит собственный
websocket-листенер на event-loop; если гонять его команды из ДРУГОГО потока через
run_coroutine_threadsafe — листенер и команды рвут вебсокет («cannot call get() concurrently»).
Поэтому ВСЁ (браузер + командный сервер) живёт на ОДНОМ loop главного потока:
  serve()  — поднять браузер + слушать локальный TCP; каждая команда (JSON-строка) awaits
             nodriver-корутину и отвечает JSON-строкой. Команды сериализованы локом (безопасно;
             мультитаб-параллелизм добавим позже).
  send()   — синхронный клиент (сокет): и конвейр-python, и CLI-агент шлют команды без async.

CLI:  python -m webengine.farm serve [--headless] [--prewarm example.com,ru.wikipedia.org] [--port N]
      python -m webengine.farm visit <domain> <url> [--quick] [--no-observe] [--port N]
      python -m webengine.farm net <domain> [--filter graphql] [--save-dir D]  # JSON-ответы API SPA
      python -m webengine.farm observe <domain> [--filter s] [--limit N]   # текстовая карта
      python -m webengine.farm act <domain> <action> [--ref N | --css ..] [--shot]
      python -m webengine.farm do <domain> --steps '[{...},{...}]'         # пачка шагов
      python -m webengine.farm login <domain> [--url U]     # ручной вход → куки в общий пул
      python -m webengine.farm unblock <domain> [--url U]   # капча/блок: позвать человека
      python -m webengine.farm close <домен> [--full]  # схлопнуть до 1 вкладки на главной
                                                        # (--full — закрыть совсем)
      python -m webengine.farm record-filter <домен> --category C --group G --value V [--base URL]
      python -m webengine.farm apply-filter <домен> --category C --filters '{"group":"value"}'
      python -m webengine.farm domains|ping|stop [--port N]

ГОЛОВА vs РУКИ: ферма — демон, поднимается ОДИН раз (`serve`) и живёт весь сеанс; агент и
скрипты общаются с ней короткими командами по локальному сокету. Поднимать демон изнутри
агентского вызова НЕ надо: это отдельная кнопка пользователя.

НАВИГАЦИЯ АГЕНТА — через observe/ref, НЕ через скриншоты: observe отдаёт нумерованный
текстовый дайджест интерактивных элементов (и вешает data-tmref), act/do бьют по --ref.
PNG (snapshot / --shot) — только для ВИЗУАЛЬНОЙ сверки. Дешевле (~1k токенов текста против
~2k за PNG + ход на Read) и точнее (ref гарантированно существует — не надо угадывать CSS).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

# ВНИМАНИЕ: тяжёлые импорты (fetcher.core → selenium/uc; sources; pool) — ЛЕНИВЫЕ, внутри
# функций. Клиентский путь CLI (ping/act/observe/do из агента) должен стартовать быстро:
# раньше каждый вызов платил секунды за импорт selenium ради одной константы-сигнатуры.

_MARKERS: Optional[tuple] = None


def _interstitial_markers() -> tuple:
    """Сигнатуры антибот-заставок из боевой лестницы фетчера — лениво (тяжёлый импорт)."""
    global _MARKERS
    if _MARKERS is None:
        from .fetcher.core import _INTERSTITIAL_MARKERS
        _MARKERS = tuple(_INTERSTITIAL_MARKERS)
    return _MARKERS


def _shots_dir() -> Path:
    """Куда ферма кладёт снимки интерактива (агент их Read'ает). Сам путь и его env —
    в fetcher/paths.py: кит ставится через pip, писать рядом с кодом нельзя."""
    from .fetcher.paths import shots_dir
    return shots_dir()


def _ensure_nodriver() -> None:
    """Самолечение упаковки nodriver 0.50.x: часть `cdp/*.py` лежит в latin-1 (± и пр.), а
    Python 3.12+ требует UTF-8 → голый `import nodriver` падает SyntaxError'ом СРАЗУ ПОСЛЕ
    установки. Перекодируем только сломанные файлы (те, что не декодятся utf-8).

    Идемпотентно и обязательно к вызову ДО первого `import nodriver` (сам nodriver здесь не
    импортируется — find_spec лишь локализует пакет). Успешную починку помечаем маркером в
    папке состояния, чтобы каждый запуск CLI не перечитывал полсотни файлов; маркер завязан
    на путь пакета, поэтому переустановка/новый venv лечатся заново."""
    try:
        import importlib.util
        spec = importlib.util.find_spec("nodriver")
        locs = getattr(spec, "submodule_search_locations", None) if spec else None
        if not locs:
            return
        cdp_dir = Path(list(locs)[0]) / "cdp"

        from .fetcher.paths import home
        marker = home() / ".nodriver-utf8"
        stamp = str(cdp_dir)
        try:
            if marker.read_text(encoding="utf-8").strip() == stamp:
                return
        except OSError:
            pass

        for p in cdp_dir.glob("*.py"):
            b = p.read_bytes()
            try:
                b.decode("utf-8")
            except UnicodeDecodeError:
                p.write_text(b.decode("latin-1"), encoding="utf-8")
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(stamp, encoding="utf-8")
        except OSError:
            pass
    except Exception:  # noqa: BLE001 — самолечение не должно ронять старт
        pass


def _kill_stale_profile_chrome(profile: str) -> None:
    """Убить ОСИРОТЕВШИЕ Chrome НАШЕГО профиля ДО старта. Если прошлый экземпляр упал и не
    добил рендереры — профиль залочен, и новый браузер виснет на about:blank. Зовём ТОЛЬКО
    когда живой фермы нет (после ping-гварда). Windows.

    Матчим ПОЛНЫЙ путь профиля, а не подстроку вроде `_farm`: на машине может работать
    другая ферма (свой профиль, свой порт) или просто чужой Chrome с похожим аргументом —
    убивать чужие окна мы не имеем права."""
    if os.name != "nt" or not profile:
        return
    try:
        import subprocess
        needle = str(Path(profile).resolve()).replace("'", "''")
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
              f"Where-Object {{ $_.CommandLine -like \"*user-data-dir=*{needle}*\" }} | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
        # CREATE_NO_WINDOW обязателен: демон живёт без консоли (pythonw), поэтому запуск
        # консольного powershell.exe заставил бы Windows создать НОВОЕ окно — оно мигало бы
        # при каждом старте фермы. Именно эту вспышку видно как «на секунду появилась консоль».
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    except Exception:  # noqa: BLE001
        pass


def _kill_browser_tree(browser) -> None:
    """Добить ДЕРЕВО процессов Chrome (родитель + рендереры). `browser.stop()` их не всегда
    закрывает — зависшие копятся и лочат профиль (`nodriver.start` начинает падать). Берём PID
    из nodriver и taskkill /T /F (Windows) / SIGKILL по группе (POSIX)."""
    pid = getattr(browser, "_process_pid", None) or getattr(
        getattr(browser, "_process", None), "pid", None)
    if not pid:
        return
    try:
        import subprocess
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                           capture_output=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        else:
            os.kill(int(pid), 9)
    except Exception:  # noqa: BLE001
        pass

HOST = "127.0.0.1"
# Порт демона (только localhost — наружу ферма не слушает). Одно значение на машину, чтобы
# и агент, и скрипты находили ОДИН и тот же браузер. Держишь несколько независимых ферм
# (разные профили/аккаунты) — разведи их по WEBENGINE_FARM_PORT.
DEFAULT_PORT = int(os.environ.get("WEBENGINE_FARM_PORT", "8787"))
SETTLE_TIMEOUT = 20.0
# Простаивающие вкладки домена (никто не visit/act'ит) закрываются сами через это время —
# иначе за долгую атендед-сессию (много магазинов, подагенты) вкладки копятся вечно и едят
# память. 0/отриц. — выключить автозакрытие (env WEBENGINE_FARM_IDLE_CLOSE_SEC).
IDLE_CLOSE_SEC = float(os.environ.get("WEBENGINE_FARM_IDLE_CLOSE_SEC", "900"))
IDLE_REAP_INTERVAL = 60.0
SETTLE_POLL = 0.5       # опрос готовности страницы (критерий стабильности тот же — см. _wait_ready)
MIN_READY = 2000        # быстрый путь: столько байт — страница точно уже с контентом
# Нижняя граница «хоть что-то есть» для маленьких, но ЗАКОНЧЕННЫХ страниц (см. _wait_ready).
# Пустой документ свежей вкладки — ~39 байт, поэтому планка заведомо выше него.
MIN_BODY = 300
SCROLL_MAX_STEPS = 30   # поэтапный скролл до стабилизации высоты (ленивая подгрузка товаров)
# Темп скролла (замер 2026-07-18): фиксированная пауза 0.6с/шаг давала 7-10с на длинной выдаче.
# Теперь шаг — короткий тик (ленивой подгрузке хватает, чтобы СТАРТОВАТЬ; доборка идёт
# параллельно следующим шагам), а подолгу ждём только У НИЗА страницы — там решается, придёт
# ли ещё контент (infinite scroll). Окно ожидания у низа ШИРЕ старого (2×1.0с против 2×0.6с).
SCROLL_TICK = 0.15      # тик между шагами скролла и опросами высоты
SCROLL_GROW_WAIT = 1.0  # у низа: сколько ждать подрастания высоты (на каждое из 2 подтверждений)
IMG_SETTLE_STEPS = 8    # добор src ленивыми картинками ПОСЛЕ скролла (картинки — дольше всего)
IMG_SETTLE_PAUSE = 0.3  # короткие полли; критерий — ДВА стабильных замера подряд (окно то же 0.6с)
QUICK_WAIT_TIMEOUT = 8  # --quick: сколько ждать ключевой селектор вместо полного рецепта
NET_BUF = 300           # перехват сети: сколько последних XHR/Fetch-ответов помнить на вкладку
NET_BODY_MAX = 3_000_000  # кап тела одного JSON-ответа в буфере (крупнее — только мета)

# Именованные клавиши для шага/оп `press` (нажатия и комбо: Enter, ArrowDown, Ctrl+A…).
# (key, code, windows_virtual_key_code) для CDP Input.dispatchKeyEvent.
_KEYS = {
    "enter": ("Enter", "Enter", 13), "return": ("Enter", "Enter", 13),
    "escape": ("Escape", "Escape", 27), "esc": ("Escape", "Escape", 27),
    "tab": ("Tab", "Tab", 9), "space": (" ", "Space", 32),
    "backspace": ("Backspace", "Backspace", 8),
    "delete": ("Delete", "Delete", 46), "del": ("Delete", "Delete", 46),
    "arrowdown": ("ArrowDown", "ArrowDown", 40), "down": ("ArrowDown", "ArrowDown", 40),
    "arrowup": ("ArrowUp", "ArrowUp", 38), "up": ("ArrowUp", "ArrowUp", 38),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37), "left": ("ArrowLeft", "ArrowLeft", 37),
    "arrowright": ("ArrowRight", "ArrowRight", 39), "right": ("ArrowRight", "ArrowRight", 39),
    "home": ("Home", "Home", 36), "end": ("End", "End", 35),
    "pagedown": ("PageDown", "PageDown", 34), "pageup": ("PageUp", "PageUp", 33),
}
_MODS = {"ctrl": 2, "control": 2, "alt": 1, "shift": 8, "meta": 4, "cmd": 4, "win": 4}
# Прокси фермы (env WEBENGINE_FARM_PROXY, напр. "http://127.0.0.1:10808").
# По умолчанию ПУСТО — и это важно: РУ-скрейп должен идти с домашнего IP и НЕ зависеть от
# того, поднят ли v2rayN (см. HANDOFF: «скрейп всегда мимо прокси»). Прокси нужен только
# чтобы ферма могла достучаться до заграничных сайтов.
# Когда прокси задан, РУ-домены всё равно идут НАПРЯМУЮ через bypass-лист: так существующий
# скрейп не ломается, даже если прокси-клиент умрёт, и не зависит от настроек маршрутизации
# в самом v2rayN.
# Режим окна браузера по умолчанию:
#   minimized — свёрнуто в панель задач (ДЕФОЛТ): не мешает, но человек в любой момент может
#               кликнуть иконку Chrome и увидеть, что происходит;
#   hidden    — уведено за край экрана: совсем не отсвечивает, но и развернуть с панели задач
#               нельзя (только `webengine farm window show`);
#   normal    — обычное видимое окно.
# Ни один из режимов НЕ равен headless: страница рендерится полноценно, скриншоты работают,
# антибот видит обычный браузер. При капче/логине ферма показывает окно сама.
WINDOW_MODE = (os.environ.get("WEBENGINE_FARM_WINDOW") or "minimized").strip().lower()


def _parse_size(spec: str, default: tuple) -> tuple:
    try:
        w, _, h = spec.lower().partition("x")
        w, h = int(w), int(h)
        if 800 <= w <= 5000 and 600 <= h <= 4000:
            return w, h
    except (AttributeError, ValueError):
        pass
    return default


# ПОТОЛОК размера окна. Сам размер берём от монитора (на маленьком экране — чуть меньше
# экрана, чтобы окно на нём помещалось), но не больше этого потолка: на сверхшироком мониторе
# окно шириной 3000+ даёт неудобно огромные скриншоты и вёрстку, которой не увидит никто
# другой. FullHD — потолок, дальше расти незачем.
# `WEBENGINE_FARM_VIEWPORT=1600x900` фиксирует размер жёстко, без оглядки на монитор.
WINDOW_MAX = (1920, 1080)
WINDOW_SIZE = _parse_size(os.environ.get("WEBENGINE_FARM_VIEWPORT", ""), (0, 0))


def _window_size_for(screen_w: int, screen_h: int) -> tuple:
    """Рабочий размер окна под конкретный экран: не больше потолка и не больше самого экрана
    (с полями под панель задач и рамки). На FullHD выйдет почти во весь экран, на ноутбуке —
    по его экрану, на 4K/сверхшироком — ровно FullHD."""
    if WINDOW_SIZE != (0, 0):
        return WINDOW_SIZE
    w = min(WINDOW_MAX[0], max(1024, screen_w - 80))
    h = min(WINDOW_MAX[1], max(720, screen_h - 120))
    return w, h

FARM_PROXY = (os.environ.get("WEBENGINE_FARM_PROXY") or "").strip()
PROXY_BYPASS = (os.environ.get("WEBENGINE_FARM_PROXY_BYPASS")
                or "*.ru,*.рф,*.su,<local>,127.0.0.1,localhost").strip()


def _proxy_args() -> list:
    if not FARM_PROXY:
        return ["--no-proxy-server"]
    return [f"--proxy-server={FARM_PROXY}", f"--proxy-bypass-list={PROXY_BYPASS}"]


DEFAULT_ARGS = [
    # Стартовый размер. Точный (по монитору, с потолком в FullHD) выставит set_window сразу
    # после подключения — размер экрана виден только оттуда, из страницы.
    f"--window-size={(WINDOW_SIZE if WINDOW_SIZE != (0, 0) else WINDOW_MAX)[0]},"
    f"{(WINDOW_SIZE if WINDOW_SIZE != (0, 0) else WINDOW_MAX)[1]}",
    # Окно открывается как обычно, на экране: та же позиция, в которую оно потом и
    # развернётся по клику на иконку в панели задач. Сразу после подключения ферма его
    # сворачивает. Да, при запуске окно на секунду видно — это осознанный размен: способы
    # спрятать его раньше (старт за краем экрана и последующая парковка через Win32)
    # работали, но добавляли слой хитростей ради экономии полусекунды один раз за сеанс.
    *(["--window-position=-32000,-32000"] if WINDOW_MODE == "hidden" else ["--window-position=40,40"]),
    *_proxy_args(),
    # Фоновые вкладки/окна Chrome троттлит (таймеры/рендер) — ленивый контент недогружается;
    # для фермы (активна одна вкладка, остальные грузятся в фоне) это критично.
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    # Свёрнутое/перекрытое окно иначе фонится и троттлит рендер (Windows occlusion detection).
    "--disable-features=CalculateNativeWinOcclusion",
]


# ── observe: текстовая карта интерактивных элементов страницы («глаза» без скриншота) ──
# Зачем: разглядывание PNG — медленно и дорого (≈2k токенов картинка + отдельный ход на Read),
# а CSS-селектор по картинке всё равно не виден — агент его УГАДЫВАЛ и промахивался. Дайджест
# отдаёт нумерованный список видимых элементов (ссылки/кнопки/поля/селекты) и вешает на них
# data-tmref → следующий шаг агента детерминирован: `act click --ref N`. PNG остаётся
# фолбэком (--shot / snapshot) для ВИЗУАЛЬНОЙ сверки (фото товара, странная вёрстка).
OBSERVE_LIMIT = 200          # кап собираемых элементов (подсказки-порталы живут в КОНЦЕ DOM —
                             # на Avito при 150 подсказки упирались в кап; показ всё равно режет CLI)
OBSERVE_SHOW = 80            # дефолт показа в CLI (экономия токенов; поднять --limit'ом)
_OBSERVE_AFTER = {"click", "click_text", "type", "press"}   # после этих act — авто-дайджест

_OBSERVE_JS = r"""
(() => {
  try {
    document.querySelectorAll('[data-tmref]').forEach(e => e.removeAttribute('data-tmref'));
    const SEL = 'a[href], button, input, select, textarea, summary, [role="button"],' +
      ' [role="link"], [role="tab"], [role="checkbox"], [role="radio"], [role="combobox"],' +
      ' [role="menuitem"], [role="option"], [role="searchbox"], [onclick]';
    const vis = el => {
      const r = el.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) return false;
      const s = getComputedStyle(el);
      return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
    };
    const txt = el => {
      const tag = el.tagName;
      let t = '';
      if (tag === 'INPUT' || tag === 'TEXTAREA')
        t = el.getAttribute('placeholder') || el.getAttribute('aria-label') ||
            el.getAttribute('name') || '';
      else if (tag === 'SELECT')
        t = el.getAttribute('aria-label') || el.getAttribute('name') || '';
      else
        t = (el.innerText || '').trim() || el.getAttribute('aria-label') ||
            el.getAttribute('title') || '';
      return String(t).replace(/\s+/g, ' ').trim().slice(0, 90);
    };
    const out = []; const seen = new Set(); let n = 0;
    for (const el of document.querySelectorAll(SEL)) {
      if (n >= __LIMIT__) break;
      if (!vis(el)) continue;
      const tag = el.tagName.toLowerCase();
      let href = el.getAttribute('href') || '';
      if (href.startsWith(location.origin)) href = href.slice(location.origin.length);
      if (href.startsWith('javascript:') || href === '#') href = '';
      const t = txt(el);
      if (!t && !href && !['input', 'select', 'textarea'].includes(tag)) continue;
      const key = tag + '|' + t + '|' + href;   // дубли (N одинаковых «В корзину») схлопываем
      if (seen.has(key)) continue;
      seen.add(key);
      n += 1;
      el.setAttribute('data-tmref', String(n));
      const it = { r: n, tag: tag };
      if (t) it.t = t;
      if (href) it.href = href.slice(0, 120);
      const typ = el.getAttribute('type');
      if (tag === 'input' && typ && typ !== 'text') it.typ = typ;
      if (typ === 'checkbox' || typ === 'radio') it.on = !!el.checked;
      if ((tag === 'input' || tag === 'textarea') && el.value)
        it.val = String(el.value).slice(0, 50);
      if (tag === 'select')
        it.opts = Array.from(el.options).slice(0, 8).map(o => (o.text || '').trim().slice(0, 30));
      const rc = el.getBoundingClientRect();
      if (rc.top >= innerHeight || rc.bottom <= 0) it.off = 1;   // вне видимой области
      out.push(it);
    }
    const j = JSON.stringify({ ok: true, url: location.href, title: document.title.slice(0, 120),
                               count: out.length, els: out });
    // Чистый ASCII: не-ASCII → \uXXXX. Иначе multibyte-символ на границе websocket-фрагмента
    // CDP бьётся при декодировании в nodriver (наблюдалось: «Избранное» → «�\udc98збранное»).
    return j.replace(/[\u007f-\uffff]/g,
                     c => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
  } catch (e) { return JSON.stringify({ ok: false, error: String(e).slice(0, 200) }); }
})()
"""

_KIND = {"a": "link", "button": "btn"}


def _ref_css(cmd: dict) -> Optional[str]:
    """CSS шага/действия: явный css, иначе по номеру ref из последнего observe."""
    css = cmd.get("css")
    if css:
        return css
    ref = cmd.get("ref")
    return f'[data-tmref="{int(ref)}"]' if ref is not None else None


def format_digest(res: dict, *, flt: Optional[str] = None, max_els: Optional[int] = None) -> str:
    """Дайджест observe → компактный текст для агента (одна строка на элемент)."""
    els = res.get("els") or []
    if flt:
        f = flt.casefold()
        els = [e for e in els if f in (e.get("t") or "").casefold()
               or f in (e.get("href") or "").casefold()]
    shown = els if max_els is None else els[:max_els]
    lines = [f"= {res.get('url', '')} | {res.get('title', '')} | "
             f"элементов: {res.get('count', len(els))}, показано: {len(shown)}"]
    for e in shown:
        tag = e.get("tag", "?")
        kind = _KIND.get(tag, tag)
        if tag == "input":
            kind = f"input({e['typ']})" if e.get("typ") else "input"
        parts = [f"[{e.get('r')}] {kind}"]
        if e.get("t"):
            parts.append(json.dumps(e["t"], ensure_ascii=False))
        if "on" in e:
            parts.append("[x]" if e["on"] else "[ ]")
        if e.get("val"):
            parts.append("=" + json.dumps(e["val"], ensure_ascii=False))
        if e.get("opts"):
            parts.append("(" + "|".join(e["opts"]) + ")")
        if e.get("href"):
            parts.append("→ " + e["href"])
        lines.append(" ".join(parts))
    return "\n".join(lines)


def is_interstitial(html: Optional[str]) -> bool:
    """Промежуточная антибот-заставка (Qrator/ServicePipe) — переждать до авто-редиректа."""
    if not html:
        return True
    low = html.lower()
    return any(m in low for m in _interstitial_markers())


# ──────────────────────────────────────────────────────────────────────────────
# Ядро фермы (async, живёт на ОДНОМ loop)
# ──────────────────────────────────────────────────────────────────────────────
class _TabPool:
    """Вкладки ОДНОГО домена. [0] — ОСНОВНАЯ: интерактив (observe/act/do/login) живёт на ней,
    чтобы ref-номера и «текущая страница» были детерминированы. Остальные — параллельные
    визиты (mscrape: страницы/сортировки конкурентно). Лимит вкладок держит антикапчу
    (Али и т.п. банят за пачку одновременных заходов)."""

    def __init__(self, limit: int):
        self.limit = max(1, int(limit))
        self.tabs: list = []            # живые вкладки домена; [0] — основная
        self.busy: set = set()          # id() занятых вкладок
        self.opening = 0                # вкладки в процессе создания (резерв под лимит)
        self.cv = asyncio.Condition()
        self.last_used = time.monotonic()   # для авто-закрытия простаивающих вкладок


class Farm:
    def __init__(self, browser, *, headless: bool = False):
        self.browser = browser
        self.headless = headless             # для _revive_browser (перезапуск тем же режимом)
        self.tabs: dict = {}                 # domain -> ОСНОВНАЯ вкладка (интерактив)
        self._pools: dict = {}               # domain -> _TabPool (все вкладки + лимит)
        self._seeded: set = set()            # домены, куда уже подмешан куки-джар (раз на прогон)
        self._seq = 0
        self._shots = _shots_dir()
        self._revive_lock = asyncio.Lock()   # реанимация браузера — строго по одному
        self._revive_gen = 0                 # поколение браузера (кто ждал лок — не повторяет)
        self.window_mode = WINDOW_MODE       # где сейчас окно: спрятано за краем или на экране

    # ── пул вкладок: РАЗНЫЕ домены конкурентны всегда; ВНУТРИ домена — до limit вкладок ──
    def _pool(self, domain: str) -> _TabPool:
        p = self._pools.get(domain)
        if p is None:
            p = _TabPool(self._tab_limit(domain))
            self._pools[domain] = p
        return p

    def _tab_limit(self, domain: str) -> int:
        """Лимит вкладок домена: sources.<домен>.fetch.tabs → env WEBENGINE_FARM_TABS → 3.
        У капчеватых источников (aliexpress) в базе стоит меньший лимит."""
        try:
            from . import sources
            src = sources.get_source(domain)
            v = int((getattr(src, "fetch", None) or {}).get("tabs") or 0) if src else 0
            if v > 0:
                return v
        except Exception:  # noqa: BLE001 — нет базы/домена → общий дефолт
            pass
        try:
            return max(1, int(os.environ.get("WEBENGINE_FARM_TABS", "3")))
        except ValueError:
            return 3

    async def _acquire_visit_tab(self, domain: str, url: str) -> tuple:
        """Занять вкладку под ВИЗИТ: первая свободная (основная в приоритете — тёплая),
        при нехватке — новая до лимита, иначе ждать освобождения. Возвращает (tab, fresh):
        fresh=True — вкладка только что создана и УЖЕ открыта на url."""
        pool = self._pool(domain)
        async with pool.cv:
            while True:
                free = next((t for t in pool.tabs if id(t) not in pool.busy), None)
                if free is not None:
                    pool.busy.add(id(free))
                    return free, False
                if len(pool.tabs) + pool.opening < pool.limit:
                    pool.opening += 1
                    break                    # создадим новую вне лока (медленно)
                await pool.cv.wait()         # все вкладки заняты и лимит выбран
        try:
            tab = await self._open_tab(domain, url)
        except Exception:
            async with pool.cv:
                pool.opening -= 1
                pool.cv.notify_all()
            raise
        async with pool.cv:
            pool.opening -= 1
            pool.tabs.append(tab)
            pool.busy.add(id(tab))
            if self.tabs.get(domain) is None:
                self.tabs[domain] = tab      # первая вкладка домена = основная
            pool.cv.notify_all()
        return tab, True

    async def _acquire_tab(self, domain: str, tab) -> None:
        """Дождаться и занять КОНКРЕТНУЮ вкладку (интерактив — основную self.tabs[domain])."""
        pool = self._pool(domain)
        async with pool.cv:
            while id(tab) in pool.busy:
                await pool.cv.wait()
            pool.busy.add(id(tab))

    async def _release_tab(self, domain: str, tab, *, dead: bool = False) -> None:
        """Вернуть вкладку в пул; dead=True — выкинуть (её убили) и переназначить основную."""
        pool = self._pool(domain)
        async with pool.cv:
            pool.busy.discard(id(tab))
            pool.last_used = time.monotonic()   # для авто-закрытия простаивающих доменов
            if dead:
                try:
                    pool.tabs.remove(tab)
                except ValueError:
                    pass
                if self.tabs.get(domain) is tab:
                    self.tabs.pop(domain, None)
                    if pool.tabs:
                        self.tabs[domain] = pool.tabs[0]
            pool.cv.notify_all()

    # ── закрытие вкладок: по простою СХЛОПЫВАЕМ до одной на главной (не рвём тёплую
    #    сессию/антибот-прохождение — агент/следующий visit подключится к уже открытой
    #    вкладке, дешевле и быстрее нового захода); полностью забыть домен — только
    #    явно (full=True), когда он реально больше не нужен в этом прогоне ──
    async def close_domain(self, domain: str, *, full: bool = False) -> dict:
        """full=False (дефолт) — закрыть ЛИШНИЕ вкладки, а ОСНОВНУЮ не убить, а вернуть
        на главную (освобождает память тяжёлой страницы, куки/тёплая сессия/пройденный
        антибот остаются как есть). full=True — закрыть вообще всё и забыть домен (куки-
        сидинг/антибот-прохождение переиграются с нуля при следующем заходе)."""
        pool = self._pools.get(domain)
        if pool is None:
            return {"ok": True, "domain": domain, "closed": 0, "note": "не было открыто"}
        primary = self.tabs.get(domain)
        async with pool.cv:
            free = [t for t in pool.tabs if id(t) not in pool.busy]
            keep = primary if (not full and primary in free) else None
            victims = [t for t in free if t is not keep]
            for t in victims:
                pool.tabs.remove(t)
            if self.tabs.get(domain) in victims:
                self.tabs.pop(domain, None)
                if pool.tabs:
                    self.tabs[domain] = pool.tabs[0]
        closed = 0
        for t in victims:
            try:
                await t.close()
                closed += 1
            except Exception:  # noqa: BLE001 — вкладка могла умереть сама
                pass
        homed = False
        if keep is not None:
            try:                              # разгрузить память — вернуть на главную,
                await self._navigate(keep, f"https://{domain}/")  # сессия/куки/вкладка живы как есть
                homed = True
            except Exception:  # noqa: BLE001 — best-effort, вкладка всё равно осталась
                pass
        if not pool.tabs:
            self._pools.pop(domain, None)
            self._seeded.discard(domain)   # следующий заход — сидинг кук заново (профиль чист)
        busy_left = len(pool.busy) if domain in self._pools else 0
        return {"ok": True, "domain": domain, "closed": closed, "kept_primary_home": homed,
                "busy_skipped": busy_left}

    async def _reap_idle_domains(self, idle_sec: float) -> dict:
        """Фоновая уборка: схлопнуть до одной вкладки (на главной) домены, простаивающие
        дольше idle_sec. Только полностью свободные пулы — работающий домен не трогаем."""
        now = time.monotonic()
        stale = [d for d, p in list(self._pools.items())
                 if not p.busy and (now - p.last_used) >= idle_sec]
        out = {}
        for d in stale:
            out[d] = await self.close_domain(d)
        return out

    # ── самолечение: мёртвая вкладка/браузер ─────────────────────────────────
    # Браузер фермы могут убить снаружи (окно закрыли, off.cmd, крэш) — демон при этом
    # жив и отвечает ping ok, а КАЖДАЯ команда падает ConnectionClosedError (зомби —
    # хуже честного farm_down: агент не откатывается на scrape/fetch). Лечим на месте:
    # мёртвая вкладка → пересоздать; мёртвый браузер → перезапустить nodriver.
    async def _revive_browser(self) -> None:
        # Реанимация СЕРИАЛИЗОВАНА: при крэше браузера под параллельной пачкой (mscrape)
        # смерть замечают сразу НЕСКОЛЬКО визитов — без лока каждый запускал СВОЙ nodriver
        # на одном профиле (реальный инцидент 2026-07-18: два лишних окна Chrome, одно —
        # осиротевший неуправляемый браузер). Кто дождался лока после чужой реанимации —
        # выходит по номеру поколения, не перезапуская браузер повторно.
        gen = self._revive_gen
        async with self._revive_lock:
            if gen != self._revive_gen:
                return                       # другой визит уже реанимировал — браузер свежий
            await self._revive_browser_locked()
            self._revive_gen += 1

    async def _revive_browser_locked(self) -> None:
        import nodriver
        print("[farm] браузер мёртв — перезапускаю nodriver…", flush=True)
        try:
            self.browser.stop()
        except Exception:  # noqa: BLE001
            pass
        _kill_browser_tree(self.browser)
        self.tabs.clear()
        # Пулы сбрасываем НА МЕСТЕ (не пересоздавая): ожидающие на pool.cv должны проснуться
        # и увидеть пустой пул (создадут вкладки заново в новом браузере), а не зависнуть
        # навсегда на осиротевшей Condition.
        for p in list(self._pools.values()):
            async with p.cv:
                p.tabs.clear()
                p.busy.clear()
                p.cv.notify_all()
        from .fetcher.paths import profiles_root
        profile = str(profiles_root() / "_farm")
        try:
            from .fetcher import profile_maint
            profile_maint.sanitize_profile(profile)
        except Exception:  # noqa: BLE001
            pass
        _stop_chrome_proc()                 # добить прошлый процесс, иначе профиль залочен
        self.browser = await _start_browser(profile, self.headless)
        if not self.headless and self.window_mode != "normal":
            await self.set_window(self.window_mode)    # новое окно — снова с глаз долой
        print("[farm] браузер перезапущен.", flush=True)

    async def _new_tab(self, url: str):
        """Новая вкладка В ФОНЕ — окно браузера при этом НЕ поднимается.

        Обычный `browser.get(new_tab=True)` создаёт вкладку на переднем плане, и Chrome
        выводит окно наверх: при свёрнутом окне это выглядело как дёрганье (развернулось —
        свернулось) на каждой открытой вкладке. CDP умеет создать цель сразу фоновой —
        просим именно так, а на браузерах, которые этого не поддерживают, откатываемся на
        обычный путь (там окно поднимется, и его вернёт `_reapply_window_mode`)."""
        from nodriver import cdp
        b = self.browser
        try:
            target_id = await b.send(cdp.target.create_target(
                url, new_window=False, background=True, enable_begin_frame_control=True))
            await b.update_targets()
            conn = next(filter(lambda x: x.target.target_id == target_id, b.targets))
            await conn.attach()
            return conn
        except Exception:  # noqa: BLE001 — нет поддержки background → обычный путь
            return await b.get(url, new_tab=True)

    async def _open_tab(self, domain: str, url: str):
        """Новая вкладка домена (регистрацию в пуле делает _acquire_visit_tab);
        мёртвый браузер по пути реанимируется (1 повтор)."""
        await self._seed_cookies(domain)  # куки-пул (логин) — ДО первого запроса
        try:
            tab = await self._new_tab(url)
        except Exception:  # noqa: BLE001 — браузер убит снаружи → перезапуск и повтор
            await self._revive_browser()
            tab = await self._new_tab(url)
        await self._unthrottle(tab)  # фоновая вкладка ← «активная» (эмуляция), без троттлинга
        # Chrome поднимает окно, когда в нём открывается новая вкладка, — возвращаем его
        # обратно с глаз. Если человек попросил показать окно (`farm window show`), режим
        # уже не «minimized/hidden», и мы окно не трогаем: он смотрит.
        await self._reapply_window_mode()
        await self._net_attach(tab)  # слушать XHR/Fetch-ответы (данные SPA — с их же API)
        return tab

    async def _navigate(self, tab, url: str) -> None:
        """Навигация СУЩЕСТВУЮЩЕЙ вкладки БЕЗ nodriver `tab.get()`: тот делегирует в
        browser.get → повторный attach_to_target → НОВАЯ CDP-сессия, где Network-домен
        не включён — get_response_body начинает отвечать «No resource with given
        identifier», перехват тел (op net) ломается (найдено вживую 2026-07-18).
        Голый Page.navigate держит прежнюю сессию: события, enable и тела живут."""
        from nodriver import cdp
        await tab.send(cdp.page.navigate(url))

    async def _net_attach(self, tab) -> None:
        """Перехват сети вкладки: помнить последние XHR/Fetch-ответы (кольцевой буфер).
        Зачем: у SPA (DNS/Ситилинк/ВИ) данные листингов/фильтров приходят готовым JSON с их
        же API — op=net отдаёт ИХ без скролла и разбора DOM. Тела JSON качаем СРАЗУ по
        LoadingFinished: лениво нельзя — после навигации существующей вкладки (`tab.get`)
        Chrome отвечает «No resource with given identifier» даже на ответы ТЕКУЩЕЙ
        страницы (проверено вживую 2026-07-18; на свежесозданной вкладке лениво работало —
        ловушка). best-effort: сбой перехвата не мешает визитам."""
        if getattr(tab, "_tm_net", None) is not None:
            return
        from collections import deque
        from nodriver import cdp
        buf: deque = deque(maxlen=NET_BUF)
        pending: dict = {}                  # rid(str) -> запись буфера, ждущая тела
        tab._tm_net = buf

        def _on_resp(ev) -> None:
            try:
                if ev.type_ not in (cdp.network.ResourceType.XHR,
                                    cdp.network.ResourceType.FETCH):
                    return
                r = ev.response
                e = {"rid": ev.request_id, "url": r.url, "status": r.status,
                     "mime": (r.mime_type or "").lower(), "ts": time.time()}
                buf.append(e)
                if "json" in e["mime"]:
                    pending[str(ev.request_id)] = e
                    while len(pending) > NET_BUF:
                        pending.pop(next(iter(pending)))
            except Exception:  # noqa: BLE001 — перехват не должен мешать загрузке
                pass

        async def _on_fin(ev) -> None:
            e = pending.pop(str(ev.request_id), None)
            if e is None:
                return
            try:
                body, b64 = await tab.send(
                    cdp.network.get_response_body(request_id=e["rid"]))
                if b64:
                    import base64
                    body = base64.b64decode(body).decode("utf-8", "replace")
                e["bytes"] = len(body)
                if len(body) <= NET_BODY_MAX:
                    e["body"] = body
            except Exception:  # noqa: BLE001 — тело не досталось: остаётся мета
                pass

        def _on_nav(ev) -> None:
            # Навигация main-frame: net отражает ТЕКУЩУЮ страницу — хвост прошлой чистим
            # (реальный баг: после прогрева главной «последние N» были её мёртвыми ответами).
            try:
                if not getattr(ev.frame, "parent_id", None):   # только главный фрейм
                    buf.clear()
                    pending.clear()
            except Exception:  # noqa: BLE001
                pass

        try:
            tab.add_handler(cdp.network.ResponseReceived, _on_resp)
            tab.add_handler(cdp.network.LoadingFinished, _on_fin)
            tab.add_handler(cdp.page.FrameNavigated, _on_nav)
            # Network/Page-домены надо включить явно (nodriver сам не включает).
            await tab.send(cdp.network.enable(max_total_buffer_size=30_000_000,
                                              max_resource_buffer_size=10_000_000))
            await tab.send(cdp.page.enable())
        except Exception:  # noqa: BLE001 — без перехвата ферма работает как раньше
            tab._tm_net = None

    async def net_tap(self, domain: str, *, flt: Optional[str] = None, limit: int = 10,
                      with_body: bool = True) -> dict:
        """Перехваченные XHR/Fetch-ответы ОСНОВНОЙ вкладки домена (текущей страницы —
        буфер чистится при навигации). Без flt — только JSON своего домена; flt —
        подстрока URL (например 'graphql'). Тела JSON уже лежат в буфере (сняты по
        LoadingFinished); ленивый добор — фолбэк для нестандартных случаев."""
        tab = self.tabs.get(domain)
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва visit/scrape"}
        await self._acquire_tab(domain, tab)
        try:
            buf = list(getattr(tab, "_tm_net", None) or [])
            if flt:
                f = flt.casefold()
                sel = [e for e in buf if f in e["url"].casefold()]
            else:
                # Дефолт: JSON СВОЕГО домена. Иначе выборку «последние N» забивает
                # сторонняя аналитика (datago/метрика шлют десятки пингов ПОСЛЕ товарного
                # ответа API) — реальные данные выпадали из хвоста.
                def _own(u: str) -> bool:
                    return self._domain_match((urlsplit(u).hostname or ""), domain)
                sel = [e for e in buf if "json" in (e.get("mime") or "") and _own(e["url"])]
            sel = sel[-max(1, int(limit)):]
            from nodriver import cdp
            out = []
            for e in sel:
                row: dict = {"url": e["url"], "status": e.get("status"), "mime": e.get("mime")}
                if e.get("bytes") is not None:
                    row["bytes"] = e["bytes"]
                if with_body:
                    if e.get("body") is not None:      # снято по LoadingFinished
                        row["body"] = e["body"]
                    else:
                        try:                            # фолбэк: ленивый добор
                            body, b64 = await tab.send(
                                cdp.network.get_response_body(request_id=e["rid"]))
                            if b64:
                                import base64
                                body = base64.b64decode(body).decode("utf-8", "replace")
                            row["bytes"] = len(body)
                            row["body"] = body
                        except Exception as ex:  # noqa: BLE001 — тело вымыто (навигация/буфер)
                            row["body_error"] = repr(ex)[:120]
                out.append(row)
            return {"ok": True, "domain": domain, "captured_total": len(buf),
                    "shown": len(out), "responses": out}
        finally:
            await self._release_tab(domain, tab)

    # ── куки-шина: общий джар `_cookies/<domain>.json` (см. fetcher/cookies.py) ─────────
    # Логин, сделанный В ЛЮБОМ движке (ферма / uc-login / uc-фетч), доступен всем: ферма
    # сеет джар при первом заходе на домен и сбрасывает свои куки в джар после удачных
    # визитов / login_save. Профиль `_farm` и так постоянный — джар нужен ДРУГИМ движкам.
    @staticmethod
    def _domain_match(cookie_domain: str, domain: str) -> bool:
        cd = (cookie_domain or "").lstrip(".").lower()
        d = (domain or "").lower()
        return bool(cd) and (cd == d or cd.endswith("." + d) or d.endswith("." + cd))

    async def _seed_cookies(self, domain: str) -> None:
        """Подмешать куки домена из джара (раз на прогон; свой профиль уже может их иметь —
        set_cookies просто перезапишет одноимённые). best-effort."""
        if domain in self._seeded:
            return
        self._seeded.add(domain)
        try:
            from .fetcher import cookies as cjar
            jar = cjar.load_full(domain)
            if not jar:
                return
            from nodriver import cdp
            params = []
            for c in jar:
                if not c.get("domain"):
                    continue
                params.append(cdp.network.CookieParam(
                    name=c["name"], value=c["value"], domain=c["domain"],
                    path=c.get("path") or "/", secure=c.get("secure"),
                    http_only=c.get("httpOnly"),
                    expires=cdp.network.TimeSinceEpoch(c["expiry"]) if c.get("expiry") else None))
            if params:
                await self.browser.cookies.set_all(params)
                print(f"[farm] {domain}: посеяно {len(params)} кук из джара", flush=True)
        except Exception as e:  # noqa: BLE001 — сидинг не должен ронять визит
            print(f"[farm] сидинг кук {domain} не удался: {repr(e)[:120]}", flush=True)

    async def _dump_cookies(self, domain: str) -> Optional[int]:
        """Сбросить куки домена из браузера в джар (доступны HTTP-стратегиям/uc). best-effort."""
        try:
            from .fetcher import cookies as cjar
            all_ = await self.browser.cookies.get_all()
            mine = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
                     "secure": c.secure, "httpOnly": c.http_only, "expires": c.expires}
                    for c in all_ if self._domain_match(getattr(c, "domain", ""), domain)]
            return cjar.save_list(domain, mine) if mine else 0
        except Exception:  # noqa: BLE001
            return None

    def _record(self, domain: str, *, ok: bool, elapsed_s: Optional[float]) -> None:
        """Статистика фермы в общую память домена (стратегия «farm») — по ней core строит
        порядок лестницы и сравниваются движки. best-effort."""
        try:
            from .fetcher.memory import default_memory
            default_memory().record(domain, "farm", ok=ok, elapsed_s=elapsed_s)
        except Exception:  # noqa: BLE001
            pass

    def _net_offers_of_tab(self, tab, domain: str, *, max_bodies: int = 15,
                           max_bytes: int = 3_000_000) -> list:
        """Офферы из JSON-ответов API, перехваченных ИМЕННО ЭТОЙ вкладкой.

        ⚠ Почему не переиспользуем op=net (`net_tap`): тот читает ОСНОВНУЮ вкладку домена,
        а визит при параллельном mscrape уезжает в любую свободную вкладку пула — буфер
        основной относится к ДРУГОЙ странице, и подмешать его значило бы молча отдать
        чужие данные под видом своих. Поэтому берём буфер вкладки-исполнителя.
        Стоимость ограничена (последние max_bodies ответов, суммарно ≤ max_bytes) — разбор
        идёт на однопоточном loop демона и не должен тормозить параллельные визиты.
        best-effort: любой сбой → пустой список, визит не страдает."""
        try:
            buf = list(getattr(tab, "_tm_net", None) or [])
        except Exception:  # noqa: BLE001
            return []
        rows = [e for e in buf
                if e.get("body") and "json" in (e.get("mime") or "")
                and self._domain_match((urlsplit(e.get("url") or "").hostname or ""), domain)]
        out, seen, spent = [], set(), 0
        for e in rows[-max_bodies:]:
            body = e["body"]
            spent += len(body)
            if spent > max_bytes:
                break
            try:
                found = extract_offers_from_json(json.loads(body))
            except Exception:  # noqa: BLE001 — битое тело/эвристика не роняют визит
                continue
            for o in found:
                key = (o.get("name"), o.get("price"))
                if key not in seen:
                    seen.add(key)
                    out.append(o)
        return out

    async def visit(self, domain: str, url: str, *, settle: bool = True,
                    scroll: Optional[bool] = None, flow: Optional[str] = "listing",
                    observe: bool = False, quick: bool = False,
                    net: bool = False) -> dict:
        import time
        t0 = time.monotonic()
        # Вкладка из пула: конкурентные визиты ОДНОГО домена идут в разных вкладках
        # (до лимита), основная — в приоритете (тёплая). Мёртвую выкидываем и берём другую.
        while True:
            tab, fresh = await self._acquire_visit_tab(domain, url)
            reused = not fresh
            if fresh:
                break                        # новая вкладка уже открыта на url
            try:
                await self._navigate(tab, url)   # навигация тёплой вкладки (клиренс стоит)
                break
            except Exception:  # noqa: BLE001 — вкладку/браузер убили → выкинуть, взять другую
                await self._release_tab(domain, tab, dead=True)
        try:
            # nodriver возвращает управление ДО загрузки → сразу читать нельзя (пустой ~39б
            # документ). Ждём готовности: не-заставка (Qrator/ServicePipe ушла) И контент
            # набрал объём. Это же переживает антибот-редирект.
            steps_done: list = []
            if settle:
                html, settled = await self._wait_ready(tab)
                # ГЛАВНАЯ (корень домена) — НЕ скроллим и не гоняем listing-flow: там нет выдачи
                # товаров, скролл бессмыслен (prewarm и заход агента на главную). Только навигация
                # + settle. Форма поиска/меню видны и так; листинг/скролл — на страницах категорий.
                _pu = urlsplit(url)
                _is_home = _pu.path.strip("/") == "" and not _pu.query
                _flow, _scroll = (None, False) if _is_home else (flow, scroll)
                # Посайтовый РЕЦЕПТ. Приоритет — именованный FLOW из источника
                # (`sources.flows.<flow>`: wait_css/scroll/click «раскрыть характеристики»/…),
                # авторствованный исследователем. Нет флоу — общая ленивая подгрузка по
                # `fetch.scroll`/`wait_css`. Тот же словарь шагов, что у боевого фетчера.
                steps_done = await self._apply_recipe(tab, domain, flow=_flow, scroll=_scroll,
                                                      quick=quick)
                html = await tab.get_content()
            else:
                html, settled = await tab.get_content(), True
            # Реальный адрес — из самой страницы: tab.url после _navigate (Page.navigate
            # без re-attach) не обновляется nodriver'ом, полагаться на него нельзя.
            try:
                final_url = await tab.evaluate("location.href")
            except Exception:  # noqa: BLE001
                final_url = None
            res = {
                "domain": domain, "url": url,
                "final_url": final_url or getattr(tab, "url", None) or url,
                "html": html, "bytes": len(html or ""),
                "blocked": is_interstitial(html), "settled": settled,
                "steps": steps_done,
                "reused": reused, "elapsed_s": round(time.monotonic() - t0, 2),
            }
            if quick:
                res["quick"] = True   # агенту видно: верх полный, ниже сгиба возможен недогруз
            ok = bool(html) and not res["blocked"]
            if ok:                            # свежие куки → в общий джар (другим движкам)
                await self._dump_cookies(domain)
            self._record(domain, ok=ok, elapsed_s=res["elapsed_s"])
            if net and ok:
                # Офферы из API САЙТА, перехваченные этой же вкладкой: страховка на случай
                # дрейфа парсера DOM (клиент решает, использовать ли их — см. scrape()).
                no = self._net_offers_of_tab(tab, domain)
                if no:
                    res["net_offers"] = no
            if observe:                       # заход + карта элементов ОДНИМ вызовом
                dig = await self._observe(tab)
                for k in ("title", "count", "els"):
                    if k in dig:
                        res[k] = dig[k]
            return res
        finally:
            await self._release_tab(domain, tab)

    # ── интерактив: всегда на ОСНОВНОЙ вкладке домена (self.tabs[domain] = pool.tabs[0]),
    #    чтобы ref-номера/«текущая страница» были детерминированы при параллельных визитах ──
    async def snapshot(self, domain: str, *, full_page: bool = False, tag: str = "") -> dict:
        tab = self.tabs.get(domain)
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва visit/scrape"}
        await self._acquire_tab(domain, tab)
        try:
            return await self._snapshot(domain, full_page=full_page, tag=tag)
        finally:
            await self._release_tab(domain, tab)

    async def _snapshot(self, domain: str, *, full_page: bool = False, tag: str = "") -> dict:
        """PNG вкладки домена + состояние (url/title) в debug/farm — «глаза» агента."""
        tab = self.tabs.get(domain)
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва visit/scrape"}
        self._seq += 1
        st: dict = {"ok": True, "domain": domain}
        try:
            st["url"] = await tab.evaluate("location.href")
        except Exception:  # noqa: BLE001
            st["url"] = getattr(tab, "url", None)
        try:
            st["title"] = await tab.evaluate("document.title")
        except Exception:  # noqa: BLE001
            pass
        try:
            from .fetcher.paths import _safe
            name = f"{_safe(domain)}_{self._seq:03d}{('_' + tag) if tag else ''}.png"
            path = self._shots / name
            await tab.save_screenshot(str(path), format="png", full_page=full_page)
            st["shot"] = str(path)
        except Exception as e:  # noqa: BLE001 — снимок не должен ронять шаг
            st["shot_error"] = repr(e)[:150]
        return st

    async def interact(self, domain: str, cmd: dict) -> dict:
        """Одно интерактивное действие на тёплой вкладке домена. click/type/press/wait_css
        принимают css ЛИБО ref (номер из последнего observe → [data-tmref]). После
        click/click_text/type/press ответ несёт ТЕКСТОВЫЙ дайджест страницы (observe) —
        агенту не нужен скриншот, чтобы решить следующий шаг; выключается cmd.observe=False.
        PNG-снимок — только по cmd.shot=True (визуальная сверка)."""
        tab = self.tabs.get(domain)
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва visit/scrape"}
        await self._acquire_tab(domain, tab)
        try:
            op = (cmd.get("action") or "").strip()   # внешний cmd.op == "interact"; действие в .action
            css = _ref_css(cmd)
            res: dict = {"ok": True, "op": op, "domain": domain}
            try:
                if op == "click":
                    if not css:
                        raise ValueError("нужен --css или --ref")
                    n = await self._step_click(tab, css, all_=cmd.get("all", False),
                                               sleep_s=float(cmd.get("sleep", 0.3)))
                    res["clicked"] = n
                    res["ok"] = n > 0
                elif op == "click_text":
                    el = await tab.find(cmd["text"], timeout=cmd.get("timeout", 10))
                    await el.scroll_into_view()
                    await el.click()
                elif op == "type":
                    if not css:
                        raise ValueError("нужен --css или --ref")
                    await self._step_type(tab, css, cmd["value"],
                                          clear=cmd.get("clear", True),
                                          timeout=cmd.get("timeout", 10))
                elif op == "press":
                    await self._press(tab, cmd.get("key") or cmd.get("value"), css=css)
                elif op == "scroll":
                    await self._load_lazy(tab, scroll=True)
                elif op == "wait_css":
                    if not css:
                        raise ValueError("нужен --css или --ref")
                    res["ok"] = await self._sel_ok(tab, css, cmd.get("timeout", 15))
                elif op == "eval":
                    res["value"] = await self._safe_eval(tab, cmd["js"])
                elif op == "query":
                    res["items"] = await self._query(tab, cmd["css"], int(cmd.get("limit", 40)))
                elif op == "html":
                    html = await tab.get_content()
                    res["html"], res["bytes"] = html, len(html or "")
                else:
                    res["ok"], res["error"] = False, f"неизвестная op '{op}'"
            except Exception as e:  # noqa: BLE001 — сбой действия не роняет сессию
                res["ok"], res["error"] = False, repr(e)[:200]
            if cmd.get("shot"):              # PNG — только по явной просьбе (раньше был всегда)
                for k, v in (await self._snapshot(domain, tag=op)).items():
                    res.setdefault(k, v)
            want_obs = cmd.get("observe")
            if want_obs is None:
                want_obs = op in _OBSERVE_AFTER
            if want_obs and res.get("ok"):
                await self._mini_settle(tab)
                dig = await self._observe(tab, limit=int(cmd.get("obs_limit", OBSERVE_LIMIT)))
                for k in ("url", "title", "count", "els"):
                    if k in dig:
                        res.setdefault(k, dig[k])
            if res.get("ok"):     # свежие куки → джар: логин мог случиться прямо в act'ах
                await self._dump_cookies(domain)
            return res
        finally:
            await self._release_tab(domain, tab)

    async def observe(self, domain: str, *, limit: int = OBSERVE_LIMIT) -> dict:
        """Текстовая карта интерактивных элементов ОСНОВНОЙ вкладки домена (+ data-tmref)."""
        tab = self.tabs.get(domain)
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва visit/scrape"}
        await self._acquire_tab(domain, tab)
        try:
            return await self._observe(tab, limit=limit)
        finally:
            await self._release_tab(domain, tab)

    async def _observe(self, tab, *, limit: int = OBSERVE_LIMIT) -> dict:
        try:
            raw = await tab.evaluate(_OBSERVE_JS.replace("__LIMIT__", str(int(limit))))
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception as e:  # noqa: BLE001 — дайджест не должен ронять действие
            return {"ok": False, "error": f"observe: {repr(e)[:150]}"}
        if not isinstance(data, dict):
            return {"ok": False, "error": f"observe: неожиданный ответ {type(raw).__name__}"}
        return data

    async def _mini_settle(self, tab, *, timeout: float = 3.0, min_wait: float = 0.7) -> None:
        """Короткая пауза перед дайджестом: дать клику/вводу отработать (SPA-дорисовка,
        выпадашка подсказок), дождаться readyState != loading. НЕ полный _wait_ready —
        интерактив должен оставаться быстрым; недогруз добирается wait_css/повторным observe."""
        import time as _time
        await asyncio.sleep(min_wait)
        t0 = _time.monotonic()
        while _time.monotonic() - t0 < timeout:
            try:
                if await tab.evaluate("document.readyState") != "loading":
                    return
            except Exception:  # noqa: BLE001 — навигация в полёте: evaluate может временно падать
                pass
            await asyncio.sleep(0.3)

    async def search(self, domain: str, query: str, *, limit: int = OBSERVE_LIMIT) -> dict:
        """Впечатать запрос в поиск сайта ПО РЕЦЕПТУ `flows.search` источника ({q} → запрос) и
        вернуть дайджест (подсказки-категории/товары). Один вызов = вход в магазин как человек.
        Нет рецепта — ошибка с подсказкой разведать и записать flows.search."""
        try:
            from . import sources
            src = sources.get_source(domain, refresh=True)  # свежая база: агент авторствует flows на лету
            steps = (getattr(src, "flows", None) or {}).get("search") if src else None
        except Exception:  # noqa: BLE001
            steps = None
        if not steps:
            return {"ok": False, "error": f"у {domain} нет flows.search — разведай строку поиска "
                                          f"(observe) и запиши рецепт в sources/{domain}.json"}
        subst = [{k: (v.replace("{q}", query) if isinstance(v, str) else v)
                  for k, v in st.items()} for st in steps if isinstance(st, dict)]
        return await self.do_steps(domain, subst, observe=True, limit=limit)

    async def do_steps(self, domain: str, steps: list, *, observe: bool = True,
                       shot: bool = False, limit: int = OBSERVE_LIMIT) -> dict:
        """ПАЧКА шагов за один вызов (словарь тот же, что flows/_run_steps + ref/click_text/goto):
        type → press Enter → wait_css → … + финальный дайджест. Один вызов CLI = одна связка
        действий = один ход агента (вместо вызова на каждый клик). Первый шаг goto может
        открыть домен с нуля (без предварительного visit)."""
        steps = list(steps or [])
        pre_done: list = []
        tab = self.tabs.get(domain)
        acquired = False
        # Первый шаг goto исполняем сами (не в _run_steps): он умеет открыть домен с нуля
        # И лечит мёртвую вкладку/браузер (search начинается с goto → самолечение даром).
        if steps and (steps[0].get("do") or steps[0].get("action")) == "goto":
            url0 = steps[0].get("url")
            if tab is not None:
                await self._acquire_tab(domain, tab)
                acquired = True
                try:
                    await self._navigate(tab, url0)
                except Exception:  # noqa: BLE001 — вкладку/браузер убили → пересоздать
                    await self._release_tab(domain, tab, dead=True)
                    tab, acquired = None, False
            if tab is None:
                tab, fresh = await self._acquire_visit_tab(domain, url0)
                acquired = True
                if not fresh:                # гонка: досталась чужая тёплая вкладка → навигировать
                    await self._navigate(tab, url0)
            await self._wait_ready(tab)
            steps = steps[1:]
            pre_done.append("goto")
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва visit/scrape "
                                          f"(или первый шаг goto)"}
        if not acquired:
            await self._acquire_tab(domain, tab)
        try:
            res: dict = {"ok": True, "domain": domain}
            try:
                res["steps"] = pre_done + await self._run_steps(tab, steps)
            except Exception as e:  # noqa: BLE001 — не-optional шаг упал: сообщаем, вкладка живёт
                res["ok"], res["error"] = False, repr(e)[:200]
            if shot:
                for k, v in (await self._snapshot(domain, tag="do")).items():
                    res.setdefault(k, v)
            if observe:
                await self._mini_settle(tab)
                dig = await self._observe(tab, limit=limit)
                for k in ("url", "title", "count", "els"):
                    if k in dig:
                        res.setdefault(k, dig[k])
            if res.get("ok"):     # свежие куки → джар (do/search — тоже точка логина)
                await self._dump_cookies(domain)
            return res
        finally:
            await self._release_tab(domain, tab)

    async def _sel_ok(self, tab, css: str, timeout: float) -> bool:
        try:
            await tab.select(css, timeout=timeout)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def _safe_eval(self, tab, js: str):
        expr = f"(function(){{{js}}})()" if "return" in js else f"({js})"
        try:
            return await tab.evaluate(expr)
        except Exception as e:  # noqa: BLE001
            return f"eval-err:{type(e).__name__}"

    async def _query(self, tab, css: str, limit: int) -> list:
        try:
            els = await tab.select_all(css, timeout=6)
        except Exception:  # noqa: BLE001
            els = []
        out = []
        for el in els[:limit]:
            try:
                out.append({"text": (getattr(el, "text", "") or "").strip()[:140]})
            except Exception:  # noqa: BLE001
                pass
        return out

    async def close_blanks(self, keep=None) -> None:
        """Закрыть болтающиеся стартовые вкладки about:blank/chrome:// (кроме keep) — чтобы
        браузер фермы не висел с пустой начальной вкладкой (её открывает nodriver.start)."""
        try:
            for t in list(self.browser.tabs):
                if t is keep:
                    continue
                u = (getattr(t, "url", "") or "")
                if u in ("about:blank", "") or u.startswith("chrome://"):
                    try:
                        await t.close()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass

    async def _apply_recipe(self, tab, domain: str, *, flow: Optional[str],
                            scroll: Optional[bool], quick: bool = False) -> list:
        """Проиграть посайтовый рецепт: именованный FLOW источника (если есть) ИНАЧЕ общий
        _load_lazy. quick=True (opt-in) — БЕЗ скролла/добора картинок: только дождаться
        ключевого селектора (первый wait_css рецепта либо fetch.wait_css). Верх страницы
        полный, ниже сгиба возможен недогруз — для «топ-N быстро», полноту бери обычным
        путём. Возвращает список исполненных шагов (для дебага/ответа)."""
        steps = None
        try:
            from . import sources
            src = sources.get_source(domain, refresh=True)  # свежая база: агент авторствует flows на лету
            steps = (getattr(src, "flows", None) or {}).get(flow) if (src and flow) else None
        except Exception:  # noqa: BLE001
            steps = None
        if quick:
            css = next((st.get("css") for st in (steps or [])
                        if isinstance(st, dict)
                        and (st.get("do") or st.get("action")) == "wait_css"), None) \
                or self._recipe(domain, None)[1]
            if css:
                await self._step_wait_css(tab, css, QUICK_WAIT_TIMEOUT)
                return [f"quick:wait_css({css})"]
            return ["quick"]
        if steps:
            return await self._run_steps(tab, steps)
        do_scroll, wait_css = self._recipe(domain, scroll)
        if do_scroll or wait_css:
            await self._load_lazy(tab, wait_css=wait_css, scroll=do_scroll)
            return ["_load_lazy"]
        return []

    async def _run_steps(self, tab, steps) -> list:
        """Исполнить список шагов на nodriver-вкладке — ТОТ ЖЕ словарь, что `fetcher/steps.py`/
        `session` (переносимость рецептов): wait_css / wait_js / scroll / click(all/sleep) /
        type / fill / press(комбо клавиш) / sleep. Так рецепт ловит ПОЛНОЕ взаимодействие —
        селекторы + ВВОД + КОМБИНАЦИИ НАЖАТИЙ (напечатать запрос → Enter; ArrowDown → Enter;
        Ctrl+A и т.п.). click по умолчанию optional. `pause` в автономной ферме пропускаем."""
        done: list = []
        for st in steps or []:
            if not isinstance(st, dict):
                continue
            do = st.get("do") or st.get("action")
            optional = st.get("optional", do == "click")
            css = _ref_css(st)               # css ЛИБО ref (номер из observe → [data-tmref])
            try:
                if do == "wait_css":
                    await self._step_wait_css(tab, css, st.get("timeout", 20))
                elif do == "wait_js":
                    await self._step_wait_js(tab, st["js"], st.get("timeout", 12))
                elif do == "scroll":
                    await self._load_lazy(tab, scroll=True)
                elif do == "click":
                    await self._step_click(tab, css, all_=st.get("all", False),
                                           sleep_s=float(st.get("sleep", 0.4)))
                elif do == "click_text":
                    el = await tab.find(st["text"], timeout=st.get("timeout", 8))
                    await el.scroll_into_view()
                    await el.click()
                    await asyncio.sleep(float(st.get("sleep", 0.4)))
                elif do == "goto":
                    await self._navigate(tab, st["url"])
                    await self._wait_ready(tab)
                elif do in ("type", "fill"):
                    await self._step_type(tab, css, st["value"],
                                          clear=st.get("clear", do == "fill"),
                                          timeout=st.get("timeout", 10))
                elif do == "press":
                    await self._press(tab, st.get("key") or st.get("keys"), css=css)
                elif do == "sleep":
                    await asyncio.sleep(float(st.get("seconds", 0.5)))
                elif do in ("pause", None):
                    continue                  # pause в автономной ферме пропускаем
                done.append(do)
            except Exception:  # noqa: BLE001 — optional-шаг не роняет рецепт
                if not optional:
                    raise
        return done

    async def _step_type(self, tab, css: str, value: str, *, clear: bool, timeout: float) -> None:
        el = await tab.select(css, timeout=timeout)
        # Сначала КЛИК в поле (реальный фокус): у сайтов на фокус завязаны подсказки/дропдауны —
        # send_keys без него кладёт текст, но выпадашка автодополнения не открывается (DNS).
        try:
            await el.scroll_into_view()
            await el.click()
        except Exception:  # noqa: BLE001
            pass
        if clear:
            try:
                await el.clear_input()
            except Exception:  # noqa: BLE001
                pass
        await el.send_keys(str(value))

    async def _press(self, tab, spec, *, css=None) -> None:
        """Нажать клавишу/комбо (Enter, ArrowDown, `Ctrl+A`, `Shift+Tab`…). css → сперва
        сфокусировать элемент. Через CDP Input.dispatchKeyEvent (keyDown+keyUp)."""
        if not spec:
            return
        if css:
            try:
                el = await tab.select(css, timeout=8)
                await el.focus()
            except Exception:  # noqa: BLE001
                pass
        mods = 0
        keyname = str(spec)
        for p in str(spec).replace("+", " ").split():
            if p.lower() in _MODS:
                mods |= _MODS[p.lower()]
            else:
                keyname = p
        kl = keyname.lower()
        if kl in _KEYS:
            key, code, vk = _KEYS[kl]
        elif len(keyname) == 1:
            up = keyname.upper()
            key, code, vk = keyname, (f"Key{up}" if up.isalpha() else keyname), ord(up)
        else:
            key, code, vk = keyname, keyname, 0
        from nodriver import cdp
        text = key if (len(key) == 1 and mods == 0) else None
        for typ in ("keyDown", "keyUp"):
            await tab.send(cdp.input_.dispatch_key_event(
                type_=typ, modifiers=mods or None, key=key, code=code,
                windows_virtual_key_code=vk or None,
                text=(text if typ == "keyDown" else None)))

    async def _step_wait_css(self, tab, css: str, timeout: float) -> None:
        try:
            await tab.select(css, timeout=timeout)
        except Exception:  # noqa: BLE001 — не дождались: не блокируемся
            pass

    async def _step_wait_js(self, tab, js: str, timeout: float) -> None:
        import time
        # steps.py даёт тело функции с `return` ИЛИ голое выражение → приводим к выражению-вызову.
        expr = f"(function(){{{js}}})()" if "return" in js else f"({js})"
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            try:
                if await tab.evaluate(expr):
                    return
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.2)

    async def _step_click(self, tab, css: str, *, all_: bool, sleep_s: float) -> int:
        try:
            els = await tab.select_all(css, timeout=6)
        except Exception:  # noqa: BLE001 — нет элементов (кнопки): optional-клик просто пропустит
            els = []
        if not all_:
            els = els[:1]
        n = 0
        for el in els:
            try:
                await el.scroll_into_view()
                await el.click()
                n += 1
                if sleep_s:
                    await asyncio.sleep(sleep_s)
            except Exception:  # noqa: BLE001
                pass
        return n

    @staticmethod
    def _recipe(domain: str, scroll_override: Optional[bool]) -> tuple:
        """Рецепт ленивой подгрузки для домена из базы источников: (нужен_скролл, wait_css).
        scroll_override != None перекрывает конфиг источника."""
        f = {}
        try:
            from . import sources
            src = sources.get_source(domain, refresh=True)  # свежая база: агент авторствует flows на лету
            f = src.fetch if src else {}
        except Exception:  # noqa: BLE001 — домена нет в базе → без скролла
            f = {}
        scroll = bool(f.get("scroll")) if scroll_override is None else bool(scroll_override)
        return scroll, f.get("wait_css")

    async def _load_lazy(self, tab, *, wait_css=None, scroll=True) -> None:
        """Догрузить ленивый контент. (1) дождаться ключевого селектора; (2) поэтапно скроллить
        до стабилизации высоты — триггерит товары ниже сгиба и подстановку src ленивым картинкам;
        (3) дать картинкам добрать src. Всё best-effort — сбой не роняет визит."""
        if wait_css:
            try:
                await tab.select(wait_css, timeout=SETTLE_TIMEOUT)
            except Exception:  # noqa: BLE001 — селектор не появился: не блокируемся
                pass
        if scroll:
            import time as _time
            prev_h, stable = -1, 0
            for _ in range(SCROLL_MAX_STEPS):
                try:
                    await tab.evaluate("window.scrollBy(0, Math.round(window.innerHeight*0.9))")
                except Exception:  # noqa: BLE001
                    break
                # Короткий тик: ленивой подгрузке хватает, чтобы СТАРТОВАТЬ (IntersectionObserver
                # срабатывает на скролл), доборка догоняет параллельно следующим шагам и в
                # _settle_images. Долгое ожидание — только у НИЗА (см. ниже).
                await asyncio.sleep(SCROLL_TICK)
                try:
                    # высота и «у низа» одним evaluate: каждый CDP-роундтрип ~50-100мс,
                    # на 30 шагах лишний вызов на шаг — секунды
                    raw = await tab.evaluate(
                        "document.body.scrollHeight + ':' + ((window.innerHeight + "
                        "window.scrollY) >= (document.body.scrollHeight - 4))")
                    hs, _, bs = str(raw).partition(":")
                    h, at_bottom = int(hs or 0), bs == "true"
                except Exception:  # noqa: BLE001
                    break
                if at_bottom:
                    # У низа: дать infinite-scroll'у шанс подрастить высоту (окно шире старого
                    # 0.6с — полнота НЕ хуже); выросла — сразу скроллим дальше без досиживания.
                    t0 = _time.monotonic()
                    while _time.monotonic() - t0 < SCROLL_GROW_WAIT:
                        await asyncio.sleep(SCROLL_TICK)
                        try:
                            h2 = int(await tab.evaluate("document.body.scrollHeight") or 0)
                        except Exception:  # noqa: BLE001
                            break
                        if h2 > h:
                            h = h2
                            break
                # СТОП только когда докрутили ДО НИЗА И высота больше не растёт (нет новой ленивой
                # подгрузки). Иначе на фикс.-высоте странице (DNS-выдача) останавливались после
                # 2 шагов «высота не растёт», не доскроллив вниз → ленивые фото/товары не грузились.
                if at_bottom and h == prev_h:
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0
                prev_h = h
            await self._settle_images(tab)

    async def _settle_images(self, tab) -> None:
        """Дать ленивым <img> добрать src (для listing важен URL в DOM, не байты картинки).
        Ждём, пока число картинок с http-src перестанет расти (кап по времени)."""
        js = ("Array.from(document.images).filter(i => "
              "(i.currentSrc||i.getAttribute('src')||'').startsWith('http')).length")
        # Два стабильных замера подряд с короткими полли: окно подтверждения то же (~0.6с),
        # что у старой одиночной проверки с паузой 0.6с, но типовой выход быстрее, а кап
        # вдвое короче (8×0.3с против 8×0.6с).
        prev, stable = -1, 0
        for _ in range(IMG_SETTLE_STEPS):
            try:
                n = int(await tab.evaluate(js) or 0)
            except Exception:  # noqa: BLE001
                return
            if n == prev:
                stable += 1
                if stable >= 2:
                    return                    # число картинок стабилизировалось
            else:
                stable = 0
            prev = n
            await asyncio.sleep(IMG_SETTLE_PAUSE)

    async def _unthrottle(self, tab) -> None:
        """Сделать вкладку «псевдоактивной»: страница считает, что она В ФОКУСЕ и на переднем
        плане, хотя физически лежит в фоне, а окно вообще уведено за край экрана.

        Без этого Chrome душит таймеры/rAF/рендер неактивных вкладок, и ленивый контент (цены,
        картинки, дорисовка CSR) не приезжает. Включается КАЖДОЙ вкладке при открытии — то есть
        все вкладки пула активны одновременно, а не только та, что «сверху». Настройка живёт в
        CDP-сессии вкладки и переживает переходы по страницам. best-effort."""
        try:
            from nodriver import cdp
            await tab.send(cdp.emulation.set_focus_emulation_enabled(True))
            await tab.send(cdp.page.set_web_lifecycle_state("active"))
        except Exception:  # noqa: BLE001 — эмуляция не критична, не роняем визит
            pass

    async def _wait_ready(self, tab) -> tuple:
        """Дождаться ГОТОВОЙ страницы. Сигнал: не антибот-заставка, объём >= MIN_READY и размер
        СТАБИЛИЗИРОВАЛСЯ (перестал расти между опросами) — иначе на CSR-сайте (DNS) поймаем
        полурендер (readyState=complete наступает до дорисовки карточек). Так же переживаем
        Qrator-редирект (~2с). Таймаут → что есть (settled=False)."""
        import time
        t0 = time.monotonic()
        a = b = -1                         # два предыдущих размера
        html = ""
        while time.monotonic() - t0 < SETTLE_TIMEOUT:
            # Размер меряем ДЁШЕВО в странице (length), не таская весь HTML по вебсокету
            # каждый опрос (1.4МБ × N опросов = секунды); сам HTML забираем один раз,
            # когда рост уже прекратился — только для проверки заставки и возврата.
            try:
                raw = str(await tab.evaluate(
                    "(document.documentElement.outerHTML || '').length + ':' + "
                    "document.readyState + ':' + (location.href || '')") or "0::")
                parts = raw.split(":", 2)
                n = int(parts[0] or 0)
                ready_state = parts[1] if len(parts) > 1 else ""
                href = parts[2] if len(parts) > 2 else ""
            except Exception:  # noqa: BLE001 — навигация в полёте
                n, ready_state, href = 0, "", ""
            # готово: не-заставка, объём есть, рост ПРЕКРАТИЛСЯ 2 опроса подряд (иначе поймаем
            # промежуточное плато шелла до гидрации CSR) и прошёл минимум времени.
            stable2 = (a > 0 and b > 0 and n <= b * 1.02 and b <= a * 1.02 and n >= b * 0.98)
            elapsed = time.monotonic() - t0
            # Маленькая, но ЗАКОНЧЕННАЯ страница — тоже готовая. Без этой ветки крошечный
            # документ (простая страница, 404, JSON) не дотягивал до MIN_READY и честно ждал
            # весь таймаут: 20 с там, где хватает двух.
            # ⚠ Два условия обязательны, иначе за «готовую страницу» сойдёт ПУСТОТА: свежая
            # вкладка до навигации — это about:blank с документом ~39 байт и readyState
            # complete. Требуем реальный адрес и осмысленный объём.
            navigated = bool(href) and not href.startswith(("about:", "chrome:"))
            small_done = (n >= MIN_BODY and navigated and stable2
                          and ready_state == "complete" and elapsed >= 1.5)
            if ((n >= MIN_READY and stable2 and elapsed >= 1.5) or small_done):
                html = await tab.get_content()
                if not is_interstitial(html):
                    return html, True
            a, b = b, n
            await asyncio.sleep(SETTLE_POLL)
        try:
            html = await tab.get_content()
        except Exception:  # noqa: BLE001
            html = html or ""
        return html, False

    # ── логин в ферме: один раз зашёл в окно фермы → работает у всех движков ────────────
    # ── окно браузера: обычно спрятано, показывается только когда нужен человек ─────────
    async def _window_id(self):
        """(id окна, вкладка-через-которую-говорим, текущие границы). CDP-команды окна шлём
        ЧЕРЕЗ ВКЛАДКУ: у самого объекта браузера соединения может ещё не быть (сразу после
        старта оно None), а вкладка — полноценное CDP-соединение."""
        from nodriver import cdp
        tab = next(iter(self.tabs.values()), None) or getattr(self.browser, "main_tab", None)
        if tab is None:
            return None, None, None
        target_id = getattr(getattr(tab, "target", None), "target_id", None)
        wid, bounds = await tab.send(cdp.browser.get_window_for_target(target_id))
        return wid, tab, bounds

    @staticmethod
    def _state_of(bounds) -> str:
        st = getattr(bounds, "window_state", None)
        return str(getattr(st, "value", st) or "").lower()

    async def _screen_size(self, tab) -> tuple:
        """Рабочая область ЭКРАНА (нужна только чтобы показать окно человеку целиком)."""
        try:
            w = await tab.evaluate("window.screen.availWidth")
            h = await tab.evaluate("window.screen.availHeight")
            if int(w) > 400 and int(h) > 300:
                return int(w), int(h)
        except Exception:  # noqa: BLE001
            pass
        return WINDOW_MAX

    async def _reapply_window_mode(self) -> None:
        """Вернуть окно в текущий режим (свёрнуто/за краем), если оно должно быть спрятано."""
        if self.headless or self.window_mode not in ("minimized", "hidden"):
            return
        try:
            await self.set_window(self.window_mode)
        except Exception:  # noqa: BLE001 — окно не критично
            pass

    async def set_window(self, mode: str) -> dict:
        """Показать или спрятать окно браузера.

        `hidden` уводит окно ЗА КРАЙ ЭКРАНА, сохраняя ему размер развёрнутого. Почему именно
        так, а не свернуть и не headless:

        * свёрнутое окно система вправе перестать перерисовывать — ленивый контент недогрузится;
        * headless часть сайтов узнаёт и не отдаёт контент;
        * окно за краем экрана живёт полноценно: рендер, скриншоты, антибот и размер вьюпорта
          такие же, как у нормального развёрнутого окна на весь экран.

        Размер берём по рабочей области экрана, а не «примерно»: страница видит ту же ширину,
        что видел бы человек с развёрнутым браузером, и вёрстка приезжает десктопная. Эмуляцию
        размеров (setDeviceMetricsOverride) намеренно НЕ используем — она рассинхронизирует
        window.outerWidth и innerWidth, а это заметный след для антибота.

        `show` возвращает окно на экран и поднимает наверх — так делается перед тем, как звать
        человека решать капчу или входить в аккаунт. Вернуть окно можно и руками в любой
        момент: `webengine farm window show`.

        Вкладки при этом и так «псевдоактивны»: каждой при открытии включается эмуляция
        фокуса и активного жизненного цикла (см. `_unthrottle`), поэтому фоновые вкладки не
        троттлятся и грузят ленивый контент как переднего плана."""
        from nodriver import cdp
        if self.headless:
            return {"ok": False, "mode": mode, "error": "ферма запущена headless — окна нет"}
        try:
            wid, tab, cur = await self._window_id()
            if wid is None:
                return {"ok": False, "mode": mode, "error": "нет ни одной вкладки — нечего показывать"}
            state = self._state_of(cur)
            if mode == "minimized" and state == "minimized":
                self.window_mode = mode
                return {"ok": True, "mode": mode, "changed": False}   # уже свёрнуто — не дёргаем

            sw, sh = await self._screen_size(tab)
            vw, vh = _window_size_for(sw, sh)          # по монитору, но не больше FullHD
            if mode == "hidden":
                bounds = cdp.browser.Bounds(left=-32000, top=-32000, width=vw, height=vh,
                                            window_state=cdp.browser.WindowState.NORMAL)
            elif mode == "minimized":
                # Геометрию трогаем ТОЛЬКО если окно стоит за краем экрана — это бывает
                # ровно один раз, сразу после запуска (браузер стартует за краем, чтобы не
                # мигнуть). Иначе человек, развернув окно с панели задач, увидел бы его
                # где-то в минус-бесконечности.
                # Дальше — только сворачивание, без правки размеров: любая правка геометрии
                # РАЗВОРАЧИВАЕТ свёрнутое окно, и это как раз и выглядело как моргание на
                # каждой новой вкладке.
                if getattr(cur, "left", 0) is not None and getattr(cur, "left", 0) <= -10000:
                    await tab.send(cdp.browser.set_window_bounds(
                        wid, cdp.browser.Bounds(left=40, top=40, width=vw, height=vh,
                                                window_state=cdp.browser.WindowState.NORMAL)))
                await tab.send(cdp.browser.set_window_bounds(
                    wid, cdp.browser.Bounds(window_state=cdp.browser.WindowState.MINIMIZED)))
                self.window_mode = mode
                return {"ok": True, "mode": mode, "changed": True}
            else:                                  # show / normal
                bounds = cdp.browser.Bounds(left=40, top=40, width=vw, height=vh,
                                            window_state=cdp.browser.WindowState.NORMAL)
            await tab.send(cdp.browser.set_window_bounds(wid, bounds))
            self.window_mode = mode
            return {"ok": True, "mode": mode, "changed": True}
        except Exception as e:  # noqa: BLE001 — окно не критично для работы
            return {"ok": False, "mode": mode, "error": f"{type(e).__name__}: {e}"}

    async def login_open(self, domain: str, url: Optional[str] = None) -> dict:
        """Открыть/сфокусировать вкладку домена для РУЧНОГО логина. Окно браузера при этом
        ВЫВОДИТСЯ НА ЭКРАН (в обычном режиме оно спрятано за краем) — человеку надо видеть,
        что он делает. Сам логин делает человек; затем op=login_save снимет куки в пул."""
        if self.headless:
            return {"ok": False, "error": "ферма headless — логин требует видимого окна; "
                                          "перезапусти без headless (`webengine farm serve`)"}
        target = url or f"https://{domain}/"
        tab = self.tabs.get(domain)
        if tab is not None:
            await self._acquire_tab(domain, tab)
            try:
                await self._navigate(tab, target)
            except Exception:  # noqa: BLE001 — вкладку/браузер убили → пересоздать
                await self._release_tab(domain, tab, dead=True)
                tab = None
        if tab is None:
            tab, fresh = await self._acquire_visit_tab(domain, target)
            if not fresh:
                await self._navigate(tab, target)
        try:
            await self._wait_ready(tab)
            try:
                await tab.activate()          # вкладка на передний план — логиниться удобно
            except Exception:  # noqa: BLE001
                pass
            shown = await self.set_window("show")   # окно из-за края экрана — человеку под нос
            return {"ok": True, "domain": domain, "url": target, "window": shown.get("mode")}
        finally:
            await self._release_tab(domain, tab)

    async def login_save(self, domain: str) -> dict:
        """Снять куки (+localStorage) домена после ручного логина → общий пул.
        Человек своё дело сделал — окно снова убирается с глаз (если было спрятано)."""
        tab = self.tabs.get(domain)
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва login/visit"}
        await self._acquire_tab(domain, tab)
        try:
            n = await self._dump_cookies(domain)
            ls_n = None
            try:                              # у WB/Ozon часть сессии в localStorage
                from .fetcher import cookies as cjar
                items = await tab.get_local_storage()
                if isinstance(items, dict) and items:
                    ls_n = cjar.save_local_storage(domain, items)
            except Exception:  # noqa: BLE001 — localStorage опционален
                pass
            res = {"ok": n is not None, "domain": domain,
                   "cookies_saved": n, "local_storage_saved": ls_n}
        finally:
            await self._release_tab(domain, tab)
        if WINDOW_MODE == "hidden":       # человек закончил — окно снова с глаз долой
            res["window"] = (await self.set_window("hidden")).get("mode")
        return res

    async def login_save_all(self) -> dict:
        """Снять куки (+localStorage) СО ВСЕХ открытых вкладок браузера — в джар каждого
        домена. Вкладки, открытые пользователем руками (Ctrl+T в окне фермы), тоже
        считаются: домен берём из URL вкладки, а не из реестра tabs."""
        try:
            await self.browser.update_targets()   # освежить URL вкладок (ручная навигация)
        except Exception:  # noqa: BLE001
            pass
        from .fetcher.memory import domain_of
        saved: dict = {}
        for tab in list(self.browser.tabs):
            url = getattr(tab, "url", "") or ""
            if not url.startswith("http"):
                continue                          # about:blank / chrome:// / devtools
            d = domain_of(url)
            if not d or d in saved:
                continue
            await self._acquire_tab(d, tab)       # не мешать идущей операции на вкладке
            try:
                n = await self._dump_cookies(d)
                ls_n = None
                try:                              # localStorage — с вкладки этого домена
                    from .fetcher import cookies as cjar
                    items = await tab.get_local_storage()
                    if isinstance(items, dict) and items:
                        ls_n = cjar.save_local_storage(d, items)
                except Exception:  # noqa: BLE001 — localStorage опционален
                    pass
            finally:
                await self._release_tab(d, tab)
            saved[d] = {"cookies": n, "local_storage": ls_n}
        if not saved:
            return {"ok": False, "error": "нет открытых сайтов — открой вкладки в окне фермы"}
        return {"ok": True, "saved": saved}

    # ── запоминалка фильтров: фильтр на сайтах = параметр URL; добываем кодировку кликом
    #    ОДИН раз (сравнив URL до/после), дальше строим ссылку из базы без браузера.
    #    Перенесено из session.py (там было единственное место — а session теперь лишь
    #    крайний фолбэк, тогда как эта разведка нужна именно в основном пути — ферме). ──
    async def record_filter(self, domain: str, cmd: dict) -> dict:
        """После установки фильтра на ОСНОВНОЙ вкладке: сравнить URL до/после, понять, КАК
        фильтр закодирован — query-параметр, сегмент пути или опаковый хэш (Avito) — и
        записать в sources/<domain>.json (categories.<cat>.filters_detail). cmd: category,
        group, value, base (URL категории ДО фильтра; обязателен для path-фильтров)."""
        tab = self.tabs.get(domain)
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва visit/scrape"}
        await self._acquire_tab(domain, tab)
        try:
            from urllib.parse import urlsplit, parse_qsl
            from . import sources as S
            try:
                cur = await tab.evaluate("location.href")
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"не прочитать URL вкладки: {repr(e)[:150]}"}
            p_cur = urlsplit(cur)
            base = cmd.get("base") or f"{p_cur.scheme}://{p_cur.netloc}{p_cur.path}"
            p_base = urlsplit(base)
            base_q = dict(parse_qsl(p_base.query))
            query_delta = {k: v for k, v in parse_qsl(p_cur.query) if base_q.get(k) != v}
            path_changed = p_cur.path != p_base.path
            if not query_delta and not path_changed:
                return {"ok": True, "recorded": None, "url_before": base, "url_after": cur,
                        "warn": "URL не изменился — фильтр не дал URL-дельты "
                                "(возможно клиентский/через POST)"}
            src = S.get_source(domain, refresh=True)
            if src is None:
                return {"ok": False, "error": f"нет источника {domain} в базе"}
            cat = src.categories.setdefault(cmd["category"], {})
            cat.setdefault("url", base)
            fd = cat.setdefault("filters_detail", {}).setdefault(cmd["group"], {})
            if query_delta:
                kind = "query"
                for k, v in query_delta.items():
                    fd["param_key"] = k                 # ключ параметра — общий для группы
                    fd.setdefault("values", {})[str(cmd["value"])] = v
                encoding = f"query-параметр {'&'.join(f'{k}={v}' for k, v in query_delta.items())}"
            else:
                kind = "path"                           # Avito и т.п. — фильтр в пути/хэше
                fd["param_key"] = "(path)"
                fd.setdefault("values", {})[str(cmd["value"])] = cur
                encoding = f"сегмент/хэш ПУТИ: {p_base.path} → {p_cur.path}"
            path = S.upsert(src)
            return {"ok": True, "recorded": {cmd["group"]: {cmd["value"]: (query_delta or cur)}},
                    "kind": kind, "encoding": encoding, "url_before": base, "url_after": cur,
                    "file": str(path)}
        finally:
            await self._release_tab(domain, tab)

    async def apply_filter(self, domain: str, cmd: dict) -> dict:
        """Построить URL категории с фильтрами ИЗ БАЗЫ (без кликов, разведанные ранее
        record_filter) и перейти на него на ОСНОВНОЙ вкладке. cmd: category,
        filters={group: value, …}."""
        tab = self.tabs.get(domain)
        if tab is None:
            return {"ok": False, "error": f"домен {domain} не открыт — сперва visit/scrape"}
        await self._acquire_tab(domain, tab)
        try:
            from . import sources as S
            try:
                url = S.build_category_url(domain, cmd["category"], cmd.get("filters", {}))
            except KeyError as e:
                return {"ok": False, "error": f"не собрать URL: {e}"}
            await self._navigate(tab, url)
            await self._wait_ready(tab)
            return {"ok": True, "applied_url": url}
        finally:
            await self._release_tab(domain, tab)

    async def prewarm(self, domains: list) -> dict:
        out: dict = {}
        for d in domains:
            try:
                r = await self.visit(d, f"https://{d}/")
                out[d] = {"bytes": r["bytes"], "blocked": r["blocked"]}
            except Exception as e:  # noqa: BLE001
                out[d] = {"error": type(e).__name__}
        return out


# ──────────────────────────────────────────────────────────────────────────────
# Демон: браузер + TCP-сервер на одном loop
# ──────────────────────────────────────────────────────────────────────────────
async def _handle(farm: Farm, stop_evt: asyncio.Event, reader, writer) -> None:
    try:
        line = await reader.readline()
        cmd = json.loads(line.decode("utf-8")) if line else {}
        op = cmd.get("op")
        # Ключ вкладки = FQDN. Сокращение («citilink» вместо «citilink.ru») ферма раньше
        # молча принимала: заводила вкладку-дубль, а homing/реапер гнал её на несуществующий
        # https://citilink/ (реальный инцидент 2026-07-19 — 4 битые вкладки в окне фермы).
        _d = cmd.get("domain")
        if isinstance(_d, str) and _d and "." not in _d:
            res = {"ok": False, "error": f"домен '{_d}' — не полное имя (FQDN); используй "
                                         f"например '{_d}.ru' (ключ вкладки и переходы "
                                         f"строятся из него)"}
        elif op == "visit":
            res = await farm.visit(cmd["domain"], cmd["url"], settle=cmd.get("settle", True),
                                   scroll=cmd.get("scroll"), flow=cmd.get("flow", "listing"),
                                   observe=cmd.get("observe", False),
                                   quick=bool(cmd.get("quick")),
                                   net=bool(cmd.get("net")))
        elif op == "net":
            res = await farm.net_tap(cmd["domain"], flt=cmd.get("filter"),
                                     limit=int(cmd.get("limit", 10)),
                                     with_body=cmd.get("body", True))
        elif op == "observe":
            res = await farm.observe(cmd["domain"], limit=int(cmd.get("limit", OBSERVE_LIMIT)))
        elif op == "do":
            res = await farm.do_steps(cmd["domain"], cmd.get("steps") or [],
                                      observe=cmd.get("observe", True),
                                      shot=cmd.get("shot", False),
                                      limit=int(cmd.get("limit", OBSERVE_LIMIT)))
        elif op == "search":
            res = await farm.search(cmd["domain"], cmd.get("query") or "",
                                    limit=int(cmd.get("limit", OBSERVE_LIMIT)))
        elif op == "prewarm":
            res = await farm.prewarm(cmd.get("domains") or [])
        elif op == "snapshot":
            res = await farm.snapshot(cmd["domain"], full_page=cmd.get("full_page", False),
                                      tag=cmd.get("tag", ""))
        elif op == "interact":
            res = await farm.interact(cmd["domain"], cmd)
        elif op == "login":
            res = await farm.login_open(cmd["domain"], cmd.get("url"))
        elif op == "login_save":
            res = await farm.login_save(cmd["domain"])
        elif op == "login_save_all":
            res = await farm.login_save_all()
        elif op == "window":
            res = await farm.set_window(cmd.get("mode") or "show")
        elif op == "close":
            res = await farm.close_domain(cmd["domain"], full=bool(cmd.get("full")))
        elif op == "record_filter":
            res = await farm.record_filter(cmd["domain"], cmd)
        elif op == "apply_filter":
            res = await farm.apply_filter(cmd["domain"], cmd)
        elif op == "domains":
            res = {"domains": list(farm.tabs),
                   "tabs": {d: len(p.tabs) for d, p in farm._pools.items() if p.tabs}}
        elif op == "ping":
            res = {"ok": True, "domains": list(farm.tabs)}
        elif op == "stop":
            res = {"stopping": True}
            stop_evt.set()
        else:
            res = {"error": f"unknown op {op!r}"}
    except Exception as e:  # noqa: BLE001 — одна кривая команда не должна ронять демон
        res = {"error": repr(e)}
    # Перезапуск браузера был ВИДЕН ТОЛЬКО В КОНСОЛИ serve, а клиенту уходил обычный
    # ok:true — реальный случай 2026-07-21: браузер умер на тяжёлой яндекс-выдаче,
    # ферма его тихо подняла, ПОЛЬЗОВАТЕЛЬ увидел закрывшееся окно, а я (клиент) нет
    # и продолжал считать выдачу «той же сессией». Ревайв — не мелочь: он теряет
    # тёплые вкладки, пройденный антибот и куки-состояние, поэтому результат ДО и
    # ПОСЛЕ него несопоставим. Сообщаем номером поколения: клиент, помнящий прошлый,
    # видит разницу сам.
    try:
        if isinstance(res, dict):
            res.setdefault("browser_gen", farm._revive_gen)
            if farm._revive_gen and op not in ("ping", "stop"):
                res.setdefault("browser_revived",
                               f"браузер перезапускался {farm._revive_gen} раз(а) за жизнь "
                               f"фермы: тёплые вкладки/антибот/куки сброшены — если сравниваешь "
                               f"с прошлым замером, учти, что сессия другая")
    except Exception:  # noqa: BLE001 — подсказка не должна ломать ответ
        pass
    try:
        writer.write(json.dumps(res, ensure_ascii=False).encode("utf-8") + b"\n")
        await writer.drain()
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


async def _idle_reaper_loop(farm: "Farm", stop_evt: asyncio.Event) -> None:
    """Периодически закрывать вкладки доменов, простаивающих дольше IDLE_CLOSE_SEC.
    Не трогает занятые (busy) пулы — только те, где никто прямо сейчас не работает."""
    while not stop_evt.is_set():
        try:
            await asyncio.wait_for(stop_evt.wait(), timeout=IDLE_REAP_INTERVAL)
            break                            # stop_evt сработал — выходим без уборки
        except asyncio.TimeoutError:
            pass
        try:
            closed = await farm._reap_idle_domains(IDLE_CLOSE_SEC)
            if closed:
                print(f"[farm] авто-закрытие простаивающих доменов: {closed}", flush=True)
        except Exception as e:  # noqa: BLE001 — уборка не должна ронять демон
            print(f"[farm] ошибка авто-закрытия: {repr(e)[:150]}", flush=True)


_CHROME_PROC = None          # наш процесс Chrome (мы его запускаем, мы и убираем)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _exempt_localhost_from_proxy() -> None:
    """Запретить проксировать обращения к СВОЕМУ браузеру.

    Разговор с браузером идёт по http://127.0.0.1:<порт>, но `urllib` (им пользуемся и мы, и
    сам nodriver) слепо уважает переменные окружения HTTP_PROXY/HTTPS_PROXY — включая запросы
    к localhost. Если на машине живёт VPN-клиент или корпоративный прокси, ответом на
    «дай версию браузера» приходит 503 от прокси, и ферма не стартует с загадочным «Failed to
    connect to browser», хотя браузер жив и слушает. Реальный случай, стоил вечера.

    Правим ровно одно: добавляем localhost в no_proxy ЭТОГО процесса. Внешний трафик самого
    браузера через прокси настраивается отдельно (WEBENGINE_FARM_PROXY) и не затрагивается."""
    local = ["127.0.0.1", "localhost", "::1"]
    for var in ("no_proxy", "NO_PROXY"):
        cur = [x.strip() for x in (os.environ.get(var) or "").split(",") if x.strip()]
        os.environ[var] = ",".join(dict.fromkeys(local + cur))


def _devtools_ready(port: int, timeout: float) -> bool:
    """Дождаться, пока Chrome поднимет DevTools-эндпоинт. Обычный старт — 1–2 с, первый
    запуск на пустом профиле у свежего Chrome — до 10 с. Опрашиваем МИМО прокси."""
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # никакого прокси
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/json/version", timeout=2):
                return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.4)
    return False


async def _start_browser(profile: str, headless: bool, *, wait_s: float = 45.0):
    """Поднять браузер и подключиться к нему.

    Chrome запускаем САМИ, а nodriver'у отдаём готовый DevTools-адрес (host+port → он
    переходит в режим «подключиться к существующему» и процесс не трогает). Зачем не отдать
    запуск ему целиком:

    * своё окно ожидания. nodriver ждёт появления DevTools ~2.5 с и падает с «Failed to
      connect to browser»; на пустом профиле у свежего Chrome старт занимает до 10 с;
    * честный хэндл процесса — есть кого убить при остановке (в режиме «подключиться»
      nodriver про процесс ничего не знает);
    * стартовый шум браузера уходит в DEVNULL и не мешается в логе демона.

    Отдельно и обязательно: `_exempt_localhost_from_proxy()` до всего остального — иначе
    ответом на «дай версию браузера» приходит 503 от системного прокси."""
    global _CHROME_PROC
    import subprocess

    import nodriver
    from nodriver.core.config import Config

    _exempt_localhost_from_proxy()      # иначе nodriver постучится в браузер через прокси
    port = _free_port()
    cfg = Config(user_data_dir=profile, headless=headless, browser_args=list(DEFAULT_ARGS))
    cmd = [cfg.browser_executable_path, *cfg(),
           "--remote-debugging-host=127.0.0.1", f"--remote-debugging-port={port}"]

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    _CHROME_PROC = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    if not _devtools_ready(port, wait_s):
        try:
            _CHROME_PROC.kill()
        except Exception:  # noqa: BLE001
            pass
        _kill_stale_profile_chrome(profile)
        raise RuntimeError(
            f"Chrome не поднял DevTools за {wait_s:.0f} с. Проверь `webengine doctor` "
            f"(нашёлся ли Chrome) и что профиль {profile} не занят другим окном Chrome."
        )
    return await nodriver.start(host="127.0.0.1", port=port)


def _stop_chrome_proc() -> None:
    """Убить наш процесс Chrome (после browser.stop() он может пережить отключение CDP)."""
    global _CHROME_PROC
    proc, _CHROME_PROC = _CHROME_PROC, None
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


async def _serve(host: str, port: int, headless: bool, prewarm: list) -> None:
    from .fetcher.paths import profiles_root
    profile = str(profiles_root() / "_farm")
    Path(profile).mkdir(parents=True, exist_ok=True)
    # Санитайз профиля ДО старта: раздутый Default/Preferences (за много запусков пухнет до
    # сотен МБ) роняет запуск браузера. Сбрасываем тяжёлое, куки/логины целы.
    try:
        from .fetcher import profile_maint
        profile_maint.sanitize_profile(profile)
    except Exception:  # noqa: BLE001 — санитайз best-effort, не роняем старт
        pass
    browser = await _start_browser(profile, headless)
    farm = Farm(browser, headless=headless)
    if not headless and WINDOW_MODE != "normal":
        # Окно сразу с глаз долой: работать оно продолжает полностью (см. Farm.set_window),
        # а показывается только когда потребуется человек.
        print(f"[farm] окно браузера: {(await farm.set_window(WINDOW_MODE))}", flush=True)
    stop_evt = asyncio.Event()
    if prewarm:
        print(f"[farm] пред-прогрев {prewarm}…", flush=True)
        print(f"[farm] прогрев: {await farm.prewarm(prewarm)}", flush=True)
        if farm.tabs:                       # есть доменные вкладки → безопасно убрать стартовую
            await farm.close_blanks()       # about:blank (не оставляя браузер без вкладок вовсе)
    reaper_task = None
    if IDLE_CLOSE_SEC > 0:
        reaper_task = asyncio.create_task(_idle_reaper_loop(farm, stop_evt))
    server = await asyncio.start_server(
        lambda r, w: _handle(farm, stop_evt, r, w), host, port)
    print(f"[farm] serving on {host}:{port}; profile={profile}; headless={headless}; "
          f"idle_close={IDLE_CLOSE_SEC:.0f}s", flush=True)
    async with server:
        await stop_evt.wait()   # держим сервер, пока не придёт op=stop
    if reaper_task is not None:
        reaper_task.cancel()
    print("[farm] stopping browser…", flush=True)
    try:
        browser.stop()
    except Exception:  # noqa: BLE001
        pass
    _kill_browser_tree(browser)   # добить дерево Chrome (рендереры), чтобы не копились зависшие
    _stop_chrome_proc()           # процесс Chrome наш — browser.stop() лишь рвёт CDP
    _kill_stale_profile_chrome(profile)   # и на всякий случай всё, что осталось на профиле


def _profile_lock_path() -> Path:
    from .fetcher.paths import profiles_root
    return profiles_root() / "_farm.lock"


def _read_lock() -> dict:
    """Что записано о живой ферме: порт, pid и КТО её поднял. Старый формат (просто число)
    читаем тоже — лок мог остаться от предыдущей версии."""
    try:
        raw = _profile_lock_path().read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        return data
    # Старый формат — в файле просто номер порта (его же вернёт json как int).
    try:
        return {"port": int(data if data is not None else raw)}
    except (TypeError, ValueError):
        return {}


def _read_lock_port() -> Optional[int]:
    port = _read_lock().get("port")
    return int(port) if port else None


def _write_lock(port: int, *, autostarted: bool) -> None:
    """`autostarted` — ферму подняли автоматически (по требованию инструмента), а не руками.
    От этого зависит право её гасить: то, что запустил человек, инструмент не выключает."""
    try:
        p = _profile_lock_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"port": port, "pid": os.getpid(),
                                 "autostarted": bool(autostarted)}), encoding="utf-8")
    except OSError:
        pass


# ── автоподъём: инструмент не должен требовать «сначала запусти демон» ────────────────
AUTOSTART = (os.environ.get("WEBENGINE_FARM_AUTOSTART", "1").strip().lower()
             not in ("0", "off", "false", "no"))


def farm_log_path() -> Path:
    """Куда пишет ферма, поднятая автоматически (своего окна у неё нет)."""
    from .fetcher.paths import home
    return home() / "logs" / "farm.log"


def is_alive(port: int = DEFAULT_PORT, *, timeout: float = 2.0) -> bool:
    try:
        r = send({"op": "ping"}, port=port, timeout=timeout)
        return bool(isinstance(r, dict) and r.get("ok"))
    except OSError:
        return False


def ensure_running(port: int = DEFAULT_PORT, *, autostart: Optional[bool] = None,
                   wait_s: float = 60.0) -> dict:
    """Гарантировать живую ферму: жива — ничего не делаем, нет — поднимаем ФОНОМ и ждём.

    Смысл в том, чтобы у пользователя не было отдельного ритуала «сначала запусти демон»:
    первая же команда, которой нужен браузер, поднимает его сама. Демон отвязывается от
    вызвавшего процесса (у агента вызов Bash короткий — иначе ферма умерла бы вместе с ним)
    и живёт до явной остановки.

    Отключается `WEBENGINE_FARM_AUTOSTART=0` — например, на сервере, где окно показать
    негде и ферму поднимают своим способом (xvfb-run).

    Возвращает {"ok", "started": подняли ли мы, "port", "error"/"hint"}."""
    if is_alive(port):
        return {"ok": True, "started": False, "port": port}
    if autostart is None:
        autostart = AUTOSTART
    if not autostart:
        return {"ok": False, "started": False, "port": port,
                "error": "ферма не поднята, автоподъём выключен",
                "hint": "`webengine farm serve` (или сними WEBENGINE_FARM_AUTOSTART=0)"}

    import subprocess
    # pythonw.exe вместо python.exe: гарантированно без консольного окна и без мигания им
    # (DETACHED_PROCESS ниже консоль и так не создаёт, но pythonw убирает сам класс проблемы).
    exe = sys.executable
    if os.name == "nt":
        cand = Path(exe).with_name("pythonw.exe")
        if cand.exists():
            exe = str(cand)
    cmd = [exe, "-m", "webengine.farm", "serve", "--port", str(port), "--autostarted"]
    if (os.environ.get("WEBENGINE_FARM_HEADLESS", "").strip().lower()
            in ("1", "on", "true", "yes")):
        cmd.append("--headless")
    # Вывод демона — в лог-файл, а не в никуда: если ферма не поднимется, человек должен
    # иметь возможность прочитать, почему (`webengine doctor` показывает путь).
    log_path = farm_log_path()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_f = open(log_path, "ab")
    except OSError:
        log_f = subprocess.DEVNULL

    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": log_f, "stderr": log_f}
    if os.name == "nt":
        # CREATE_NO_WINDOW — чтобы не мигало и не висело консольное окно (одного
        # DETACHED_PROCESS мало: при Windows Terminal как хосте консоли окно всё равно
        # появляется). CREATE_NEW_PROCESS_GROUP отвязывает демон от вызвавшего процесса —
        # иначе он умрёт вместе с коротким вызовом агента.
        kwargs["creationflags"] = (getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(cmd, **kwargs)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "started": False, "port": port, "error": f"не смог запустить: {e}",
                "hint": "подними вручную: `webengine farm serve`"}
    finally:
        if log_f is not subprocess.DEVNULL:
            try:
                log_f.close()
            except OSError:
                pass

    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        time.sleep(1.0)
        if is_alive(port, timeout=2.0):
            return {"ok": True, "started": True, "port": port}
    return {"ok": False, "started": False, "port": port,
            "error": f"ферма не поднялась за {wait_s:.0f} с",
            "hint": "запусти `webengine farm serve` в отдельном окне и посмотри, что она пишет"}


def serve(*, host: str = HOST, port: int = DEFAULT_PORT, headless: bool = False,
          prewarm: Optional[list] = None, autostarted: bool = False) -> None:
    """Запустить демон (блокирует). nodriver на ГЛАВНОМ потоке через свой loop.

    `autostarted=True` ставит сам механизм автоподъёма — по этой пометке потом видно, что
    ферму завёл инструмент, а не человек, и её можно гасить автоматически."""
    # Гвард 1: не поднимать ВТОРУЮ ферму на том же порту. Иначе второй nodriver попытается
    # тот же профиль `_farm` → он залочен первой → браузер зависает на about:blank.
    try:
        r = send({"op": "ping"}, port=port, timeout=2)
        if isinstance(r, dict) and r.get("ok"):
            print(f"[farm] уже запущена на порту {port} — второй экземпляр НЕ нужен, выхожу.",
                  flush=True)
            return
    except OSError:
        pass                    # на ЭТОМ порту никто не отвечает → возможно, поднимаем
    # Гвард 1б: ping мог просто НЕ УСПЕТЬ (демон под тяжёлым mscrape сериализует мегабайты
    # и отвечает дольше 2с), а _kill_stale_profile_chrome ниже — необратим. Решающий тест —
    # сам ПОРТ: занят слушателем → живой демон ЕСТЬ, выходим, ничего не убивая. Реальный
    # инцидент 2026-07-18: подагент запустил `farm serve` во время пачки mscrape; ping не
    # уложился, гвард пропустил, kill снёс браузер ЖИВОЙ продовой фермы (лок-гвард №2
    # защищает только ДРУГОЙ порт — тот же порт проходил мимо него).
    try:
        _probe = socket.socket()
        _probe.bind((host, port))
        _probe.close()
    except OSError:
        print(f"[farm] порт {port} ЗАНЯТ слушателем: демон жив, просто не ответил на ping "
              f"за 2с (вероятно, под нагрузкой). НЕ поднимаю второй экземпляр и ничего "
              f"не убиваю.", flush=True)
        return
    # Гвард 2: профиль `_farm` ОДИН на диске для ЛЮБОГО порта. Гвард 1 слеп к демону на
    # ДРУГОМ порту с тем же профилем — а _kill_stale_profile_chrome() ниже убивает ЛЮБОЙ
    # chrome.exe с '_farm' в командной строке, не различая порты. Без этой проверки запуск
    # тестовой фермы на произвольном порту молча убивает чужой ЖИВОЙ (напр. продовый)
    # экземпляр на профиле — это реально происходило, лечим системно.
    locked_port = _read_lock_port()
    if locked_port is not None and locked_port != port:
        try:
            r = send({"op": "ping"}, port=locked_port, timeout=2)
        except OSError:
            r = None
        if isinstance(r, dict) and r.get("ok"):
            print(f"[farm] профиль _farm уже занят живым демоном на порту {locked_port} — "
                  f"НЕ поднимаю второй экземпляр (это убило бы его браузер). Останови тот "
                  f"демон (farm stop --port {locked_port}) или для теста используй свой "
                  f"профиль: env WEBENGINE_FETCHER_PROFILES=<временная папка>.", flush=True)
            return
        if r is None:
            try:                      # ping не успел (нагрузка) ≠ демон мёртв: решает порт
                _probe = socket.socket()
                _probe.bind((HOST, locked_port))
                _probe.close()
            except OSError:
                print(f"[farm] порт {locked_port} (лок профиля _farm) занят слушателем — "
                      f"демон жив, просто под нагрузкой. НЕ поднимаю второй экземпляр.",
                      flush=True)
                return
    # Добить осиротевший Chrome ПРОШЛОГО экземпляра нашей фермы (иначе профиль залочен и
    # новый браузер повиснет). Строго по нашему профилю — чужие окна не трогаем.
    from .fetcher.paths import profiles_root as _pr
    _kill_stale_profile_chrome(str(_pr() / "_farm"))
    _ensure_nodriver()          # починить cdp/*.py до импорта (переживает переустановку зависимостей)
    import nodriver
    _write_lock(port, autostarted=autostarted)
    try:
        nodriver.loop().run_until_complete(_serve(host, port, headless, prewarm or []))
    finally:
        try:
            if _read_lock_port() == port:
                _profile_lock_path().unlink(missing_ok=True)
        except OSError:
            pass


# ──────────────────────────────────────────────────────────────────────────────
# Синхронный клиент (сокет)
# ──────────────────────────────────────────────────────────────────────────────
def send(cmd: dict, *, host: str = HOST, port: int = DEFAULT_PORT,
         timeout: float = 120.0) -> dict:
    """Отправить команду демону и вернуть ответ (JSON). Ответ терминируется \\n; html внутри
    JSON-экранирован, литеральных \\n в теле нет — поэтому читаем до первого \\n."""
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(json.dumps(cmd, ensure_ascii=False).encode("utf-8") + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(1 << 16)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode("utf-8")) if buf else {}


def scrape(domain: str, url: str, *, listing: bool = True, scroll: Optional[bool] = None,
           quick: bool = False, port: int = DEFAULT_PORT, timeout: float = 120.0) -> dict:
    """Заход через ферму + разбор парсером WebEngine на СТОРОНЕ КЛИЕНТА (демон остаётся лёгким,
    ошибка парсера его не роняет). listing=True → parse_listing (выдача/каталог), иначе
    parse_detail (карточка). scroll: None → рецепт источника, True/False → форс ленивой подгрузки.
    quick=True — без скролла/добора картинок (верх полный, ниже сгиба возможен недогруз).
    Дроп-ин замена одноразового scrape для исследователя/агента."""
    import webengine.parser_factory as pf
    res: dict = {}
    cmd = {"op": "visit", "domain": domain, "url": url, "scroll": scroll,
           "flow": "listing" if listing else "detail", "quick": quick,
           # Страховка на дрейф парсера: демон приложит офферы из API-ответов ТОЙ ЖЕ вкладки
           # (см. Farm._net_offers_of_tab). Только для выдачи — у карточки парсер богаче.
           "net": bool(listing)}
    # До 2 попыток: холодная (только что созданная) вкладка CSR может не догидратироваться к
    # первому чтению → 0 офферов на валидной странице. Повторный visit в ТУ ЖЕ тёплую вкладку
    # добирает (клиренс стоит, гидрация завершилась). Повторяем ТОЛЬКО listing==0 и не blocked.
    for attempt in range(2):
        res = send(cmd, port=port, timeout=timeout)
        html = res.get("html") if isinstance(res, dict) else None
        meta = {k: v for k, v in (res or {}).items() if k not in ("html", "net_offers")}
        if not html:
            return {"ok": False, "error": (res or {}).get("error") or "нет html", **meta}
        net = res.get("net_offers") or []
        # Отказ магазина отвечать за ценник («цены носят ознакомительный характер»,
        # «уточняйте у менеджера») = цена-приманка. Считаем ВСЕГДА и дёшево: одна регулярка
        # по тексту. Крупные магазины так не пишут — проверено на DNS/Ситилинке.
        try:
            from . import trust as _trust
            price_trust = _trust.scan(html)
        except Exception:  # noqa: BLE001 — подсказка не должна ронять скрейп
            price_trust = None

        def _with_trust(out: dict) -> dict:
            if price_trust and price_trust["verdict"] != "clean":
                out["price_trust"] = price_trust
                out["price_trust_note"] = _trust.note_for(price_trust)
            return out

        try:
            if not listing:
                detail = pf.parse_detail(html, res.get("final_url") or url)
                out = {"ok": True, "domain": domain, "final_url": res.get("final_url"),
                       "bytes": res.get("bytes"), "blocked": res.get("blocked"), "detail": detail}
                if quick:
                    out["quick"] = True
                return _with_trust(out)
            data = pf.parse_listing(html, res.get("final_url") or url)
            # Парсер пуст, но API САЙТА отдал товары → страница ЗАГРУЗИЛАСЬ, виноват парсер
            # (дрейф вёрстки), а не гидрация: повтор не поможет — сразу отдаём net-офферы,
            # ЯВНО пометив источник (полей меньше: без image/reviews/full_title).
            if not data and net:
                out = {"ok": True, "domain": domain, "final_url": res.get("final_url"),
                       "bytes": res.get("bytes"), "blocked": res.get("blocked"),
                       "count": len(net), "offers": net, "source": "net",
                       "warn": ("парсер DOM дал 0 офферов, но API сайта отдал "
                                f"{len(net)} — вероятен ДРЕЙФ ВЁРСТКИ (нужен make-parser). "
                                "Офферы взяты из перехваченного JSON: есть name/price"
                                "/url/id/rating, НЕТ image/reviews_count/характеристик")}
                if quick:
                    out["quick"] = True
                return _with_trust(out)
            if data or res.get("blocked") or attempt == 1:
                out = {"ok": bool(data), "domain": domain, "final_url": res.get("final_url"),
                       "bytes": res.get("bytes"), "blocked": res.get("blocked"),
                       "count": len(data or []), "offers": data or []}
                if quick:
                    out["quick"] = True   # верх полный, ниже сгиба возможен недогруз
                if net and len(net) > len(data or []):
                    # Подсказка, НЕ подмена: парсер отдал меньше, чем видно в API сайта.
                    out["net_offers_available"] = len(net)
                if not data and not res.get("blocked"):
                    # Раньше тут молча возвращался ok=false БЕЗ причины (сообщение ниже было
                    # недостижимо) — агент видел пустоту и не знал, что думать.
                    out["error"] = ("0 офферов после повтора: страница отдалась, но ни парсер "
                                    "DOM, ни API сайта товаров не дали — проверь URL "
                                    "(категория/фильтр?) либо парсер устарел (make-parser)")
                return _with_trust(out)
            # 0 офферов, не blocked, первая попытка → повтор (тёплая вкладка догрузится)
        except Exception as e:  # noqa: BLE001 — нет парсера/дрейф: вернём мету, не роняем клиента
            if net:               # парсера нет/упал, но данные API есть — отдаём их
                return {"ok": True, "domain": domain, "final_url": res.get("final_url"),
                        "count": len(net), "offers": net, "source": "net",
                        "warn": f"парсер DOM недоступен ({type(e).__name__}) — офферы из "
                                f"API сайта (name/price/url/id/rating, без image/характеристик)",
                        **meta}
            # Нет парсера/дрейф — но предупреждение о цене-приманке ВСЁ РАВНО отдаём:
            # именно у незнакомых магазинов (парсера ещё нет) оно нужнее всего.
            return _with_trust({"ok": False, "error": f"parse: {type(e).__name__}",
                                **meta})
    return _with_trust({"ok": False, "error": "0 офферов после повтора", **meta})


# ── net --offers: перехваченный JSON API → офферы (доменно-независимо) ────────────────
# У SPA данные листинга приходят с их же API произвольной формы. Вместо парсера на каждый
# домен — рекурсивный обход JSON за «товароподобными» объектами: есть имя И цена. Эвристика
# сознательно консервативная (без цены объект не берём), дубли схлопываются по (имя, цена).
_NAME_KEYS = ("name", "title", "productName", "shortName", "fullName")
_PRICE_SUBKEYS = ("current", "value", "amount", "price", "min", "final")
_URL_KEYS = ("url", "slug", "link", "href")
_ID_KEYS = ("id", "productId", "sku")


def _price_of(v):
    """Число из ценоподобного значения: голое число, строка '1 299', вложенный dict."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    if isinstance(v, str):
        s = v.replace("\xa0", "").replace(" ", "").replace("₽", "").replace(",", ".")
        try:
            f = float(s)
            return f if f > 0 else None
        except ValueError:
            return None
    if isinstance(v, dict):
        for k in _PRICE_SUBKEYS:
            if k in v:
                p = _price_of(v[k])
                if p:
                    return p
    return None


def _product_of(d: dict) -> Optional[dict]:
    """Товароподобный dict → оффер {name, price[, url, id, rating, reviews_count]} или None."""
    name = next((d[k] for k in _NAME_KEYS
                 if isinstance(d.get(k), str) and d[k].strip()), None)
    if not name:
        return None
    price = None
    for k, v in d.items():
        if "price" in k.lower():
            price = _price_of(v)
            if price:
                break
    if price is None:
        return None
    out: dict = {"name": " ".join(name.split()), "price": price}
    for k in _URL_KEYS:
        if isinstance(d.get(k), str) and d[k]:
            out["url"] = d[k]
            break
    for k in _ID_KEYS:
        if d.get(k) is not None and not isinstance(d[k], (dict, list)):
            out["id"] = str(d[k])
            break
    r = d.get("rating")
    rv = _price_of(r)                      # то же «достать число» (голое или вложенное value)
    if rv and rv <= 5:
        out["rating"] = rv
    for k, v in d.items():
        kl = k.lower()
        if ("opinion" in kl or "review" in kl) and "count" in kl:
            c = _price_of(v)
            if c:
                out["reviews_count"] = int(c)
                break
    return out


def extract_offers_from_json(data) -> list:
    """Рекурсивно собрать офферы из произвольного JSON (тела ответов API SPA)."""
    out: list = []
    seen: set = set()

    def walk(o) -> None:
        if isinstance(o, dict):
            p = _product_of(o)
            if p:
                key = (p["name"], p["price"])
                if key not in seen:
                    seen.add(key)
                    out.append(p)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    return out


def net_offers(domain: str, *, flt: Optional[str] = None, limit: int = 30,
               port: int = DEFAULT_PORT, timeout: float = 60.0) -> dict:
    """Снять перехваченные JSON-ответы вкладки и вытащить из них офферы (extract_offers_
    from_json). Разбор на СТОРОНЕ КЛИЕНТА (демон лёгкий). Дубли между ответами схлопнуты."""
    res = send({"op": "net", "domain": domain, "filter": flt, "limit": limit},
               port=port, timeout=timeout)
    if not isinstance(res, dict) or not res.get("ok"):
        return res if isinstance(res, dict) else {"ok": False, "error": "нет ответа"}
    offers: list = []
    seen: set = set()
    for row in res.get("responses") or []:
        body = row.get("body")
        if not body:
            continue
        try:
            data = json.loads(body)
        except ValueError:
            continue
        for o in extract_offers_from_json(data):
            key = (o["name"], o.get("price"))
            if key not in seen:
                seen.add(key)
                offers.append(o)
    return {"ok": True, "domain": domain, "count": len(offers), "offers": offers,
            "captured_total": res.get("captured_total")}


def _domain_of_url(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _profile_snippet(domain: str) -> list:
    """1-3 строки знаний об источнике (ассортимент/поиск-vs-каталог) — печатаются вместе с
    дайджестом поиска: знание источника приходит В МОМЕНТ входа, без отдельного sources show."""
    try:
        from . import sources
        src = sources.get_source(domain, refresh=True)
        prof = (getattr(src, "profile", None) or {}) if src else {}
    except Exception:  # noqa: BLE001 — сниппет не должен ломать поиск
        return []
    out = []
    # Реальные ключи profile (см. sources/__main__: --categories→category_tree, --search→search_smart)
    for k in ("assortment", "category_tree", "search_vs_catalog", "search_smart"):
        v = prof.get(k)
        if v:
            out.append(f"  ~{k}: {' '.join(str(v).split())[:260]}")
    return out[:4]


def msearch(query: str, domains: list, *, port: int = DEFAULT_PORT,
            timeout: float = 180.0) -> list:
    """ПАРАЛЛЕЛЬНЫЙ вход в несколько магазинов: op=search по каждому домену конкурентно
    (демон исполняет разные домены одновременно — вкладка на домен; замер: 3 домена за ~10с
    вместо ~24 последовательно). Возвращает [(domain, res), …] в исходном порядке."""
    import threading
    results: dict = {}

    def one(d: str) -> None:
        try:
            results[d] = send({"op": "search", "domain": d, "query": query},
                              port=port, timeout=timeout)
        except OSError as e:
            results[d] = {"ok": False, "farm_down": True, "error": repr(e)[:120]}

    ths = [threading.Thread(target=one, args=(d,), daemon=True) for d in domains]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout + 10)
    return [(d, results.get(d) or {"ok": False, "error": "нет ответа (таймаут потока)"})
            for d in domains]


def mscrape(urls: list, *, listing: bool = True, save_dir: Optional[str] = None,
            quick: bool = False, port: int = DEFAULT_PORT, timeout: float = 150.0,
            max_workers: int = 8) -> list:
    """ПАЧКА страниц одним вызовом. Запускаются В ПОРЯДКЕ СПИСКА, конкурентно (кап
    max_workers); параллель ВНУТРИ домена демон сам ограничивает лимитом вкладок
    (sources fetch.tabs / env WEBENGINE_FARM_TABS, дефолт 3). Пачку по одному домену
    строй В ШИРИНУ (страница 1 всех сортировок → страница 2 …) — меньше шанс капчи.
    Полный JSON каждой страницы пишется в save_dir (дебаг-архив pages/ прогона), наружу —
    компактная сводка [{url, ok, name/price | count, file}, …]."""
    import hashlib
    import re as _re
    import threading
    results: dict = {}
    gate = threading.Semaphore(max(1, max_workers))

    def one(u: str) -> None:
        with gate:
            try:
                results[u] = scrape(_domain_of_url(u), u, listing=listing, quick=quick,
                                    port=port, timeout=timeout)
            except Exception as e:  # noqa: BLE001 — одна страница не роняет пачку
                results[u] = {"ok": False, "error": repr(e)[:150]}

    ths = []
    for u in urls:                  # старт строго в порядке списка (важно для «в ширину»)
        t = threading.Thread(target=one, args=(u,), daemon=True)
        t.start()
        ths.append(t)
    for t in ths:
        t.join(timeout + 30)

    rows = []
    for u in urls:
        r = results.get(u) or {"ok": False, "error": "нет ответа (таймаут потока)"}
        row = {"url": u, "ok": r.get("ok"), "domain": _domain_of_url(u)}
        det = r.get("detail") or {}
        if det:
            for k in ("name", "price"):
                if det.get(k) is not None:
                    row[k] = det[k]
        if r.get("count") is not None:
            row["count"] = r["count"]
        if r.get("error"):
            row["error"] = r["error"]
        if save_dir:
            try:
                slug = _re.sub(r"[^\w\-.]+", "_", u.rstrip("/").rsplit("/", 1)[-1])[:60]
                name = f"{row['domain']}_{slug}_{hashlib.md5(u.encode()).hexdigest()[:6]}.json"
                p = Path(save_dir)
                p.mkdir(parents=True, exist_ok=True)
                (p / name).write_text(json.dumps(r, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
                row["file"] = str(p / name)
            except OSError as e:
                row["save_error"] = repr(e)[:100]
        rows.append(row)
    return rows


def fetch_result(url: str, *, flow: Optional[str] = "listing",
                 port: int = DEFAULT_PORT, timeout: float = 120.0):
    """Заход через ферму, завёрнутый в `fetcher.FetchResult` — дроп-ин для конвейра
    (`researcher.pipeline._live_fetch`) и ступень «farm» лестницы core. Возвращает None,
    если ферма недоступна: caller откатывается на обычный `fetcher.fetch`.
    flow=None → без именованного flow источника (общий рецепт scroll/wait_css)."""
    from .fetcher.memory import domain_of
    from .fetcher.core import FetchResult
    try:
        res = send({"op": "visit", "domain": domain_of(url), "url": url, "flow": flow},
                   port=port, timeout=timeout)
    except OSError:
        return None                    # демон не поднят → откат на лестницу фетчера
    html = res.get("html") if isinstance(res, dict) else None
    return FetchResult(html=html, status=None, final_url=res.get("final_url") or url,
                       strategy="farm", ok=bool(html) and not res.get("blocked"),
                       meta={"bytes": res.get("bytes"), "farm": True}, error=res.get("error"))


# ──────────────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────────────
def _print_res(res, *, as_json: bool = False, flt: Optional[str] = None,
               show: Optional[int] = OBSERVE_SHOW) -> None:
    """Ответ с дайджестом → компактно: мета одной JSON-строкой + текстовые строки элементов
    (токен-экономия для агента). Без els (или --json) — обычный JSON."""
    if as_json or not isinstance(res, dict) or "els" not in res:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    els = res.pop("els", None)
    url = res.pop("final_url", None) or res.pop("url", "")
    res.pop("url", None)
    dig = {"url": url, "title": res.pop("title", ""), "count": res.pop("count", None),
           "els": els}
    print(json.dumps(res, ensure_ascii=False))
    print(format_digest(dig, flt=flt, max_els=show))


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    p = argparse.ArgumentParser(prog="python -m webengine.farm")
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="поднять демон-ферму (браузер + сервер)")
    sv.add_argument("--headless", action="store_true")
    sv.add_argument("--port", type=int, default=DEFAULT_PORT)
    sv.add_argument("--prewarm", default=os.environ.get("WEBENGINE_FARM_PREWARM", ""),
                    help="домены через запятую (дефолт из env WEBENGINE_FARM_PREWARM)")
    sv.add_argument("--autostarted", action="store_true",
                    help=argparse.SUPPRESS)   # ставит автоподъём: пометка «подняли не руками»
    vs = sub.add_parser("visit", help="зайти во вкладку домена (+ дайджест элементов)")
    vs.add_argument("domain")
    vs.add_argument("url")
    vs.add_argument("--port", type=int, default=DEFAULT_PORT)
    vs.add_argument("--out", help="сохранить html снимок в файл")
    vs.add_argument("--scroll", action="store_true", help="форс ленивой подгрузки (скролл)")
    vs.add_argument("--no-scroll", dest="no_scroll", action="store_true", help="выключить скролл")
    vs.add_argument("--quick", action="store_true",
                    help="БЫСТРО: без скролла/картинок, только ключевой селектор "
                         "(верх полный, ниже сгиба возможен недогруз)")
    vs.add_argument("--no-observe", dest="no_observe", action="store_true",
                    help="без текстовой карты элементов в ответе")
    vs.add_argument("--json", action="store_true", help="сырой JSON вместо текстового дайджеста")
    ob = sub.add_parser("observe", help="ТЕКСТОВАЯ карта интерактивных элементов вкладки "
                                        "(нумерует ref для act --ref; замена скриншоту)")
    ob.add_argument("domain")
    ob.add_argument("--filter", help="показать только элементы с подстрокой (текст/href)")
    ob.add_argument("--limit", type=int, default=OBSERVE_SHOW, help="сколько строк показать")
    ob.add_argument("--json", action="store_true")
    ob.add_argument("--port", type=int, default=DEFAULT_PORT)
    dp = sub.add_parser("do", help="ПАЧКА шагов одним вызовом + финальный дайджест: "
                                   "[{do:type,css|ref,value},{do:press,key:Enter},…]; "
                                   "шаги как flows + click_text/goto")
    dp.add_argument("domain")
    dp.add_argument("--steps", help="JSON-массив шагов")
    dp.add_argument("--steps-file", dest="steps_file", help="файл с JSON-массивом шагов")
    dp.add_argument("--no-observe", dest="no_observe", action="store_true",
                    help="без дайджеста в ответе")
    dp.add_argument("--shot", action="store_true", help="PNG-снимок после шагов")
    dp.add_argument("--filter", help="фильтр строк дайджеста")
    dp.add_argument("--limit", type=int, default=OBSERVE_SHOW, help="сколько строк дайджеста")
    dp.add_argument("--json", action="store_true")
    dp.add_argument("--port", type=int, default=DEFAULT_PORT)
    se = sub.add_parser("search", help="впечатать запрос в поиск сайта по flows.search "
                                       "источника → дайджест ПОДСКАЗОК (категории/товары)")
    se.add_argument("domain")
    se.add_argument("query")
    se.add_argument("--filter", help="фильтр строк дайджеста")
    se.add_argument("--limit", type=int, default=OBSERVE_SHOW, help="сколько строк дайджеста")
    se.add_argument("--json", action="store_true")
    se.add_argument("--port", type=int, default=DEFAULT_PORT)
    mse = sub.add_parser("msearch", help="ПАРАЛЛЕЛЬНО впечатать запрос в поиск НЕСКОЛЬКИХ "
                                         "магазинов (домены конкурентно) → дайджесты подсказок")
    mse.add_argument("query")
    mse.add_argument("--domains", required=True,
                     help="через запятую: dns-shop.ru,citilink.ru,ozon.ru,…")
    mse.add_argument("--filter", help="фильтр строк дайджеста")
    mse.add_argument("--limit", type=int, default=25, help="строк дайджеста НА ДОМЕН")
    mse.add_argument("--json", action="store_true")
    mse.add_argument("--port", type=int, default=DEFAULT_PORT)
    msc = sub.add_parser("mscrape", help="ПАЧКА страниц одним вызовом: разные домены "
                                         "параллельно, один домен — очередь; JSON в --save-dir")
    msc.add_argument("urls", nargs="+")
    msc.add_argument("--detail", action="store_true", help="карточки (parse_detail), не выдачи")
    # `--listing` — ЯВНЫЙ синоним дефолта. Есть у соседнего `webengine.scrape`, и агент
    # естественно переносит его сюда: без этого argparse отвечал сырым usage и терялся ход
    # (реальный случай в прогоне bec0590f5aa9). Ничего не меняет, просто не ругается.
    msc.add_argument("--listing", action="store_true",
                     help="выдача/каталог — это и так дефолт (синоним для явности)")
    msc.add_argument("--save-dir", dest="save_dir",
                     help="куда положить полные JSON (обычно $WEBENGINE_RUN_DIR/pages)")
    msc.add_argument("--quick", action="store_true",
                     help="БЫСТРО: без скролла/картинок на каждой странице "
                          "(верх полный, ниже сгиба возможен недогруз)")
    msc.add_argument("--port", type=int, default=DEFAULT_PORT)
    sc = sub.add_parser("scrape", help="заход через ферму + разбор парсером (offers/detail JSON)")
    sc.add_argument("domain")
    sc.add_argument("url")
    sc.add_argument("--detail", action="store_true", help="карточка (parse_detail) вместо выдачи")
    sc.add_argument("--listing", action="store_true",
                    help="выдача/каталог — это и так дефолт (синоним для явности)")
    sc.add_argument("--port", type=int, default=DEFAULT_PORT)
    sc.add_argument("--scroll", action="store_true", help="форс ленивой подгрузки (скролл)")
    sc.add_argument("--no-scroll", dest="no_scroll", action="store_true", help="выключить скролл")
    sc.add_argument("--quick", action="store_true",
                    help="БЫСТРО: без скролла/картинок (верх полный, ниже сгиба недогруз)")
    nt = sub.add_parser("net", help="перехваченные JSON/XHR-ответы вкладки домена — данные "
                                    "SPA с их же API, без скролла и разбора DOM; тела живут "
                                    "до следующей навигации вкладки (снимай сразу после visit)")
    nt.add_argument("domain")
    nt.add_argument("--filter", help="подстрока URL (например graphql); без него — все JSON")
    nt.add_argument("--offers", action="store_true",
                    help="вытащить ОФФЕРЫ из перехваченных JSON (имя+цена, доменно-"
                         "независимая эвристика) вместо сырых тел")
    nt.add_argument("--limit", type=int, default=20, help="сколько последних ответов взять")
    nt.add_argument("--save-dir", dest="save_dir",
                    help="сохранить тела в файлы (наружу сводка); без него тела усечены")
    nt.add_argument("--json", action="store_true", help="сырой JSON целиком (без усечения тел)")
    nt.add_argument("--port", type=int, default=DEFAULT_PORT)
    ss = sub.add_parser("snapshot", help="скриншот вкладки домена + состояние (глаза агента)")
    ss.add_argument("domain")
    ss.add_argument("--full-page", dest="full_page", action="store_true")
    ss.add_argument("--port", type=int, default=DEFAULT_PORT)
    ac = sub.add_parser("act", help="одно действие в тёплой вкладке (+ авто-дайджест после "
                                    "click/type/press; PNG — только --shot)")
    ac.add_argument("domain")
    ac.add_argument("action", choices=["click", "click_text", "type", "press", "eval",
                                       "query", "wait_css", "scroll", "html"])
    ac.add_argument("--key", help="для action=press: Enter, ArrowDown, Ctrl+A, Shift+Tab…")
    ac.add_argument("--css")
    ac.add_argument("--ref", type=int, help="номер элемента из последнего observe (вместо --css)")
    ac.add_argument("--text")
    ac.add_argument("--js")
    ac.add_argument("--value")
    ac.add_argument("--index", type=int, default=0)
    ac.add_argument("--limit", type=int, default=40)
    ac.add_argument("--all", action="store_true")
    ac.add_argument("--out", help="для action=html: сохранить снимок html")
    ac.add_argument("--shot", action="store_true", help="PNG-снимок после действия (fallback-глаза)")
    ac.add_argument("--observe", action="store_true", help="форсить дайджест и для прочих действий")
    ac.add_argument("--no-observe", dest="no_observe", action="store_true", help="без дайджеста")
    ac.add_argument("--json", action="store_true")
    ac.add_argument("--port", type=int, default=DEFAULT_PORT)
    lg = sub.add_parser("login", help="РУЧНОЙ логин в окне фермы: открыть вкладку КАЖДОГО "
                                      "домена (через запятую можно несколько), дождаться "
                                      "твоего Enter ОДИН раз и снять куки (+localStorage) "
                                      "всех доменов в общий джар — работает у всех движков")
    lg.add_argument("domain", nargs="?", default=None,
                    help="домен или несколько через запятую (dns-shop.ru,ozon.ru). "
                         "БЕЗ аргумента — свободный режим: гуляй по окну фермы сам, "
                         "по Enter сохранятся ВСЕ открытые вкладки")
    lg.add_argument("--url", help="страница логина (только для ОДНОГО домена; "
                                  "по умолчанию https://<domain>/)")
    lg.add_argument("--port", type=int, default=DEFAULT_PORT)
    ub = sub.add_parser("unblock", help="САЙТ УПЁРСЯ (капча/блок/просит войти): открыть его "
                                        "вкладку в окне фермы, позвать человека решить это "
                                        "руками и по Enter снять куки в общий пул. Дальше "
                                        "сессия работает у всех ступеней лестницы")
    ub.add_argument("domain")
    ub.add_argument("--url", help="страница, на которой упёрлись (по умолчанию https://<domain>/)")
    ub.add_argument("--reason", choices=("captcha", "login"), default="captcha",
                    help="что показать человеку: капча (по умолчанию) или просьба войти")
    ub.add_argument("--json", action="store_true")
    ub.add_argument("--port", type=int, default=DEFAULT_PORT)
    wn = sub.add_parser("window", help="показать/спрятать окно браузера (по умолчанию оно "
                                       "работает за краем экрана и не мешает)")
    wn.add_argument("mode", choices=("show", "hidden", "minimized"), nargs="?", default="show")
    wn.add_argument("--port", type=int, default=DEFAULT_PORT)
    cl = sub.add_parser("close", help="закрыть ЛИШНИЕ вкладки домена, основную оставить "
                                      "открытой на главной (тёплая сессия/антибот целы, "
                                      "дешевле следующего захода); занятую прямо сейчас "
                                      "вкладку не трогает. --full — забыть домен совсем. "
                                      "Автозакрытие простаивающих и так работает само")
    cl.add_argument("domain")
    cl.add_argument("--full", action="store_true", help="закрыть ВСЁ, включая основную "
                    "вкладку (следующий заход пройдёт антибот/сидинг кук заново)")
    cl.add_argument("--port", type=int, default=DEFAULT_PORT)
    rf = sub.add_parser("record-filter", help="после клика фильтра — сравнить URL до/после, "
                                              "записать кодировку в базу источников")
    rf.add_argument("domain")
    rf.add_argument("--category", required=True)
    rf.add_argument("--group", required=True)
    rf.add_argument("--value", required=True)
    rf.add_argument("--base", help="URL категории ДО фильтра (обязателен для path-фильтров)")
    rf.add_argument("--port", type=int, default=DEFAULT_PORT)
    af = sub.add_parser("apply-filter", help="построить URL категории с фильтрами ИЗ БАЗЫ "
                                             "(разведанных record-filter) и перейти на него")
    af.add_argument("domain")
    af.add_argument("--category", required=True)
    af.add_argument("--filters", required=True, help='JSON {"group": "value", …}')
    af.add_argument("--port", type=int, default=DEFAULT_PORT)
    for op in ("domains", "ping"):
        sp = sub.add_parser(op)
        sp.add_argument("--port", type=int, default=DEFAULT_PORT)
    st = sub.add_parser("stop", help="остановить ферму и закрыть браузер")
    st.add_argument("--port", type=int, default=DEFAULT_PORT)
    st.add_argument("--if-autostarted", action="store_true",
                    help="остановить, ТОЛЬКО если ферму подняли автоматически; ферму, "
                         "запущенную человеком, не трогать")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        pw = [d.strip() for d in args.prewarm.split(",") if d.strip()]
        serve(port=args.port, headless=args.headless, prewarm=pw,
              autostarted=args.autostarted)
        return 0

    if args.cmd == "stop" and args.if_autostarted and not _read_lock().get("autostarted"):
        print(json.dumps({"ok": True, "stopped": False,
                          "reason": "ферму запустил человек — не трогаю"}, ensure_ascii=False))
        return 0

    # Клиентские команды. Ферма не поднята — поднимаем САМИ и ждём (см. ensure_running):
    # отдельного ритуала «сначала запусти демон» у пользователя быть не должно. Исключение —
    # `ping`/`stop`: это вопросы о состоянии, поднимать ради них браузер бессмысленно.
    if args.cmd in ("ping", "stop"):
        try:
            send({"op": "ping"}, port=args.port, timeout=5)
        except OSError as e:
            print(json.dumps({"ok": False, "farm_down": True,
                              "error": f"ферма не запущена на порту {args.port} "
                                       f"({type(e).__name__})"}, ensure_ascii=False, indent=2))
            return 3
    else:
        up = ensure_running(args.port)
        if not up.get("ok"):
            print(json.dumps({"ok": False, "farm_down": True, **up}, ensure_ascii=False, indent=2))
            return 3
        if up.get("started"):
            print(f"[farm] подняла ферму автоматически (порт {args.port})", file=sys.stderr)

    scroll = True if getattr(args, "scroll", False) else (
        False if getattr(args, "no_scroll", False) else None)

    if args.cmd == "visit":
        res = send({"op": "visit", "domain": args.domain, "url": args.url, "scroll": scroll,
                    "quick": args.quick, "observe": not args.no_observe}, port=args.port)
        html = res.pop("html", None) if isinstance(res, dict) else None
        if args.out and html:
            Path(args.out).write_text(html, encoding="utf-8")
            res["out"] = args.out
        _print_res(res, as_json=args.json)
        return 0

    if args.cmd == "observe":
        res = send({"op": "observe", "domain": args.domain}, port=args.port)
        _print_res(res, as_json=args.json, flt=args.filter, show=args.limit)
        return 0

    if args.cmd == "search":
        res = send({"op": "search", "domain": args.domain, "query": args.query},
                   port=args.port, timeout=180.0)
        _print_res(res, as_json=args.json, flt=args.filter, show=args.limit)
        for ln in _profile_snippet(args.domain):
            print(ln)
        return 0

    if args.cmd == "msearch":
        domains = [d.strip() for d in args.domains.split(",") if d.strip()]
        pairs = msearch(args.query, domains, port=args.port)
        if args.json:
            print(json.dumps({d: r for d, r in pairs}, ensure_ascii=False, indent=1))
            return 0
        for d, r in pairs:
            print(f"\n### {d}")
            _print_res(r, flt=args.filter, show=args.limit)
            for ln in _profile_snippet(d):
                print(ln)
        return 0

    if args.cmd == "mscrape":
        rows = mscrape(args.urls, listing=not args.detail, save_dir=args.save_dir,
                       quick=args.quick, port=args.port)
        for row in rows:
            print(json.dumps(row, ensure_ascii=False))
        return 0

    if args.cmd == "do":
        if not args.steps and not args.steps_file:
            print(json.dumps({"ok": False, "error": "нужен --steps '<json>' или --steps-file"},
                             ensure_ascii=False))
            return 2
        try:
            raw = Path(args.steps_file).read_text(encoding="utf-8") if args.steps_file \
                else args.steps
            steps = json.loads(raw)
        except (json.JSONDecodeError, OSError) as e:
            print(json.dumps({"ok": False, "error": f"steps: {e}"}, ensure_ascii=False))
            return 2
        res = send({"op": "do", "domain": args.domain, "steps": steps,
                    "observe": not args.no_observe, "shot": args.shot}, port=args.port)
        _print_res(res, as_json=args.json, flt=args.filter, show=args.limit)
        return 0

    if args.cmd == "scrape":
        r = scrape(args.domain, args.url, listing=not args.detail, scroll=scroll,
                   quick=args.quick, port=args.port)
        offers = r.get("offers")
        if offers:                    # печать без огромного html: усечём офферы до сути
            r["offers"] = [{k: o.get(k) for k in
                            ("name", "price", "rating", "orders", "url", "image") if k in o}
                           for o in offers[:40]]
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "net":
        if args.offers:
            r = net_offers(args.domain, flt=args.filter, limit=args.limit, port=args.port)
            offers = r.get("offers")
            if offers and not args.json:   # как у scrape: усечь до сути, полные — --json
                r["offers"] = offers[:60]
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0 if r.get("ok") else 1
        res = send({"op": "net", "domain": args.domain, "filter": args.filter,
                    "limit": args.limit}, port=args.port, timeout=60.0)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        rows = res.pop("responses", None) or []
        print(json.dumps(res, ensure_ascii=False))
        for i, row in enumerate(rows, 1):
            body = row.pop("body", None)
            if body is not None and args.save_dir:
                try:
                    p = Path(args.save_dir)
                    p.mkdir(parents=True, exist_ok=True)
                    from .fetcher.paths import _safe
                    fp = p / f"{_safe(args.domain)}_net_{i:02d}.json"
                    fp.write_text(body, encoding="utf-8")
                    row["file"] = str(fp)
                except OSError as e:
                    row["save_error"] = repr(e)[:100]
            print(json.dumps(row, ensure_ascii=False))
            if body is not None and not args.save_dir:
                print("  " + body[:600].replace("\n", " ") +
                      (" …(усечено; полные тела — --save-dir)" if len(body) > 600 else ""))
        return 0 if res.get("ok") else 1

    if args.cmd == "snapshot":
        res = send({"op": "snapshot", "domain": args.domain, "full_page": args.full_page},
                   port=args.port)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "act":
        cmd = {"op": "interact", "domain": args.domain, "action": args.action,
               "css": args.css, "ref": args.ref, "text": args.text, "js": args.js,
               "value": args.value, "key": args.key, "index": args.index,
               "limit": args.limit, "all": args.all, "shot": args.shot}
        if args.observe:
            cmd["observe"] = True
        elif args.no_observe:
            cmd["observe"] = False
        res = send(cmd, port=args.port)
        html = res.pop("html", None) if isinstance(res, dict) else None
        if args.out and html:
            Path(args.out).write_text(html, encoding="utf-8")
            res["out"] = args.out
        elif html is not None:
            res["html_len"] = len(html)
        _print_res(res, as_json=args.json)
        return 0

    if args.cmd == "window":
        print(json.dumps(send({"op": "window", "mode": args.mode}, port=args.port),
                         ensure_ascii=False))
        return 0

    if args.cmd == "unblock":
        from .fetcher.captcha import handoff
        res = handoff(args.domain, url=args.url, reason=args.reason, port=args.port)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif res.get("ok"):
            print(f"[unblock] {args.domain}: снято кук {res.get('cookies_saved')}, "
                  f"localStorage {res.get('local_storage_saved') if res.get('local_storage_saved') is not None else '-'}"
                  f" — сессия в общем пуле, доступна всем ступеням")
        else:
            print(f"[unblock] не вышло: {res.get('error')}")
            if res.get("hint"):
                print(f"  {res['hint']}")
        return 0 if res.get("ok") else 1

    if args.cmd == "login":
        if not args.domain:
            # Свободный режим: без открытия вкладок — пользователь ходит по окну фермы сам.
            print("[login] Открой в окне фермы нужные сайты (Ctrl+T — новая вкладка), "
                  "войди в аккаунты, затем Enter.")
            try:
                input("  Enter — снять куки ВСЕХ открытых вкладок в общий джар... ")
            except EOFError:
                print("[login] нет интерактивного stdin — сними куки op'ом login_save_all")
                return 1
            res = send({"op": "login_save_all"}, port=args.port, timeout=120.0)
            if not res.get("ok"):
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 1
            for d, info in (res.get("saved") or {}).items():
                ls = info.get("local_storage")
                print(f"[login] {d}: кук {info.get('cookies')}, "
                      f"localStorage {ls if ls is not None else '-'} — в джаре")
            print("[login] готово: логины доступны requests/curl_cffi/uc/ферме")
            return 0
        domains = [d.strip() for d in args.domain.split(",") if d.strip()]
        if args.url and len(domains) > 1:
            print(json.dumps({"ok": False, "error": "--url применим только к одному домену"},
                             ensure_ascii=False))
            return 2
        opened = []
        for d in domains:                    # вкладка на каждый домен; одна пауза на всех
            res = send({"op": "login", "domain": d, "url": args.url},
                       port=args.port, timeout=180.0)
            if res.get("ok"):
                opened.append(d)
                print(f"[login] вкладка открыта: {res.get('url')}")
            else:
                print(f"[login] {d}: {res.get('error')}")
        if not opened:
            return 1
        print("  Войди в аккаунты во ВСЕХ вкладках окна фермы (капчи реши), затем Enter.")
        try:
            input("  Enter — снять куки всех доменов в общий джар... ")
        except EOFError:
            print("[login] нет интерактивного stdin — сними куки вручную: op=login_save")
            return 1
        rc = 0
        for d in opened:
            res = send({"op": "login_save", "domain": d}, port=args.port, timeout=60.0)
            n, ls = res.get("cookies_saved"), res.get("local_storage_saved")
            if res.get("ok"):
                print(f"[login] {d}: кук {n}, localStorage {ls if ls is not None else '-'} — в джаре")
            else:
                rc = 1
                print(f"[login] {d}: НЕ сохранил — {res.get('error')}")
        if rc == 0:
            print("[login] готово: логины доступны requests/curl_cffi/uc/ферме")
        return rc

    if args.cmd == "close":
        res = send({"op": "close", "domain": args.domain, "full": args.full},
                   port=args.port, timeout=30.0)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "record-filter":
        res = send({"op": "record_filter", "domain": args.domain, "category": args.category,
                    "group": args.group, "value": args.value, "base": args.base},
                   port=args.port, timeout=20.0)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "apply-filter":
        try:
            filters = json.loads(args.filters)
        except json.JSONDecodeError as e:
            print(json.dumps({"ok": False, "error": f"--filters: {e}"}, ensure_ascii=False))
            return 2
        res = send({"op": "apply_filter", "domain": args.domain, "category": args.category,
                    "filters": filters}, port=args.port, timeout=30.0)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    res = send({"op": args.cmd}, port=args.port)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
