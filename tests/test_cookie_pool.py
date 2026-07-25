"""Общий пул кук: хранение, обмен между ступенями и УПРАВЛЕНИЕ (то, ради чего он общий).

Браузер не трогаем — пул это просто JSON на диске, поэтому всё проверяется оффлайн.
Состояние уводим во временную папку через WEBENGINE_HOME: тест не должен трогать реальные
логины пользователя.

Запуск: python tests/test_cookie_pool.py   ИЛИ   python -m pytest tests/test_cookie_pool.py -q
"""

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = tempfile.mkdtemp(prefix="webengine-test-")
os.environ["WEBENGINE_HOME"] = _TMP

from webengine.fetcher import cookies  # noqa: E402


def _cdp_cookie(name, value, **kw):
    """Кука в стиле nodriver/CDP — ферма отдаёт именно такие."""
    c = {"name": name, "value": value, "domain": ".shop.test", "path": "/",
         "http_only": True, "secure": True}
    c.update(kw)
    return c


def test_roundtrip_cdp_to_http():
    """Ферма сохранила куки в CDP-стиле → HTTP-ступень получает простой {name: value}."""
    n = cookies.save_list("shop.test", [
        _cdp_cookie("sid", "abc123", expires=time.time() + 3600),
        _cdp_cookie("theme", "dark"),                      # сессионная (без expires)
    ])
    assert n == 2
    jar = cookies.load_jar("shop.test")
    assert jar == {"sid": "abc123", "theme": "dark"}

    full = cookies.load_full("shop.test")
    sid = next(c for c in full if c["name"] == "sid")
    assert sid["httpOnly"] is True and sid["secure"] is True     # CDP http_only → httpOnly
    assert isinstance(sid["expiry"], int)                        # expires(float) → expiry(int)
    assert "expiry" not in next(c for c in full if c["name"] == "theme")


def test_mask_hides_value():
    """Значение куки — это доступ к аккаунту: в отчёты оно попадает замаскированным."""
    assert cookies.mask("supersecretvalue") == "sup…(16 симв.)"
    rows = cookies.describe("shop.test")
    assert all("…" in str(r["value"]) for r in rows), "значения не должны светиться по умолчанию"
    revealed = cookies.describe("shop.test", reveal=True)
    assert any(r["value"] == "abc123" for r in revealed), "по явному запросу — показываем"


def test_summary_counts():
    cookies.save_list("expired.test", [
        _cdp_cookie("old", "x", expires=time.time() - 10),
        _cdp_cookie("live", "y", expires=time.time() + 600),
    ])
    by_domain = {r["domain"]: r for r in cookies.summary()}
    assert by_domain["shop.test"]["cookies"] == 2
    assert by_domain["shop.test"]["session"] == 1
    assert by_domain["expired.test"]["expired"] == 1


def test_remove_selected_keeps_the_rest():
    """Ключевая причина, зачем пулом вообще управлять: выкинуть ОДНУ мешающую куку,
    не сбрасывая логин."""
    res = cookies.remove("shop.test", ["theme"])
    assert res["removed"] == 1 and res["left"] == 1
    assert cookies.load_jar("shop.test") == {"sid": "abc123"}, "логин обязан остаться"

    miss = cookies.remove("shop.test", ["нет-такой"])
    assert miss["removed"] == 0 and miss["not_found"] == ["нет-такой"]


def test_prune_drops_only_expired():
    rep = {r["domain"]: r for r in cookies.prune()}
    assert rep["expired.test"]["dropped"] == 1
    assert rep["expired.test"]["left"] == 1
    assert "live" in cookies.load_jar("expired.test")
    assert rep["shop.test"]["dropped"] == 0, "сессионные и живые куки не трогаем"


def test_local_storage_side_channel():
    """У части сайтов сессия живёт не только в куках."""
    assert cookies.save_local_storage("shop.test", {"token": "t1"}) == 1
    assert cookies.load_local_storage("shop.test") == {"token": "t1"}
    cookies.remove("shop.test")                     # весь домен целиком
    assert cookies.load_jar("shop.test") == {}
    assert cookies.load_local_storage("shop.test") == {}, "localStorage уходит вместе с доменом"


def test_clear_all():
    assert cookies.clear_all() >= 1
    assert cookies.domains() == []


if __name__ == "__main__":
    test_roundtrip_cdp_to_http()
    test_mask_hides_value()
    test_summary_counts()
    test_remove_selected_keeps_the_rest()
    test_prune_drops_only_expired()
    test_local_storage_side_channel()
    test_clear_all()
    print("OK: пул кук — обмен между ступенями, маскировка, выборочное удаление, prune.")
