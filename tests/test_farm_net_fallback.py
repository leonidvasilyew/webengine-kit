"""Офлайн-тест: страховка `scrape` net-офферами при дрейфе парсера DOM.

Проверяем КЛИЕНТСКУЮ логику farm.scrape (демон и браузер не нужны — подменяем `send` и
парсер). Главное, что защищаем: net-офферы НИКОГДА не подменяют данные парсера молча —
они идут в дело только когда парсер пуст/сломан, и тогда результат явно помечен
(`source: "net"` + `warn`), а когда парсер жив — максимум подсказка `net_offers_available`.

Запуск: PY tests/test_farm_net_fallback.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from webengine import farm  # noqa: E402


class _FakeParsers:
    """Заглушка webengine.parser_factory: отдаёт заданный листинг или падает."""

    def __init__(self, listing=None, raises=None):
        self._listing = listing or []
        self._raises = raises

    def parse_listing(self, html, url):
        if self._raises:
            raise self._raises
        return list(self._listing)

    def parse_detail(self, html, url):
        return {"name": "x"}


def _patch(monkey_send, parsers):
    """Подменить farm.send и импорт парсеров внутри farm.scrape."""
    farm.send = monkey_send
    sys.modules["webengine.parser_factory"] = parsers


def _run(*, parser_offers, net_offers, raises=None):
    """Один прогон scrape с заданным поведением парсера и net; возвращает (res, вызовов send)."""
    calls = {"n": 0, "cmds": []}

    def fake_send(cmd, **kw):
        calls["n"] += 1
        calls["cmds"].append(cmd)
        return {"html": "<html>page</html>", "bytes": 100, "blocked": False,
                "final_url": cmd["url"], "net_offers": list(net_offers)}

    _patch(fake_send, _FakeParsers(parser_offers, raises))
    res = farm.scrape("shop.ru", "https://shop.ru/cat/", listing=True)
    return res, calls


def main() -> int:
    real_send = farm.send
    real_pf = sys.modules.get("webengine.parser_factory")
    try:
        p3 = [{"name": "A", "price": 1, "image": "i"}, {"name": "B", "price": 2},
              {"name": "C", "price": 3}]
        n2 = [{"name": "A", "price": 1}, {"name": "B", "price": 2}]
        n9 = [{"name": f"N{i}", "price": i} for i in range(9)]

        # 1. Парсер богаче net → используем парсер, БЕЗ подсказки и без пометок.
        res, calls = _run(parser_offers=p3, net_offers=n2)
        assert res["ok"] and res["count"] == 3, res
        assert res["offers"][0].get("image") == "i", "должны быть данные парсера (с image)"
        assert "source" not in res and "net_offers_available" not in res, res
        assert calls["n"] == 1, "лишний повтор визита"

        # 2. Парсер жив, но в API позиций больше → ПОДСКАЗКА, не подмена.
        res, _ = _run(parser_offers=p3, net_offers=n9)
        assert res["count"] == 3 and res["offers"][0].get("image") == "i", res
        assert res["net_offers_available"] == 9, res
        assert res.get("source") is None, "подменять данные парсера нельзя"

        # 3. Парсер ПУСТ, API отдал товары → net в дело, явная пометка, БЕЗ повтора визита
        #    (страница загрузилась — виноват парсер, повтор бессмыслен).
        res, calls = _run(parser_offers=[], net_offers=n9)
        assert res["ok"] and res["count"] == 9, res
        assert res["source"] == "net", res
        assert "ДРЕЙФ" in res["warn"] and "make-parser" in res["warn"], res["warn"]
        assert calls["n"] == 1, f"повтор не нужен, когда API уже отдал данные: {calls['n']}"

        # 4. Парсер УПАЛ (нет парсера/дрейф), но API отдал → net в дело с пометкой.
        res, _ = _run(parser_offers=[], net_offers=n2, raises=KeyError("no parser"))
        assert res["ok"] and res["source"] == "net" and res["count"] == 2, res
        assert "парсер DOM недоступен" in res["warn"], res["warn"]

        # 5. Пусто и там и там → честная ошибка ПОСЛЕ повтора (старое поведение цело).
        res, calls = _run(parser_offers=[], net_offers=[])
        assert res["ok"] is False and "0 офферов" in res["error"], res
        assert calls["n"] == 2, f"повтор обязателен, когда данных нет вовсе: {calls['n']}"

        # 6. Карточка (listing=False) net НЕ запрашивает — у парсера деталей полей больше.
        def fake_send_detail(cmd, **kw):
            assert cmd.get("net") is False, f"для detail net не нужен: {cmd}"
            return {"html": "<html/>", "final_url": cmd["url"], "bytes": 10}

        _patch(fake_send_detail, _FakeParsers())
        farm.scrape("shop.ru", "https://shop.ru/product/1/", listing=False)

        print("OK: farm scrape + net-страховка — приоритет парсера, явные пометки, "
              "без лишних повторов.")
        return 0
    finally:
        farm.send = real_send
        if real_pf is not None:
            sys.modules["webengine.parser_factory"] = real_pf
        else:
            sys.modules.pop("webengine.parser_factory", None)


if __name__ == "__main__":
    sys.exit(main())
