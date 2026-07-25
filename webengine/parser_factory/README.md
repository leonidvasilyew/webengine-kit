# Parser factory

Достаёт из HTML структуру товара. На каждый домен — свой парсер; новый под домен
**пишет LLM (Claude Code)**, а готовые парсеры **сами замечают дрейф вёрстки** и зовут
перегенерацию. Парсер только ИЗВЛЕКАЕТ (в т.ч. сырые анти-фрод сигналы) — судит позже
модуль доверия на стороне Researcher.

## Публичный контракт

```python
from webengine.parser_factory import parse_detail, parse_listing

product = parse_detail(html, url)     # карточка товара -> ParsedProduct (плоский dict)
offers  = parse_listing(html, url)    # страница выдачи  -> list[dict]
```

Диспетчер по домену сам находит парсер в реестре. Нет парсера -> `NoParserError`
(или генерация при `auto_generate=True` + `html_snapshot_path`).

Вход берётся у фетчера:
```python
from webengine.fetcher import fetch
res = fetch(url)
product = parse_detail(res.html, res.final_url)
```

## ParsedProduct

Плоский dict канонической формы (см. `schema.py`, `schema.FIELDS`); отсутствующее =
None, коллекции пустые. Поля: идентичность (`name`/`brand`/`sku`/`mpn`/`ean`/`gtin`/
`model`), `category`/`breadcrumbs`, цена (`price`/`old_price`/`currency`/
`discount_percent`/`availability`), `attributes` (ВСЕ характеристики из таблицы),
`description_text`, `images` (ПОЛНЫЙ список URL всех фото), доверие (`rating`/
`reviews_count`/`seller`/`trust_signals`), `url`, `condition`.

`trust_signals` — сырые сигналы ВЕРБАТИМ (продавец/бейджи, отзывы/распределение/даты,
`old_price` vs `price`). Парсер ничего не вычисляет и не отбрасывает — это работа модуля
доверия. Маппинг ParsedProduct -> `contracts.Offer` делает Researcher (Offer тут НЕ
импортируем).

## Раскладка

```
parser_factory/
  __init__.py        parse_detail / parse_listing / check_drift (диспетчер)
  schema.py          ParsedProduct: FIELDS, KEY_FIELDS, make_product/ensure_fields/validate
  registry.py        домен -> модуль parsers/<domain> (лёгкий domain_of, без зависимостей фетчера)
  drift.py           baseline + детекция дрейфа вёрстки (самолечение)
  generator.py       генерация/перегенерация парсера через Claude Code
  parser_task_prompt.txt   UTF-8 промт-шаблон для генератора
  parsers/
    citilink_ru.py   первый парсер (порт прототипа: __NEXT_DATA__ + JSON-LD)
    _backups/        бэкапы парсеров перед перегенерацией
  baselines/         <domain>.json — ожидаемые непустые поля по эталону
  fixtures/          сохранённые HTML для тестов без сети
```

Каждый парсер в `parsers/` объявляет `DOMAINS = ("example.ru",)`,
`parse_detail(html, url)` и `parse_listing(html, url)`. Реестр находит его по домену
(с учётом поддоменов).

## Самолечение (дрейф вёрстки)

1. `drift.record_baseline(domain, products)` по эталонному прогону сохраняет
   `baselines/<domain>.json` — поля, непустые на большинстве эталонных страниц.
2. На прогоне `check_drift(domain, products)` сравнивает ПАКЕТ страниц (>= 2) с baseline:
   если ключевые поля (`name`/`price`/`images`/`attributes`) массово опустели — дрейф.
   Решение по нескольким страницам, не по одной.
3. При дрейфе событие `drift` в RunLog; с `auto_regenerate=True` зовётся
   перегенерация (тот же путь, что генерация; старый парсер бэкапится).

## Генерация нового парсера (Claude Code)

```python
from webengine.parser_factory import generator
generator.generate("example.ru", "path/to/snapshot.html")          # пишет parsers/example_ru.py
generator.generate("example.ru", snapshot, regenerate=True)        # с бэкапом старого
spec = generator.generate("example.ru", snapshot, dry_run=True)    # только собрать команду/папку
```

Обобщает прототип `LLM Claude Code/run_parser_agent.ps1`: кладёт `snapshot.html` +
UTF-8 `task_prompt.txt` в рабочую папку и зовёт `claude -p <ASCII-бутстрап> --model
claude-sonnet-4-6 --effort medium --permission-mode acceptEdits`. Модель/effort
параметризуются. Нужен `claude` в PATH.

## CLI / тесты в одиночку

```
python -m webengine.parser_factory page.html --url https://www.citilink.ru/product/...
python -m webengine.parser_factory page.html --listing
python -m webengine.parser_factory a.html b.html --domain citilink.ru --record-baseline
python -m webengine.parser_factory a.html b.html --domain citilink.ru --drift   # rc=2 при дрейфе
```

Печатает JSON (`ensure_ascii=False`) и пишет дебаг-архив `debug/parser_factory/<run_id>/`
через RunLog (события `parse_start`/`parse_done`/`missing_fields`/`drift`/`regenerate` +
снимки входа и распарсенный JSON).

```
python -m pytest tests/test_parser_factory.py -q
```
