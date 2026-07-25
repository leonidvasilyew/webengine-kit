# Fetcher pool

Универсальный модуль фетчинга ThingMatch. Остальные модули просят «дай страницу по URL»,
а фетчер сам решает, КАК её достать, и помнит, что сработало для домена.

## Как пользоваться

```python
from webengine.fetcher import fetch, fetch_many, FetchOptions, login

res = fetch("https://example.com/")
# res: FetchResult(html, status, final_url, strategy, ok, meta, error)
if res.ok:
    print(res.strategy, len(res.html))

# Параллельно (тёплый пул uc ≤ 5 драйверов, остальное в очередь):
results = fetch_many(["https://a.ru/1", "https://b.ru/2", ...])

# Тонкая настройка:
res = fetch(url, FetchOptions(wait_css="#price", scroll=True, headless=True))

# Войти в аккаунт сайта руками, чтобы потом не ловить капчу (интерактивно):
login("avito.ru")
```

### Что делает `fetch`

1. **Лестница стратегий** (лёгкая → тяжёлая):
   `requests → curl_cffi → selenium → undetected → undetected_adblock`.
2. **Память домена.** Старт — со стратегии, что сработала в прошлый раз
   (`fetcher_memory.json`). Провал/капча → деградирует к более тяжёлой и обновляет память.
3. **Тёплый пул uc-драйверов** (≤ 5 одновременно). Один драйвер на профиль/домен;
   между запросами не закрывается, переиспользуется. После закрытия — чистка профиля
   (`profile_maint`), чтобы `user-data-dir` не пух и не ронял Chrome.
4. **Капча.** Детектится (`captcha.py`); в видимом окне зовёт пользователя (звук + пауза),
   даёт решить руками и перечитывает страницу. Не возвращает «успех» с мусором.
5. **Дебаг-архив.** Каждый прогон → `debug/fetcher/<run_id>/`: `events.jsonl`
   (`fetch_start/strategy_switch/captcha/fetch_done`) + HTML-снимки артефактами.

## Тестирование в одиночку (CLI)

```powershell
# Фетч одного/нескольких URL — печатает таблицу и кладёт снимки в debug/fetcher/<run_id>/
python -m webengine.fetcher https://example.com/
python -m webengine.fetcher https://a.ru https://b.ru --workers 5

# Принудительная стратегия (в обход памяти/лестницы):
python -m webengine.fetcher https://www.dns-shop.ru/ --strategy undetected_adblock

# Авто-прогон без окон и без приглашений к капче:
python -m webengine.fetcher https://example.com/ --headless --no-pause

# Интерактивный вход в аккаунт сайта:
python -m webengine.fetcher --login avito.ru
```

Чтобы увидеть память способа: запусти один URL дважды — во второй раз колонка
`стратегия` сразу покажет запомненную (без перебора лёгких).

## Конфигурация (env)

| Переменная | Назначение | По умолчанию |
|---|---|---|
| `WEBENGINE_FETCHER_MEMORY` | путь к JSON памяти домена | `<репо>/fetcher_memory.json` |
| `WEBENGINE_FETCHER_PROFILES` | корень Chrome-профилей | `<репо>/.fetcher_profiles` |
| `WEBENGINE_FETCHER_POOL` | размер пула uc-драйверов | `5` |
| `WEBENGINE_FETCHER_NO_PAUSE` | `1` — не звать пользователя на капчу | — |
| `WEBENGINE_CHROME` | путь к `chrome.exe` | автодетект |
| `WEBENGINE_CHROME_MAJOR` | мажорная версия Chrome для uc | автодетект из реестра |
| `WEBENGINE_DEBUG_DIR` | корень дебаг-архива (общий для всех модулей) | `<репо>/debug` |

## Файлы модуля

- `core.py` — `fetch` / `fetch_many` / `login`, эскалация стратегий, RunLog, капча.
- `toolbox.py` — сами стратегии (копия из ThingBase с доработками) + `load_page`.
- `pool.py` — тёплый пул uc-драйверов с очередью и вытеснением.
- `memory.py` — память способа по домену (JSON).
- `captcha.py` — детекция блока/капчи + сигнал пользователю.
- `profile_maint.py` — обслуживание Chrome-профилей (копия из ThingBase).

## Отложено

Раздача свежих кук логина на все/общие профили и поиск браузера надёжнее uc — отдельные
этапы. Интерфейс заложен (профиль на домен, `login`), но эти части пока не реализованы.
