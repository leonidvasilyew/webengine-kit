"""ensure_running: зависший демон (порт занят, ping молчит) даёт причину, а не слепое ожидание;
журнал автоподъёма и метка времени в строках демона. Живую ферму не трогаем — свой порт и профиль."""
import socket
import subprocess

import pytest

from webengine import farm as F


@pytest.fixture
def silent_listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)                       # принимает соединение, но не отвечает — как зависший демон
    yield s.getsockname()[1]
    s.close()


def test_hung_daemon_gives_reason_without_spawning(monkeypatch, tmp_path, silent_listener):
    monkeypatch.setenv("WEBENGINE_FETCHER_PROFILES", str(tmp_path))
    monkeypatch.setattr(F, "HUNG_PING_WAIT", 0.1)
    monkeypatch.setattr(F, "_auto_log_path", lambda: tmp_path / "farm-auto.log")
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(F, "is_alive", lambda port=0, **k: False)
    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a))
    r = F.ensure_running(silent_listener, autostart=True, wait_s=1.0)
    assert not r["ok"] and r["hung"] is True
    assert f"порт {silent_listener} занят" in r["error"] and "ping молчит" in r["error"]
    assert spawned == []                                   # serve не запускали
    assert "автоподъём отказан" in (tmp_path / "farm-auto.log").read_text(encoding="utf-8")
    assert (tmp_path / "_farm.silent").exists()            # метка начала молчания


def test_slow_daemon_answering_within_wait_is_ok(monkeypatch, tmp_path, silent_listener):
    monkeypatch.setenv("WEBENGINE_FETCHER_PROFILES", str(tmp_path))
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    answers = iter([False, False, True])
    monkeypatch.setattr(F, "is_alive", lambda port=0, **k: next(answers))
    r = F.ensure_running(silent_listener, autostart=True, wait_s=30.0)
    assert r["ok"] and r.get("was_slow")


def test_auto_log_rotates_by_size(monkeypatch, tmp_path):
    log = tmp_path / "farm-auto.log"
    monkeypatch.setattr(F, "_auto_log_path", lambda: log)
    monkeypatch.setattr(F, "AUTO_LOG_MAX", 10)
    log.write_bytes(b"x" * 50)
    f = F._open_auto_log()
    f.close()
    assert (tmp_path / "farm-auto.log.1").read_bytes() == b"x" * 50
    assert log.read_bytes() == b""


def test_stamped_stream_prefixes_each_line():
    import io
    buf = io.StringIO()
    st = F._Stamped(buf)
    st.write("a\nb")
    st.write("c\n")
    lines = buf.getvalue().splitlines()
    assert len(lines) == 2 and lines[0].endswith(" a") and lines[1].endswith(" bc")
    assert lines[0][4] == "-" and lines[1][4] == "-"
