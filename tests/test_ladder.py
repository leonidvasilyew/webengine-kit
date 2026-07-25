"""Лестница фетча: порядок ступеней по статистике и поведение, когда ферма не поднята.

Сети здесь нет: ступени подменяются заглушками, память уводится во временную папку.

Запуск: python tests/test_ladder.py   ИЛИ   python -m pytest tests/test_ladder.py -q
"""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = tempfile.mkdtemp(prefix="webengine-test-")
os.environ["WEBENGINE_HOME"] = _TMP
os.environ["WEBENGINE_FETCHER_NO_PAUSE"] = "1"        # тест никого не зовёт к браузеру

from webengine.fetcher import core                      # noqa: E402
from webengine.fetcher.core import (                    # noqa: E402
    DEFAULT_LADDER, FetchOptions, FetchResult, fetch, ladder_for,
)
from webengine.fetcher.memory import DomainMemory       # noqa: E402

_PAGE = "<html><body>" + ("контент " * 200) + "</body></html>"


def _mem() -> DomainMemory:
    return DomainMemory(path=Path(_TMP) / f"mem_{id(object())}.json")


def test_default_order_is_cheap_first():
    """Без статистики порядок — от дешёвого к сильному: браузер не платится зря."""
    order = ladder_for("new.test", list(DEFAULT_LADDER), _mem())
    assert order[0] == "requests"
    assert order[-1] == "farm"


def test_stats_demote_the_failing_rung():
    """Ступень, которая для домена стабильно не работает, уезжает ВНИЗ — это и есть
    «лестница по целесообразности, а не по силе». Непробованные ступени при этом остаются
    выше проверенно-дорогой фермы: им положена одна дешёвая проба."""
    mem = _mem()
    for _ in range(4):
        mem.record("spa.test", "requests", ok=False, elapsed_s=0.5)
        mem.record("spa.test", "farm", ok=True, elapsed_s=7.0)
    order = ladder_for("spa.test", list(DEFAULT_LADDER), mem)
    assert order[-1] == "requests", f"провальная ступень должна быть последней, получил {order}"
    assert order.index("farm") < order.index("requests")
    assert order[0] == "curl_cffi", "нетронутая дешёвая ступень получает пробу первой"


def test_faster_rung_wins_at_equal_success():
    """При равном успехе выигрывает более быстрая ступень."""
    mem = _mem()
    for _ in range(3):
        mem.record("fast.test", "requests", ok=True, elapsed_s=0.4)
        mem.record("fast.test", "curl_cffi", ok=True, elapsed_s=3.0)
    order = ladder_for("fast.test", ["curl_cffi", "requests"], mem)
    assert order[0] == "requests"


def test_interstitial_is_not_success():
    """Заставка антибота с авто-редиректом — это ещё не контент: HTTP-ступень обязана
    признать неудачу и пустить лестницу дальше, к браузеру."""
    res = FetchResult("<html>" + "x" * 6000 + "<script src='/__qrator/qauth.js'></script></html>",
                      200, "https://q.test/", "requests", ok=False)
    ok, signals = core._is_success(res, FetchOptions())
    assert ok is False
    assert any("заставка" in s for s in signals)


def test_farm_down_does_not_blacklist_domain(monkeypatch=None):
    """Ферма не поднята — виноват не сайт. Домен НЕ помечается «глухим», иначе после
    запуска фермы он был бы молча пропущен."""
    mem = _mem()
    calls = []

    def fake_run(name, url, opts, log):
        calls.append(name)
        if name == "farm":
            return FetchResult(None, None, url, "farm", ok=False, meta={"farm_down": True},
                               error="ферма не поднята, автоподъём выключен")
        return FetchResult(None, 503, url, name, ok=False, meta={}, error="блок")

    orig = core._run_strategy
    core._run_strategy = fake_run
    try:
        res = fetch("https://hard.test/x", FetchOptions(memory=mem))
    finally:
        core._run_strategy = orig

    assert res.ok is False
    assert res.meta.get("farm_down") is True
    assert mem.is_blocked("hard.test") is False, "домен не должен считаться глухим"
    assert "farm" in calls


def test_untried_cheap_rung_gets_one_probe():
    """Домен, впервые открытый браузером, не должен навсегда остаться дорогим: непробованную
    дешёвую ступень пробуем один раз, а дальше решает статистика."""
    mem = _mem()
    mem.record("browsed.test", "farm", ok=True, elapsed_s=3.0)     # так пишет о себе ферма
    calls = []

    def fake_run(name, url, opts, log):
        calls.append(name)
        if name == "requests":
            return FetchResult(_PAGE, 200, url, name, ok=False, meta={})
        return FetchResult(None, None, url, name, ok=False, meta={}, error="не должно дойти")

    orig = core._run_strategy
    core._run_strategy = fake_run
    try:
        res = fetch("https://browsed.test/x", FetchOptions(memory=mem))
    finally:
        core._run_strategy = orig

    assert calls[0] == "requests", f"дешёвая ступень должна получить попытку, а не {calls}"
    assert res.ok is True and res.strategy == "requests"


def test_success_stops_the_ladder():
    """Первая же сработавшая ступень останавливает перебор и запоминается."""
    mem = _mem()
    calls = []

    def fake_run(name, url, opts, log):
        calls.append(name)
        return FetchResult(_PAGE, 200, url, name, ok=False, meta={})

    orig = core._run_strategy
    core._run_strategy = fake_run
    try:
        res = fetch("https://easy.test/x", FetchOptions(memory=mem))
    finally:
        core._run_strategy = orig

    assert res.ok is True and res.strategy == "requests"
    assert calls == ["requests"], f"лишние ступени: {calls}"
    assert mem.get("easy.test") == "requests"


if __name__ == "__main__":
    test_default_order_is_cheap_first()
    test_stats_demote_the_failing_rung()
    test_faster_rung_wins_at_equal_success()
    test_interstitial_is_not_success()
    test_farm_down_does_not_blacklist_domain()
    test_untried_cheap_rung_gets_one_probe()
    test_success_stops_the_ladder()
    print("OK: лестница — порядок по статистике, заставка не успех, ферма-down не чернит домен.")
