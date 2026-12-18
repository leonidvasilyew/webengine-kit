"""Самовосстановление зависшей фермы (31.10.2026): порт занят + ping молчит >10 мин подряд + демон
не занят работой -> убить и поднять заново. Живую ферму не трогаем: свой порт, свой профиль, pid подменён."""
import json
import os
import socket
import subprocess
import time

import pytest

from webengine import farm as F


@pytest.fixture
def silent_listener():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    yield s
    s.close()


def _samples(minutes, cpu_per_s, n=12, end_cpu=100.0):
    """Цепочка замеров за последние `minutes` мин; CPU демона растёт на cpu_per_s с на 1 с стены."""
    now = time.time()
    t0 = now - minutes * 60
    step = (minutes * 60) / n
    return [[t0 + i * step, end_cpu - cpu_per_s * (n - i) * step] for i in range(n)], t0


# ── вердикт ──────────────────────────────────────────────────────────────────
def test_verdict_idle_after_threshold_kills():
    s, t0 = _samples(11, 0.0)
    ok, why = F._heal_verdict({"since": t0, "samples": s}, 10)
    assert ok and "CPU 0.0%" in why


def test_verdict_before_threshold_waits():
    s, t0 = _samples(6, 0.0)
    assert F._heal_verdict({"since": t0, "samples": s}, 10)[0] is False


def test_verdict_one_sample_is_not_enough():
    t0 = time.time() - 11 * 60
    assert F._heal_verdict({"since": t0, "samples": [[t0, 1.0]]}, 10)[0] is False
    # молчит давно, но замеры только свежие (первый вызов после дыры) — тоже нет
    now = time.time()
    st = {"since": t0, "samples": [[now - 60, 1.0], [now - 30, 1.0], [now, 1.0]]}
    assert F._heal_verdict(st, 10)[0] is False


def test_verdict_busy_daemon_is_not_killed():
    s, t0 = _samples(11, 0.5)                     # полядра в среднем — работает под нагрузкой
    ok, why = F._heal_verdict({"since": t0, "samples": s}, 10)
    assert ok is False and "занят" in why


def test_verdict_busy_but_silent_three_thresholds_is_killed():
    s, t0 = _samples(31, 0.5, n=40)
    assert F._heal_verdict({"since": t0, "samples": s}, 10)[0] is True


def test_cpu_seconds_of_own_process_grows():
    a = F._proc_cpu_seconds(os.getpid())
    assert a is not None
    x = 0
    for i in range(3_000_000):
        x += i
    assert F._proc_cpu_seconds(os.getpid()) > a


def test_silence_note_resets_on_pid_change_and_gap(monkeypatch, tmp_path):
    monkeypatch.setenv("WEBENGINE_FETCHER_PROFILES", str(tmp_path))
    st = F._silence_note(111)
    assert st["pid"] == 111 and len(st["samples"]) == 1
    assert len(F._silence_note(111)["samples"]) == 1          # слишком рано для второго замера
    assert F._silence_note(222)["pid"] == 222                 # другой демон — цепочка заново
    p = F._silence_path()
    d = json.loads(p.read_text(encoding="utf-8"))
    d["samples"] = [[time.time() - F.SELFHEAL_STALE - 5, 1.0]]
    p.write_text(json.dumps(d), encoding="utf-8")
    assert len(F._silence_note(222)["samples"]) == 1          # дыра: цепочка разорвана
    assert time.time() - F._silence_note(222)["since"] < 5


# ── ensure_running ───────────────────────────────────────────────────────────
def _env(monkeypatch, tmp_path, listener, *, history_min, cpu_per_s):
    monkeypatch.setenv("WEBENGINE_FETCHER_PROFILES", str(tmp_path))
    monkeypatch.setattr(F, "_auto_log_path", lambda: tmp_path / "farm-auto.log")
    monkeypatch.setattr(F, "HUNG_PING_WAIT", 0.1)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    port = listener.getsockname()[1]
    monkeypatch.setattr(F, "_read_lock", lambda: {"port": port, "pid": os.getpid()})
    monkeypatch.setattr(F, "_pid_is_farm", lambda pid: True)
    s, t0 = _samples(history_min, cpu_per_s, end_cpu=F._proc_cpu_seconds(os.getpid()))
    # pid в файле = pid из лока, чтобы цепочка не сбросилась
    F._silence_path().write_text(json.dumps({"since": t0, "pid": os.getpid(), "samples": s}), encoding="utf-8")
    return port


def test_hung_idle_daemon_is_killed_and_restarted(monkeypatch, tmp_path, silent_listener):
    port = _env(monkeypatch, tmp_path, silent_listener, history_min=11, cpu_per_s=0.0)
    killed, spawned = [], []

    def fake_kill(pid):
        killed.append(pid)
        silent_listener.close()                               # порт освободился
        return True

    class P:
        pid = 4242
        def poll(self):
            return None

    monkeypatch.setattr(F, "_kill_hung_daemon", fake_kill)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a) or P())
    alive = {"v": False}
    monkeypatch.setattr(F, "is_alive", lambda port=0, **k: alive["v"])
    # демон «ответит» после того, как мы запустили serve
    orig = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (alive.__setitem__("v", True), spawned.append(a), P())[2])
    r = F.ensure_running(port, autostart=True, wait_s=5.0)
    assert r["ok"] and r["started"] and r["healed"] and r["killed_pid"] == os.getpid()
    assert killed == [os.getpid()] and len(spawned) == 1
    log = (tmp_path / "farm-auto.log").read_text(encoding="utf-8")
    assert "самовосстановление:" in log and f"PID {os.getpid()}" in log and "ферма жива" in log
    assert not F._silence_path().exists()                     # метка молчания снята


def test_busy_daemon_under_load_is_not_killed(monkeypatch, tmp_path, silent_listener):
    port = _env(monkeypatch, tmp_path, silent_listener, history_min=11, cpu_per_s=0.6)
    monkeypatch.setattr(F, "_kill_hung_daemon", lambda pid: pytest.fail("убит занятый демон"))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("запущен serve"))
    monkeypatch.setattr(F, "is_alive", lambda port=0, **k: False)
    r = F.ensure_running(port, autostart=True, wait_s=1.0)
    assert not r["ok"] and r["hung"] and "занят работой" in r["error"]


def test_selfheal_switch_off(monkeypatch, tmp_path, silent_listener):
    port = _env(monkeypatch, tmp_path, silent_listener, history_min=11, cpu_per_s=0.0)
    monkeypatch.setenv("WEBENGINE_FARM_SELFHEAL", "0")
    monkeypatch.setattr(F, "_kill_hung_daemon", lambda pid: pytest.fail("убит при выключателе"))
    monkeypatch.setattr(F, "is_alive", lambda port=0, **k: False)
    r = F.ensure_running(port, autostart=True, wait_s=1.0)
    assert not r["ok"] and r["hung"] and "SELFHEAL=0" in r["hint"]


def test_foreign_pid_in_lock_is_not_killed(monkeypatch, tmp_path, silent_listener):
    port = _env(monkeypatch, tmp_path, silent_listener, history_min=11, cpu_per_s=0.0)
    monkeypatch.setattr(F, "_pid_is_farm", lambda pid: False)
    monkeypatch.setattr(F, "_kill_hung_daemon", lambda pid: pytest.fail("убит чужой процесс"))
    monkeypatch.setattr(F, "is_alive", lambda port=0, **k: False)
    r = F.ensure_running(port, autostart=True, wait_s=1.0)
    assert not r["ok"] and "не демон фермы" in r["error"]
