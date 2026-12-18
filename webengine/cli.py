"""Единая точка входа: `webengine <часть> …`.

Это ровно те же модули, что и `python -m webengine.<часть>`, но одной короткой командой и
без привязки к пути venv — навыкам агента и документации нужен стабильный вызов, который
одинаково работает на любой машине.

    webengine farm serve                     поднять браузер-демон (одна кнопка на сеанс)
    webengine farm visit example.com <url>   зайти и получить карту элементов
    webengine farm unblock example.com       капча/блок → позвать человека
    webengine fetch <url> [--out page.html]  достать страницу лестницей
    webengine cookies list                   общий пул кук
    webengine scrape <url> [--listing]       фетч + разбор парсером → JSON
    webengine sources show example.com       база знаний о сайте
    webengine parser <domain> <snapshot>     написать парсер под домен
    webengine img <url|file>                 картинка → PNG (чтобы агент её увидел)
    webengine doctor                         всё ли готово к работе
    webengine where                          где кит хранит состояние

`webengine <часть> --help` показывает справку самой части.
"""

from __future__ import annotations

import sys

_PARTS = {
    "farm": "webengine.farm",
    "fetch": "webengine.fetcher",
    "cookies": "webengine.fetcher",      # → `fetcher cookies …`
    "scrape": "webengine.scrape",
    "sources": "webengine.sources",
    "parser": "webengine.parser_factory.generator",
    "profiles": "webengine.profiles",
    "img": "webengine.viewimg",
}

_USAGE = __doc__


def _doctor() -> int:
    """Готов ли кит к работе. Первое, что стоит запустить после установки."""
    import shutil
    ok = True
    print(f"python           : {sys.version.split()[0]}")

    from .farm import DEFAULT_PORT, _ensure_nodriver, send
    _ensure_nodriver()
    try:
        import nodriver  # noqa: F401,PLC0415
        print("nodriver         : ок")
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"nodriver         : СЛОМАН — {type(e).__name__}: {e}")

    from .fetcher.http import curl_cffi_available
    print(f"curl_cffi        : {'ок' if curl_cffi_available() else 'нет (опционально: pip install webengine-kit[curl])'}")

    # Прокси в окружении — самая коварная поломка: браузер запускается и слушает, но ответом
    # на локальный запрос к нему приходит 503 от прокси, и ферма «не стартует» без причины.
    import os
    proxied = [v for v in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")
               if os.environ.get(v)]
    if proxied:
        bypass = (os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or "")
        state = "localhost исключён" if "127.0.0.1" in bypass or "localhost" in bypass else (
            "localhost НЕ исключён — ферма сама добавит его в no_proxy при старте")
        print(f"прокси в env     : {', '.join(proxied)} ({state})")

    chrome = shutil.which("chrome") or shutil.which("google-chrome")
    if not chrome:
        for p in (os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
                  r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                  r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                  "/usr/bin/google-chrome"):
            import os
            if os.path.exists(p):
                chrome = p
                break
    if chrome:
        print(f"Chrome           : {chrome}")
    else:
        ok = False
        print("Chrome           : НЕ НАЙДЕН — ферме нужен установленный Chrome")

    try:
        res = send({"op": "ping"}, port=DEFAULT_PORT, timeout=2)
        print(f"ферма            : жива, открытых доменов {len(res.get('domains') or [])}")
    except Exception:  # noqa: BLE001
        print("ферма            : пока не запущена. Первая команда visit запустит её автоматически")

    from .fetcher import paths
    print(f"состояние        : {paths.home()}")
    return 0 if ok else 1


def _where() -> int:
    from .fetcher import paths
    print(f"состояние кита : {paths.home()}")
    print(f"  профиль браузера : {paths.profiles_root()}")
    print(f"  пул кук          : {paths.cookies_root()}")
    print(f"  память доменов   : {paths.memory_path()}")
    print(f"  твои парсеры     : {paths.parsers_dir()}")
    print(f"  твоя база сайтов : {paths.sources_dir()}")
    print(f"  дебаг-архив      : {paths.debug_root()}")
    print("\nперекрыть целиком: WEBENGINE_HOME=<путь>")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(_USAGE)
        return 0
    if argv[0] in ("-V", "--version", "version"):
        from . import __version__
        print(__version__)
        return 0
    if argv[0] == "where":
        return _where()
    if argv[0] == "doctor":
        return _doctor()

    part = argv[0]
    module = _PARTS.get(part)
    if module is None:
        print(f"не знаю части {part!r}. Есть: {', '.join(sorted(_PARTS))}, where\n",
              file=sys.stderr)
        print(_USAGE, file=sys.stderr)
        return 2

    rest = argv[1:]
    if part == "cookies":            # сахар: `webengine cookies list` = `fetcher cookies list`
        rest = ["cookies"] + rest

    import importlib
    mod = importlib.import_module(module)
    fn = getattr(mod, "main", None)
    if fn is None:                    # у пакета CLI лежит в __main__
        mod = importlib.import_module(module + ".__main__")
        fn = mod.main
    return fn(rest) or 0


if __name__ == "__main__":
    sys.exit(main())
