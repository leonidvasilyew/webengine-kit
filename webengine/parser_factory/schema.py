"""ParsedProduct — единая форма выхода parse_detail.

Парсер любого домена обязан вернуть ПЛОСКИЙ dict этой формы: отсутствующее = None,
коллекции (images/attributes/trust_signals/breadcrumbs) по умолчанию пустые.

Здесь же:
- FIELDS        — канонический порядок полей;
- KEY_FIELDS    — поля, по непустоте которых судим «парсер ещё живой» (для дрейфа);
- make_product  — собрать продукт с дефолтами (None / [] / {});
- ensure_fields — добить произвольный dict до канонической формы;
- validate      — список проблем (нет ключей / не тот тип) — для CLI/тестов.

Это НЕЙТРАЛЬНЫЙ словарь: любой потребитель мапит его в свои структуры сам.
"""

from __future__ import annotations

# Канонический набор полей ParsedProduct (плоский dict).
# Значения по умолчанию: списки/словари — пустые, остальное — None.
_LIST_FIELDS = ("breadcrumbs", "images")
_DICT_FIELDS = ("attributes", "trust_signals")

FIELDS: tuple[str, ...] = (
    # идентичность
    "name", "brand", "sku", "mpn", "ean", "gtin", "model",
    # категория
    "category", "breadcrumbs",
    # цена / наличие
    "price", "old_price", "currency", "discount_percent", "availability",
    # характеристики
    "attributes",
    # контент
    "description_text", "images",
    # доверие
    "rating", "reviews_count", "seller", "trust_signals",
    # прочее
    "url", "condition",
)

# Поля, чья массовая пустота = «вёрстка поехала / парсер сломался» (см. drift.py).
KEY_FIELDS: tuple[str, ...] = ("name", "price", "images", "attributes")


def make_product(**values) -> dict:
    """Собрать ParsedProduct с дефолтами; переданные значения переопределяют их."""
    p: dict = {}
    for f in FIELDS:
        if f in _LIST_FIELDS:
            p[f] = []
        elif f in _DICT_FIELDS:
            p[f] = {}
        else:
            p[f] = None
    p.update({k: v for k, v in values.items() if k in FIELDS})
    return p


def ensure_fields(d: dict) -> dict:
    """Добить произвольный dict до канонической формы, сохранив лишние ключи в конце."""
    base = make_product(**{k: v for k, v in d.items() if k in FIELDS})
    for k, v in base.items():
        if v is None and k in _LIST_FIELDS:
            base[k] = []
        elif v is None and k in _DICT_FIELDS:
            base[k] = {}
    # лишние ключи парсера (домен-специфика) не теряем — кладём как есть
    for k, v in d.items():
        if k not in base:
            base[k] = v
    return base


def is_empty(value) -> bool:
    """Поле считается пустым: None, пустая строка/список/словарь."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict, tuple, set)):
        return len(value) == 0
    return False


def non_empty_fields(product: dict) -> set[str]:
    """Множество канонических полей, которые в продукте непусты."""
    return {f for f in FIELDS if not is_empty(product.get(f))}


def validate(product: dict) -> list[str]:
    """Список проблем формы (для CLI/тестов). Пустой список = всё в порядке."""
    problems: list[str] = []
    for f in FIELDS:
        if f not in product:
            problems.append(f"нет ключа {f!r}")
    for f in _LIST_FIELDS:
        if f in product and not isinstance(product[f], list):
            problems.append(f"{f} должен быть list, а не {type(product[f]).__name__}")
    for f in _DICT_FIELDS:
        if f in product and not isinstance(product[f], dict):
            problems.append(f"{f} должен быть dict, а не {type(product[f]).__name__}")
    return problems


__all__ = [
    "FIELDS", "KEY_FIELDS",
    "make_product", "ensure_fields", "is_empty", "non_empty_fields", "validate",
]
