"""Автоподъём фермы и право её гасить.

Браузер здесь не запускаем: проверяем РЕШЕНИЯ (поднимать ли, ждать ли, гасить ли) —
подменяя проверку живости и сам запуск заглушками.

Запуск: python tests/test_autostart.py   ИЛИ   python -m pytest tests/test_autostart.py -q
"""

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = tempfile.mkdtemp(prefix="webengine-test-")
os.environ["WEBENGINE_HOME"] = _TMP

from webengine import farm  # noqa: E402


def _patch(alive_seq, spawned):
    """alive_seq — что отвечает ping по очереди; spawned — куда пишем факт запуска."""
    calls = {"n": 0}

    def fake_alive(port=farm.DEFAULT_PORT, *, timeout=2.0):
        i = min(calls["n"], len(alive_seq) - 1)
        calls["n"] += 1
        return alive_seq[i]

    class FakePopen:
        def __init__(self, cmd, **kw):
            spawned.append((cmd, kw))

    farm.is_alive = fake_alive
    import subprocess
    subprocess.Popen = FakePopen
    return calls


def test_alive_farm_is_not_touched():
    """Живую ферму трогать нельзя — ни поднимать вторую, ни ждать."""
    spawned = []
    _patch([True], spawned)
    res = farm.ensure_running(farm.DEFAULT_PORT)
    assert res == {"ok": True, "started": False, "port": farm.DEFAULT_PORT}
    assert spawned == [], "второй демон запускать нельзя"


def test_dead_farm_is_started_detached():
    """Мёртвая — поднимается сама, ОТВЯЗАННО от вызвавшего процесса: короткий вызов агента
    не должен утащить демон за собой в могилу."""
    spawned = []
    _patch([False, True], spawned)      # сперва мертва, после запуска — жива
    res = farm.ensure_running(farm.DEFAULT_PORT, wait_s=5)
    assert res["ok"] is True and res["started"] is True
    assert len(spawned) == 1
    cmd, kw = spawned[0]
    assert "serve" in cmd and "--autostarted" in cmd, "пометка «подняли не руками» обязательна"
    detached = kw.get("start_new_session") or kw.get("creationflags")
    assert detached, "демон обязан быть отвязан от родителя"


def test_autostart_can_be_disabled():
    """На сервере окно показать негде — автоподъём выключается, и это НЕ молчаливый провал:
    наружу уходит подсказка, что делать."""
    spawned = []
    _patch([False], spawned)
    res = farm.ensure_running(farm.DEFAULT_PORT, autostart=False)
    assert res["ok"] is False and spawned == []
    assert "farm serve" in res["hint"]


def test_lock_records_who_started_the_farm():
    """Лок помнит, кто хозяин фермы: от этого зависит право её выключать."""
    farm._write_lock(9999, autostarted=True)
    assert farm._read_lock()["autostarted"] is True
    assert farm._read_lock_port() == 9999

    farm._write_lock(9999, autostarted=False)
    assert farm._read_lock()["autostarted"] is False


def test_old_lock_format_still_readable():
    """Лок от прошлой версии (просто число) не должен ломать чтение."""
    farm._profile_lock_path().write_text("8787", encoding="utf-8")
    assert farm._read_lock_port() == 8787
    assert farm._read_lock().get("autostarted") is None, "про хозяина ничего не известно"


def test_manual_farm_is_not_stopped_automatically():
    """Ферму, поднятую человеком, инструмент не гасит — даже если попросили «останови, если
    поднимал сам»."""
    farm._write_lock(8787, autostarted=False)
    rc = farm.main(["stop", "--if-autostarted"])
    assert rc == 0
    assert json.loads(_last_stdout())["stopped"] is False


_OUT: list = []


def _last_stdout() -> str:
    return _OUT[-1]


if __name__ == "__main__":
    import io
    import contextlib

    test_alive_farm_is_not_touched()
    test_dead_farm_is_started_detached()
    test_autostart_can_be_disabled()
    test_lock_records_who_started_the_farm()
    test_old_lock_format_still_readable()

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        farm._write_lock(8787, autostarted=False)
        rc = farm.main(["stop", "--if-autostarted"])
    assert rc == 0 and json.loads(buf.getvalue().strip())["stopped"] is False

    print("OK: автоподъём — живую не трогаем, мёртвую поднимаем отвязанно, чужую не гасим.")
