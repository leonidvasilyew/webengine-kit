"""Оффлайн-тесты лестницы fetch() и валидатора (Этап 2). Сеть/браузер не трогаем:
подменяем core._run_strategy на канонные FetchResult и проверяем поведение валидатора.

Запуск: python -m pytest tests/test_fetcher.py -q   ИЛИ   python tests/test_fetcher.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tempfile  # noqa: E402

import webengine.fetcher.core as core  # noqa: E402
from webengine.fetcher.core import FetchOptions, FetchResult, fetch  # noqa: E402
from webengine.fetcher.memory import DomainMemory, domain_of  # noqa: E402


# --- заглушки внедряемых зависимостей ---------------------------------------

class FakeLog:
    def event(self, *a, **k):
        pass

    def artifact(self, name, data, **k):
        return f"mem://{name}"


class FakeMem:
    def get(self, domain):
        return None

    def record(self, domain, strategy, *, ok, elapsed_s=None):
        pass

    def stats(self, domain):
        return {}


class V:
    """Утиный «вердикт»: фетчер смотрит только на .ok и .reason."""
    def __init__(self, ok, reason="ok"):
        self.ok = ok
        self.reason = reason


class CountingValidate:
    def __init__(self, verdict):
        self.verdict = verdict
        self.calls = []

    def __call__(self, html, final_url):
        self.calls.append(final_url)
        return self.verdict


# страница-«блок»: detect() матчит ВИДИМУЮ фразу челленджа, тело большое, статус 200 -> серая зона
BLOCK = "<html>" + "x" * 3000 + " подтвердите, что вы не робот " + "</html>"
# чистая страница выдачи: detect() не матчит -> успех без валидатора
CLEAN = "<html>" + "y" * 3000 + " product list price </html>"

URL = "https://shop.example/search?q=lego"


# сигнатура «капчи» для тестового домена (детект теперь судит контент ТОЛЬКО по сигнатуре)
CAPTCHA_SIG = ["подтвердите, что вы не робот"]


def _opts(**kw):
    kw.setdefault("ladder", ["requests", "selenium"])
    kw.setdefault("captcha_patterns", CAPTCHA_SIG)
    return FetchOptions(log=FakeLog(), memory=FakeMem(), use_memory=False,
                        captcha_pause=False, **kw)


def _patch_strategies(pages: dict):
    """Подменить _run_strategy канонными ответами; вернуть (restore, calls)."""
    calls = []

    def fake_run(name, url, opts, log):
        calls.append(name)
        html, status = pages.get(name, (None, None))
        return FetchResult(html, status, url, name, ok=False)

    orig = core._run_strategy
    core._run_strategy = fake_run
    return orig, calls


# --- тесты ------------------------------------------------------------------

def test_validate_none_keeps_old_behavior():
    """validate=None -> поведение прежнее: блок на всех стратегиях -> ok=False, полная эскалация."""
    orig, calls = _patch_strategies({"requests": (BLOCK, 200), "selenium": (BLOCK, 200)})
    try:
        res = fetch(URL, _opts(validate=None))
    finally:
        core._run_strategy = orig
    assert res.ok is False
    assert calls == ["requests", "selenium"]   # дошёл до конца лестницы


def test_validate_ok_stops_at_first_strategy():
    """detect=блок, но validate=ok -> принимаем 1-ю страницу, лестница не эскалирует."""
    validate = CountingValidate(V(True, "ok"))
    orig, calls = _patch_strategies({"requests": (BLOCK, 200), "selenium": (CLEAN, 200)})
    try:
        res = fetch(URL, _opts(validate=validate))
    finally:
        core._run_strategy = orig
    assert res.ok is True
    assert res.strategy == "requests"
    assert res.html == BLOCK
    assert calls == ["requests"]               # selenium НЕ запускался (ноль браузеров)
    assert len(validate.calls) == 1


def test_validate_captcha_escalates():
    """validate=captcha на 1-й -> эскалируем; 2-я стратегия отдаёт чистую страницу -> ok."""
    validate = CountingValidate(V(False, "captcha"))
    orig, calls = _patch_strategies({"requests": (BLOCK, 200), "selenium": (CLEAN, 200)})
    try:
        res = fetch(URL, _opts(validate=validate))
    finally:
        core._run_strategy = orig
    assert res.ok is True
    assert res.strategy == "selenium"
    assert calls == ["requests", "selenium"]
    assert len(validate.calls) == 1            # на чистой selenium валидатор не звался


def test_hard_block_not_validated():
    """Однозначный блок (HTTP 403) -> validate НЕ зовём, доверяем detect()."""
    validate = CountingValidate(V(True, "ok"))   # сказал бы ok, но звать не должны
    orig, calls = _patch_strategies({"requests": ("<html>403</html>", 403),
                                     "selenium": (CLEAN, 200)})
    try:
        res = fetch(URL, _opts(validate=validate))
    finally:
        core._run_strategy = orig
    assert res.ok is True
    assert res.strategy == "selenium"
    assert validate.calls == []                # 403 — не серая зона, judge не дёргался


def test_validate_error_does_not_crash():
    """Сбой валидатора -> не роняем фетч: считаем «не подтвердил», эскалируем дальше."""
    def boom(html, final_url):
        raise RuntimeError("judge недоступен")
    orig, calls = _patch_strategies({"requests": (BLOCK, 200), "selenium": (CLEAN, 200)})
    try:
        res = fetch(URL, _opts(validate=boom))
    finally:
        core._run_strategy = orig
    assert res.ok is True
    assert res.strategy == "selenium"


def test_hard_blocked_domain_skipped_next_time():
    """Вся лестница не отдала контент -> домен помечен «глухим» -> следующий fetch
    пропускается без запуска стратегий (экономим лестницу и judge-вызовы)."""
    mem = DomainMemory(path=Path(tempfile.mkdtemp()) / "mem.json")
    dom = domain_of(URL)
    orig, calls = _patch_strategies({"requests": (BLOCK, 200), "selenium": (BLOCK, 200)})
    try:
        opts = FetchOptions(log=FakeLog(), memory=mem, use_memory=True,
                            captcha_pause=False, ladder=["requests", "selenium"],
                            captcha_patterns=CAPTCHA_SIG)
        r1 = fetch(URL, opts)
        assert r1.ok is False
        assert mem.is_blocked(dom) is True
        n = len(calls)                              # сколько стратегий запускалось

        r2 = fetch(URL, opts)                       # второй раз — должен пропустить
        assert r2.ok is False and r2.strategy == "skipped"
        assert len(calls) == n                      # НИ одной новой стратегии не гоняли
    finally:
        core._run_strategy = orig


def test_success_clears_block():
    """Успех снимает «глухую» метку (домен снова в работе)."""
    mem = DomainMemory(path=Path(tempfile.mkdtemp()) / "mem.json")
    dom = domain_of(URL)
    mem.mark_blocked(dom)
    assert mem.is_blocked(dom) is True
    mem.record(dom, "selenium", ok=True)
    assert mem.is_blocked(dom) is False


if __name__ == "__main__":
    test_validate_none_keeps_old_behavior()
    test_validate_ok_stops_at_first_strategy()
    test_validate_captcha_escalates()
    test_hard_block_not_validated()
    test_validate_error_does_not_crash()
    test_hard_blocked_domain_skipped_next_time()
    test_success_clears_block()
    print("OK: fetcher - validate gate + hard-block skip.")
