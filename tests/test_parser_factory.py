"""Парсер-фабрика без чужих парсеров: кит приезжает пустым, парсер пишется под твой сайт.

Поэтому тест сам создаёт парсер в ПОЛЬЗОВАТЕЛЬСКОЙ папке и проверяет весь путь: реестр его
находит, диспетчер по домену маршрутизирует, форма результата каноническая, дрейф вёрстки
ловится, а незнакомый домен даёт внятную ошибку вместо тишины.

Запуск: python tests/test_parser_factory.py   ИЛИ   python -m pytest tests/test_parser_factory.py -q
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = Path(tempfile.mkdtemp(prefix="webengine-test-"))
os.environ["WEBENGINE_HOME"] = str(_TMP)
os.environ["WEBENGINE_PARSERS"] = str(_TMP / "parsers")

from webengine import parser_factory as pf                    # noqa: E402
from webengine.parser_factory import drift, registry, schema  # noqa: E402

URL = "https://shop.test/p/42"

_PAGE = """<html><head>
  <meta property="og:image" content="https://shop.test/img/42.jpg">
</head><body>
  <h1 class="title">Кофемолка ручная Barista X1</h1>
  <span class="price" data-price="2490">2 490 ₽</span>
  <span class="brand">Barista</span>
  <span class="sku">X1-2026</span>
</body></html>"""

# Парсер, который «написал make-parser»: кладём в пользовательскую папку, как это делает
# реальный поток (в каталог пакета писать нельзя — pip его перетирает).
_PARSER_SRC = '''
"""Тестовый парсер shop.test (создан тестом)."""
import re

DOMAINS = ("shop.test",)


def _text(html, cls):
    m = re.search(rf'class="{cls}"[^>]*>([^<]+)<', html)
    return m.group(1).strip() if m else None


def parse_detail(html, url):
    price = re.search(r'data-price="(\\d+)"', html)
    return {
        "name": _text(html, "title"),
        "price": float(price.group(1)) if price else None,
        "currency": "RUB",
        "brand": _text(html, "brand"),
        "sku": _text(html, "sku"),
        "url": url,
    }


def parse_listing(html, url):
    return []
'''


def _install_parser():
    d = Path(os.environ["WEBENGINE_PARSERS"])
    d.mkdir(parents=True, exist_ok=True)
    (d / "shop_test.py").write_text(_PARSER_SRC, encoding="utf-8")
    registry._registry(refresh=True)


def test_registry_finds_user_parser():
    """Главное свойство упаковки: парсер из пользовательской папки виден реестру."""
    _install_parser()
    assert registry.get_parser("shop.test") is not None
    assert registry.parser_for_url("https://m.shop.test/p/1") is not None, "поддомен тоже"
    assert "shop.test" in registry.known_domains()


def test_detail_canonical_shape():
    product = pf.parse_detail(_PAGE, URL)
    assert product["name"].startswith("Кофемолка")
    assert product["price"] == 2490.0 and product["currency"] == "RUB"
    assert pf.validate(product) == [], "форма должна быть канонической"
    for f in schema.FIELDS:
        assert f in product, f"поле {f} должно добиваться до канонической формы"


def test_listing_on_detail_is_empty():
    assert pf.parse_listing(_PAGE, URL) == []


def test_no_parser_clear_error():
    """Нет парсера — это НЕ молчание: агент должен получить понятный повод позвать make-parser."""
    try:
        pf.parse_detail("<html></html>", "https://unknown-xyz.example/p/1")
    except pf.NoParserError as e:
        assert "unknown-xyz.example" in str(e)
    else:
        raise AssertionError("ожидали NoParserError")


def test_drift_detection():
    """Вёрстка поехала — поля опустели на ВСЕХ страницах пакета: это ловится по baseline."""
    orig = drift._BASELINE_DIR
    drift._BASELINE_DIR = _TMP / "baselines"
    drift._BASELINE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        good = pf.parse_detail(_PAGE, URL)
        drift.record_baseline("shop.test", [good, good])
        assert drift.has_baseline("shop.test")

        broken = pf.parse_detail("<html><body>ничего</body></html>", URL)
        rep = drift.detect_drift("shop.test", [broken, broken])
        assert rep.drifted is True
        assert "name" in rep.lost_key_fields or "price" in rep.lost_key_fields

        assert drift.detect_drift("shop.test", [good, good]).drifted is False
    finally:
        drift._BASELINE_DIR = orig


def test_drift_needs_multiple_pages():
    assert drift.detect_drift("shop.test", [{"name": None}]).drifted is False


def test_make_static_neutralizes_page():
    """Снимок для генерации парсера должен быть безопасным: без редиректов и живых скриптов."""
    html = (
        '<html><head>'
        '<meta http-equiv="refresh" content="0; url=/captcha">'
        '<link rel="preload" href="/app.js" as="script">'
        '<script src="https://cdn/x.js"></script>'
        '<script>location.href="/bot"</script>'
        '</head><body><a href="/p/1">товар</a></body></html>'
    )
    out = pf.make_static(html, base_url="https://shop.test/search?q=x")
    low = out.lower()
    assert 'type="text/plain"' in low
    assert "<script src=" not in low
    assert 'data-orig-src="https://cdn/x.js"' in low
    assert "http-equiv" not in low or "refresh" not in low
    assert "preload" not in low
    assert "<base" in low and "shop.test/search" in low
    assert "товар" in out


def test_generator_builds_plan_without_calling_claude():
    """Генерация парсера — делегирование агенту; план команды собирается и проверяется
    без запуска (dry-run), а результат обязан писаться в пользовательскую папку."""
    snap = _TMP / "snapshot.html"
    snap.write_text(_PAGE, encoding="utf-8")
    spec = pf.generator.generate("shop2.test", snap, dry_run=True)
    assert spec.module_name == "shop2_test"
    assert spec.out_path.parent == Path(os.environ["WEBENGINE_PARSERS"])
    assert spec.cmd[0] == "claude"
    assert (spec.workdir / "task_prompt.txt").exists()
    assert (spec.workdir / "snapshot.html").exists()


if __name__ == "__main__":
    test_registry_finds_user_parser()
    test_detail_canonical_shape()
    test_listing_on_detail_is_empty()
    test_no_parser_clear_error()
    test_drift_detection()
    test_drift_needs_multiple_pages()
    test_make_static_neutralizes_page()
    test_generator_builds_plan_without_calling_claude()
    print("OK: парсер-фабрика — свой парсер найден, форма канонична, дрейф ловится.")
