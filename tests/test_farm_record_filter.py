"""Оффлайн-тест record_filter/apply_filter фермы (перенесены из session.py) — браузер не
трогаем: подменяем вкладку заглушкой и sources._DIR временной папкой, чтобы не писать в
реальную базу источников.

Запуск: python -m pytest tests/test_farm_record_filter.py -q   ИЛИ   python tests/test_farm_record_filter.py
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import webengine.sources as sources  # noqa: E402
from webengine.farm import Farm  # noqa: E402


class FakeTab:
    def __init__(self, url):
        self.url = url

    async def evaluate(self, js):
        assert js == "location.href"
        return self.url

    async def get(self, url):
        self.url = url

    async def send(self, cdp_cmd):
        # Farm._navigate шлёт голый cdp.page.navigate (без tab.get — тот пере-attach'ит
        # CDP-сессию и ломает перехват сети). Двигаем url заглушки, как сделал бы браузер.
        try:
            req = cdp_cmd.send(None)   # CDP-генератор: первый send отдаёт {method, params}
            url = (req.get("params") or {}).get("url")
            if url:
                self.url = url
            cdp_cmd.close()
        except Exception:
            pass
        return None

    async def get_content(self):
        return "<html>ok</html>"


def _setup_temp_sources(tmp_dir: Path):
    # Своя база сайтов подменяется env-переменной (а не подстановкой приватного поля):
    # так тест идёт тем же путём, что и пользователь с WEBENGINE_SOURCES.
    os.environ["WEBENGINE_SOURCES"] = str(tmp_dir)
    sources._CACHE = None
    (tmp_dir / "shop.test.json").write_text(json.dumps({
        "domain": "shop.test", "name": "Shop", "kind": "store",
        "categories": {}, "fetch": {}, "parsers": {}, "urls": {},
    }, ensure_ascii=False), encoding="utf-8")


def make_farm(tab):
    farm = Farm(browser=object(), headless=True)
    farm.tabs["shop.test"] = tab
    farm._pool("shop.test").tabs.append(tab)
    return farm


def test_record_filter_query_param():
    """Клик фильтра добавил ?price=100-500 → записывается как query-параметр."""
    with tempfile.TemporaryDirectory() as td:
        _setup_temp_sources(Path(td))
        tab = FakeTab("https://shop.test/cat/phones/?price=100-500")

        async def run():
            farm = make_farm(tab)
            return await farm.record_filter("shop.test", {
                "category": "phones", "group": "price", "value": "100-500",
                "base": "https://shop.test/cat/phones/",
            })
        res = asyncio.run(run())
        assert res["ok"] is True
        assert res["kind"] == "query"
        assert res["encoding"].startswith("query-параметр")

        src = sources.get_source("shop.test", refresh=True)
        fd = src.categories["phones"]["filters_detail"]["price"]
        assert fd["param_key"] == "price"
        assert fd["values"]["100-500"] == "100-500"


def test_record_filter_path_segment():
    """Фильтр закодирован в ПУТИ (без query) → kind=path, запоминаем URL целиком."""
    with tempfile.TemporaryDirectory() as td:
        _setup_temp_sources(Path(td))
        tab = FakeTab("https://shop.test/cat/phones/brand-apple/")

        async def run():
            farm = make_farm(tab)
            return await farm.record_filter("shop.test", {
                "category": "phones", "group": "brand", "value": "apple",
                "base": "https://shop.test/cat/phones/",
            })
        res = asyncio.run(run())
        assert res["ok"] is True
        assert res["kind"] == "path"

        src = sources.get_source("shop.test", refresh=True)
        fd = src.categories["phones"]["filters_detail"]["brand"]
        assert fd["param_key"] == "(path)"
        assert fd["values"]["apple"] == "https://shop.test/cat/phones/brand-apple/"


def test_record_filter_no_delta_warns():
    """URL не изменился после «клика» — честно сообщаем, ничего не пишем."""
    with tempfile.TemporaryDirectory() as td:
        _setup_temp_sources(Path(td))
        tab = FakeTab("https://shop.test/cat/phones/")

        async def run():
            farm = make_farm(tab)
            return await farm.record_filter("shop.test", {
                "category": "phones", "group": "brand", "value": "apple",
                "base": "https://shop.test/cat/phones/",
            })
        res = asyncio.run(run())
        assert res["ok"] is True
        assert res["recorded"] is None
        assert "warn" in res


def test_apply_filter_builds_url_from_db():
    """После record_filter — apply_filter строит URL БЕЗ клика и переходит на него."""
    with tempfile.TemporaryDirectory() as td:
        _setup_temp_sources(Path(td))
        tab = FakeTab("https://shop.test/cat/phones/?price=100-500")

        async def run():
            farm = make_farm(tab)
            await farm.record_filter("shop.test", {
                "category": "phones", "group": "price", "value": "100-500",
                "base": "https://shop.test/cat/phones/",
            })
            return await farm.apply_filter("shop.test", {
                "category": "phones", "filters": {"price": "100-500"},
            })
        res = asyncio.run(run())
        assert res["ok"] is True
        assert "price=100-500" in res["applied_url"]
        assert tab.url == res["applied_url"]     # реально перешли


if __name__ == "__main__":
    test_record_filter_query_param()
    test_record_filter_path_segment()
    test_record_filter_no_delta_warns()
    test_apply_filter_builds_url_from_db()
    print("OK: farm record_filter/apply_filter (перенесено из session.py).")
