"""Самолечение: детекция дрейфа вёрстки по эталонному baseline.

Идея брифа: для домена храним «ожидаемые непустые поля» (baseline по эталонному
прогону). На новом прогоне, если ранее присутствовавшие поля МАССОВО приходят
пустыми (по нескольким страницам, не по одной) — это дрейф вёрстки: вёрстка/данные
переехали и парсер пора перегенерировать.

Baseline лежит в parser_factory/baselines/<domain>.json. Решение принимаем по ПАКЕТУ
страниц (>= MIN_PAGES), чтобы единичная нестандартная карточка не считалась дрейфом.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from . import schema

# Сколько страниц минимум нужно, чтобы вообще судить о дрейфе.
MIN_PAGES = 2
# Доля страниц, на которых baseline-поле стало пустым, выше которой поле «потеряно».
LOST_FRACTION = 0.6
# Сколько baseline-полей должно быть потеряно, чтобы объявить дрейф.
MIN_LOST_FIELDS = 1
# Только «ключевые» поля (name/price/images/attributes) запускают перегенерацию;
# потеря второстепенных полей логируется, но не считается дрейфом.
TRIGGER_FIELDS = set(schema.KEY_FIELDS)

_BASELINE_DIR = Path(__file__).resolve().parent / "baselines"


def _baseline_path(domain: str) -> Path:
    safe = domain.lower().replace("/", "_")
    return _BASELINE_DIR / f"{safe}.json"


def record_baseline(domain: str, products: list[dict]) -> dict:
    """Сохранить baseline: поля, непустые ХОТЯ БЫ на половине эталонных страниц."""
    products = [p for p in products if p]
    n = len(products)
    counts: dict[str, int] = {}
    for p in products:
        for f in schema.non_empty_fields(p):
            counts[f] = counts.get(f, 0) + 1
    expected = sorted(f for f, c in counts.items() if n and c >= max(1, n / 2))
    data = {"domain": domain, "pages": n, "expected_fields": expected}
    _BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    _baseline_path(domain).write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return data


def load_baseline(domain: str) -> dict | None:
    p = _baseline_path(domain)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def has_baseline(domain: str) -> bool:
    return _baseline_path(domain).exists()


@dataclass
class DriftReport:
    domain: str
    drifted: bool = False
    pages: int = 0
    reason: str | None = None
    lost_fields: list[str] = field(default_factory=list)       # потерянные baseline-поля
    lost_key_fields: list[str] = field(default_factory=list)   # из них ключевые (триггер)
    empty_fraction: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "domain": self.domain, "drifted": self.drifted, "pages": self.pages,
            "reason": self.reason, "lost_fields": self.lost_fields,
            "lost_key_fields": self.lost_key_fields, "empty_fraction": self.empty_fraction,
        }


def detect_drift(domain: str, products: list[dict]) -> DriftReport:
    """Сравнить пакет продуктов с baseline домена. Дрейф — если ключевые
    baseline-поля массово опустели по нескольким страницам."""
    products = [p for p in products if p]
    n = len(products)
    rep = DriftReport(domain=domain, pages=n)

    baseline = load_baseline(domain)
    if not baseline:
        rep.reason = "нет baseline для домена (нечего сравнивать)"
        return rep
    if n < MIN_PAGES:
        rep.reason = f"мало страниц для суждения о дрейфе ({n} < {MIN_PAGES})"
        return rep

    expected = baseline.get("expected_fields", [])
    for f in expected:
        empties = sum(1 for p in products if schema.is_empty(p.get(f)))
        frac = empties / n
        rep.empty_fraction[f] = round(frac, 3)
        if frac >= LOST_FRACTION:
            rep.lost_fields.append(f)
            if f in TRIGGER_FIELDS:
                rep.lost_key_fields.append(f)

    if len(rep.lost_key_fields) >= MIN_LOST_FIELDS:
        rep.drifted = True
        rep.reason = (
            "ключевые поля массово пусты на "
            f"{n} страницах: {', '.join(rep.lost_key_fields)}"
        )
    elif rep.lost_fields:
        rep.reason = f"потеряны второстепенные поля: {', '.join(rep.lost_fields)}"
    else:
        rep.reason = "дрейфа не обнаружено"
    return rep


__all__ = [
    "DriftReport", "record_baseline", "load_baseline", "has_baseline",
    "detect_drift", "MIN_PAGES",
]
