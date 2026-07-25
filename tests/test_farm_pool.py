"""Оффлайн-тесты пула вкладок фермы (_TabPool + acquire/release) — браузер не трогаем:
_open_tab подменён заглушкой. Проверяем лимит, очередь, приоритет основной вкладки,
смерть вкладки и переназначение основной.

Запуск: python -m pytest tests/test_farm_pool.py -q   ИЛИ   python tests/test_farm_pool.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from webengine.farm import Farm  # noqa: E402


class FakeTab:
    def __init__(self, n):
        self.n = n

    def __repr__(self):
        return f"Tab{self.n}"


def make_farm(limit=2):
    farm = Farm(browser=object(), headless=True)
    farm._tab_limit = lambda domain: limit          # без чтения sources/env
    counter = {"n": 0}

    async def fake_open(domain, url):
        counter["n"] += 1
        await asyncio.sleep(0.01)                   # создание «медленное» (вне лока)
        return FakeTab(counter["n"])

    farm._open_tab = fake_open
    return farm, counter


def test_limit_and_queue():
    """3 конкурентных acquire при лимите 2 → создаются 2 вкладки, третий ждёт release."""
    async def run():
        farm, counter = make_farm(limit=2)
        t1, f1 = await farm._acquire_visit_tab("d.ru", "u1")
        t2, f2 = await farm._acquire_visit_tab("d.ru", "u2")
        assert f1 and f2 and counter["n"] == 2
        waiter = asyncio.create_task(farm._acquire_visit_tab("d.ru", "u3"))
        await asyncio.sleep(0.05)
        assert not waiter.done()                    # лимит выбран — ждёт
        await farm._release_tab("d.ru", t1)
        t3, f3 = await asyncio.wait_for(waiter, 2)
        assert t3 is t1 and f3 is False             # получил освободившуюся, не новую
        assert counter["n"] == 2
        # основная вкладка — первая созданная
        assert farm.tabs["d.ru"] is t1
    asyncio.run(run())


def test_primary_preferred_when_free():
    """Свободная основная вкладка выдаётся раньше, чем создаётся новая."""
    async def run():
        farm, counter = make_farm(limit=3)
        t1, _ = await farm._acquire_visit_tab("d.ru", "u1")
        await farm._release_tab("d.ru", t1)
        t2, fresh = await farm._acquire_visit_tab("d.ru", "u2")
        assert t2 is t1 and fresh is False and counter["n"] == 1
    asyncio.run(run())


def test_dead_tab_removed_and_primary_reassigned():
    """Мёртвая основная выкидывается, основной становится следующая живая."""
    async def run():
        farm, _ = make_farm(limit=2)
        t1, _ = await farm._acquire_visit_tab("d.ru", "u1")
        t2, _ = await farm._acquire_visit_tab("d.ru", "u2")
        assert farm.tabs["d.ru"] is t1
        await farm._release_tab("d.ru", t1, dead=True)
        assert farm.tabs["d.ru"] is t2              # основная переназначена
        pool = farm._pool("d.ru")
        assert t1 not in pool.tabs and len(pool.tabs) == 1
        await farm._release_tab("d.ru", t2)
    asyncio.run(run())


def test_interactive_waits_for_specific_tab():
    """_acquire_tab ждёт именно СВОЮ вкладку, даже если другая свободна."""
    async def run():
        farm, _ = make_farm(limit=2)
        t1, _ = await farm._acquire_visit_tab("d.ru", "u1")   # основная, занята
        t2, _ = await farm._acquire_visit_tab("d.ru", "u2")
        await farm._release_tab("d.ru", t2)                   # вторая свободна
        waiter = asyncio.create_task(farm._acquire_tab("d.ru", t1))
        await asyncio.sleep(0.05)
        assert not waiter.done()                    # ждёт основную, свободная t2 не годится
        await farm._release_tab("d.ru", t1)
        await asyncio.wait_for(waiter, 2)
        pool = farm._pool("d.ru")
        assert id(t1) in pool.busy
    asyncio.run(run())


def test_domains_independent():
    """Пулы доменов независимы: лимит одного не блокирует другой."""
    async def run():
        farm, counter = make_farm(limit=1)
        ta, _ = await farm._acquire_visit_tab("a.ru", "u")
        tb, _ = await farm._acquire_visit_tab("b.ru", "u")    # не ждёт a.ru
        assert counter["n"] == 2 and farm.tabs["a.ru"] is ta and farm.tabs["b.ru"] is tb
    asyncio.run(run())


if __name__ == "__main__":
    test_limit_and_queue()
    test_primary_preferred_when_free()
    test_dead_tab_removed_and_primary_reassigned()
    test_interactive_waits_for_specific_tab()
    test_domains_independent()
    print("OK: farm tab pool - limit, queue, primary, dead, per-domain independence.")
