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

    async def fake_open(domain, url, **kw):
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


def test_prio_visit_opens_tab_over_limit():
    """Заход человека (prio) при выбранном лимите не ждёт обход: открывает вкладку сверх лимита
    (не больше PRIO_EXTRA_TABS); обычный заход по-прежнему ждёт."""
    from webengine import farm as farm_mod

    async def run():
        farm, counter = make_farm(limit=1)
        await farm._acquire_visit_tab("d.ru", "u1")                   # обход держит единственную вкладку
        plain = asyncio.create_task(farm._acquire_visit_tab("d.ru", "u2"))
        await asyncio.sleep(0.05)
        assert not plain.done()                                       # обычный ждёт
        for i in range(farm_mod.PRIO_EXTRA_TABS):
            _, fresh = await asyncio.wait_for(farm._acquire_visit_tab("d.ru", f"p{i}", prio=True), 1)
            assert fresh                                              # человек открыл свою вкладку сразу
        assert counter["n"] == 1 + farm_mod.PRIO_EXTRA_TABS and not plain.done()
        over = asyncio.create_task(farm._acquire_visit_tab("d.ru", "px", prio=True))
        await asyncio.sleep(0.05)
        assert not over.done()                                        # сверх PRIO_EXTRA_TABS — ждёт
        over.cancel()
        plain.cancel()
    asyncio.run(run())


def test_domain_cap_evicts_lru_noncore_and_spares_core(monkeypatch):
    monkeypatch.setattr("webengine.farm.CORE_DOMAINS", frozenset(["dns-shop.ru"]))
    """Потолок считает только неосновные домены и закрывает самый давний свободный; основные не трогает.
    Регресс 24.10.2026: пул открываемого домена создавался раньше проверки, потолок не срабатывал никогда."""
    from webengine import farm as farm_mod

    async def run():
        farm_mod.MAX_DOMAINS = 2          # восстанавливается ниже
        farm, _ = make_farm(limit=1)

        class T(FakeTab):
            async def close(self):
                pass
        async def fake_open(domain, url, **kw):
            return T(domain)
        farm._open_tab = fake_open
        tabs = {}
        for d in ("dns-shop.ru", "a.ru", "b.ru", "c.ru"):
            t, _ = await farm._acquire_visit_tab(d, "u")
            await farm._release_tab(d, t)
            tabs[d] = t
            await asyncio.sleep(0.01)
        assert "dns-shop.ru" in farm._pools                          # основной не закрыт
        assert "a.ru" not in farm._pools                              # самый давний неосновной вытеснен
        assert set(farm._noncore_open()) == {"b.ru", "c.ru"}
        # занятый домен не вытесняют, даже если он самый старый
        farm._pools["b.ru"].busy.add(id(tabs["b.ru"]))
        t, _ = await farm._acquire_visit_tab("d.ru", "u")
        assert "b.ru" in farm._pools and "c.ru" not in farm._pools
    old = farm_mod.MAX_DOMAINS
    try:
        asyncio.run(run())
    finally:
        farm_mod.MAX_DOMAINS = old


def test_noncore_idle_reaped_core_kept(monkeypatch):
    monkeypatch.setattr("webengine.farm.CORE_DOMAINS", frozenset(["ozon.ru"]))
    """Простаивающий неосновной домен закрывается целиком, основной и занятый остаются."""
    import time

    async def run():
        farm, _ = make_farm(limit=1)

        class T(FakeTab):
            async def close(self):
                pass
        async def fake_open(domain, url, **kw):
            return T(domain)
        farm._open_tab = fake_open
        held = None
        for d in ("ozon.ru", "x1.ru", "x2.ru"):
            t, _ = await farm._acquire_visit_tab(d, "u")
            if d == "x2.ru":
                held = t                                              # x2 занят — не освобождаем
            else:
                await farm._release_tab(d, t)
        for p in farm._pools.values():
            p.last_used = time.monotonic() - 1000
        assert await farm._reap_noncore_idle(0) == []                 # 0 — выключено
        assert await farm._reap_noncore_idle(600) == ["x1.ru"]
        assert set(farm._pools) == {"ozon.ru", "x2.ru"} and held is not None
    asyncio.run(run())


def test_send_refuses_live_farm_under_pytest():
    """Под pytest `send` на порт живой фермы не идёт: тесты не должны открывать в ней вкладки."""
    from webengine import farm as farm_mod
    try:
        farm_mod.send({"op": "ping"})
    except ConnectionRefusedError:
        return
    raise AssertionError("send дошёл до живой фермы")


if __name__ == "__main__":
    test_prio_visit_opens_tab_over_limit()
    test_limit_and_queue()
    test_primary_preferred_when_free()
    test_dead_tab_removed_and_primary_reassigned()
    test_interactive_waits_for_specific_tab()
    test_domains_independent()
    print("OK: farm tab pool - limit, queue, primary, dead, per-domain independence.")


def test_eval_async_never_returns_foreign_objects():
    """nodriver отдаёт ExceptionDetails/RemoteObject вместо значения: ферма превращала их в None
    («eval_async: None» в журнале Site). Теперь — строка eval-err с причиной."""
    class _Exc:
        description = "TypeError: Failed to fetch"

    class _Details:
        text = "Uncaught (in promise)"
        exception = _Exc()

    class _Tab:
        def __init__(self, res):
            self.res = res

        async def evaluate(self, *a, **k):
            return self.res

    farm = Farm(browser=object(), headless=True)
    run = asyncio.new_event_loop().run_until_complete
    assert run(farm._eval_async(_Tab("200|{}"), "return 1", 5)) == "200|{}"
    assert run(farm._eval_async(_Tab(_Details()), "return 1", 5)) == "eval-err:TypeError: Failed to fetch"
    assert run(farm._eval_async(_Tab(object()), "return 1", 5)).startswith("eval-err:")
