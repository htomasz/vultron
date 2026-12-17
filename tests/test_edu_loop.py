"""Pętla cykli eduVULCAN (edu_loop.run): odrzucone logowanie i backoff.

Logowanie, HA i czekanie są atrapami; przerwa między cyklami (wait_for z
timeout=10) nie czeka naprawdę, tylko się liczy.
"""
import asyncio
import logging
from types import SimpleNamespace

import pytest

import edu_auth
import edu_loop

real_asyncio = asyncio


@pytest.fixture
def loop_env(v, monkeypatch):
    calls = {"auth": 0, "status": [], "waits": 0}

    async def anoop(*a, **k):
        return None

    async def status(ha, state, msg, last):
        calls["status"].append(state)

    async def fake_wait_for(aw, timeout):
        if timeout == 10:   # odliczanie przerwy między cyklami
            aw.close()
            calls["waits"] += 1
            await real_asyncio.sleep(0)
            raise real_asyncio.TimeoutError
        return await real_asyncio.wait_for(aw, timeout)

    monkeypatch.setattr(edu_loop, "asyncio", SimpleNamespace(
        wait_for=fake_wait_for, to_thread=real_asyncio.to_thread, TimeoutError=real_asyncio.TimeoutError))
    for name in ("restore_entities_from_cache", "check_and_restore", "_run_size_monitor",
                 "_run_retention_if_due"):
        monkeypatch.setattr(edu_loop, name, anoop)
    monkeypatch.setattr(edu_loop, "_publish_status", status)
    monkeypatch.setattr(edu_loop, "_try_reuse_cached_session", lambda: None)
    monkeypatch.setattr(edu_loop, "_test_mode", True)
    monkeypatch.setattr(edu_loop, "MOBILE_API", False)
    monkeypatch.setattr(edu_loop, "_cycle_wait", lambda mobile_ok: 60)
    return calls


def _rejecting_auth(calls, stop_event=None, stop_on=None):
    def auth():
        calls["auth"] += 1
        if stop_on and calls["auth"] == stop_on:
            stop_event.set()
        raise edu_auth.LoginRejected("odrzucone")
    return auth


def test_login_rejected_twice_stops_addon(v, monkeypatch, loop_env):
    monkeypatch.setattr(edu_loop, "IS_ADDON", True)
    monkeypatch.setattr(edu_loop, "run_diary_auth", _rejecting_auth(loop_env))
    stop = real_asyncio.Event()
    real_asyncio.run(real_asyncio.wait_for(edu_loop.run(stop), timeout=5))
    assert loop_env["auth"] == v.LOGIN_REJECTED_STOP_AFTER == 2
    assert loop_env["status"] == ["error", "authentication_error"]
    assert stop.is_set()


def test_login_rejected_twice_docker_waits_for_sigterm(v, monkeypatch, loop_env):
    monkeypatch.setattr(edu_loop, "IS_ADDON", False)
    monkeypatch.setattr(edu_loop, "run_diary_auth", _rejecting_auth(loop_env))

    async def scenario():
        stop = real_asyncio.Event()
        task = real_asyncio.create_task(edu_loop.run(stop))
        for _ in range(200):
            await real_asyncio.sleep(0.01)
            if "authentication_error" in loop_env["status"]:
                break
        await real_asyncio.sleep(0.1)
        assert not task.done()          # Docker: bez wyjścia z procesu (restart = kolejne złe hasło)
        stop.set()                      # SIGTERM / docker compose restart
        await real_asyncio.wait_for(task, timeout=2)

    real_asyncio.run(scenario())
    assert loop_env["auth"] == 2        # bez trzeciej próby


def test_failed_logins_back_off(v, monkeypatch, loop_env, caplog):
    monkeypatch.setattr(edu_loop, "IS_ADDON", True)
    stop = real_asyncio.Event()

    def auth():   # logowanie nieudane (nie odrzucone): bez zatrzymania, z backoffem
        loop_env["auth"] += 1
        if loop_env["auth"] == 3:
            stop.set()
        return None, None, None
    monkeypatch.setattr(edu_loop, "run_diary_auth", auth)
    with caplog.at_level(logging.WARNING, logger="Vultron"):
        real_asyncio.run(real_asyncio.wait_for(edu_loop.run(stop), timeout=5))
    assert loop_env["auth"] == 3
    # Cykl 1: 60 s = 6 odliczeń; cykl 2: 60 s + 1 krok backoffu (600 s) = 66.
    assert loop_env["waits"] == 6 + (60 + edu_loop.AUTH_BACKOFF_STEP_SECONDS) // 10
    assert "2 nieudanych logowań z rzędu - wydłużam przerwę o 10 min" in caplog.text
    assert loop_env["status"] == ["error", "error", "error"]


@pytest.mark.parametrize("marker, due", [
    ("2020-01-01T00:00:00+00:00", True),
    ("2020-01-01T00:00:00", True),          # bez strefy (ręcznie edytowany plik): wcześniej TypeError
    ("śmieci", True),
    ("2999-01-01T00:00:00+00:00", False),
])
def test_retention_due_never_raises(monkeypatch, tmp_path, marker, due):
    path = tmp_path / "marker"
    path.write_text(marker, encoding="utf-8")
    monkeypatch.setattr(edu_loop, "RETENTION_MARKER_PATH", str(path))
    assert edu_loop._retention_due() is due


def test_unexpected_cycle_error_does_not_stop_loop(v, monkeypatch, loop_env):
    # Nieoczekiwany wyjątek w cyklu (np. uszkodzony plik sesji) kończy tylko ten
    # cykl ze statusem error, a następny cykl startuje normalnie.
    stop = real_asyncio.Event()
    reuse_calls = []

    def reuse():
        reuse_calls.append(1)
        if len(reuse_calls) == 1:
            raise RuntimeError("uszkodzony plik")
        stop.set()   # drugi cykl doszedł do logowania: pętla żyje, kończymy
        return None

    monkeypatch.setattr(edu_loop, "_try_reuse_cached_session", reuse)
    monkeypatch.setattr(edu_loop, "run_diary_auth", lambda: (None, None, None))
    real_asyncio.run(real_asyncio.wait_for(edu_loop.run(stop), timeout=5))
    assert len(reuse_calls) == 2
    assert loop_env["status"][0] == "error"
