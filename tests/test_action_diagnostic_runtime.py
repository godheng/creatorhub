import asyncio
import json
import threading

import pytest

from app import main, licensing
from app.browser import BrowserManager
from app.config import Config
from app.engine.monitor import MonitorEngine
from app.risk import OperationKind


@pytest.mark.asyncio
async def test_sampler_identifies_slot_wait_and_lock_holder_without_locals(monkeypatch, tmp_path):
    monkeypatch.setattr(licensing, "is_active", lambda: True)
    cfg = Config()
    cfg.risk_control.enabled = False
    browser = BrowserManager(default_ua="", profiles_root=str(tmp_path))
    engine = MonitorEngine(cfg, browser)
    engine._active_sem = asyncio.Semaphore(0)
    hold = asyncio.Event()

    async def operation():
        private_text = "secret-message-local-do-not-export"
        async with engine._operation_guard(None, OperationKind.DM):
            await hold.wait()
        assert private_text

    task = asyncio.create_task(operation())
    engine._action_worker_task = task
    try:
        await asyncio.sleep(0)
        engine._capture_action_diagnostics()
        snapshot = engine.action_diagnostic_snapshot()
        assert snapshot["operations"][0]["stage"] == "waiting_for_active_slot"
        assert snapshot["active_slot_waiters"] == 1
        assert snapshot["worker"]["await_chain"]
        assert "secret-message-local" not in json.dumps(snapshot)
        engine._active_sem.release()
        await asyncio.sleep(0)
        engine._capture_action_diagnostics()
        assert engine.action_diagnostic_snapshot()["operations"][0]["stage"] == "holding_account_lock"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert not engine._operation_observations


@pytest.mark.asyncio
async def test_sampler_saves_and_rotates_previous_session(tmp_path, monkeypatch):
    monkeypatch.delenv("CREATORHUB_DESKTOP_HOME", raising=False)
    monkeypatch.delenv("CREATORHUB_LOG_DIR", raising=False)
    cfg = Config()
    cfg.logging.dir = str(tmp_path)
    browser = BrowserManager(default_ua="", profiles_root=str(tmp_path / "profiles"))
    engine = MonitorEngine(cfg, browser)
    old = {"captured_at": "previous-session", "available": True}
    (tmp_path / "dm-runtime-current.json").write_text(json.dumps(old))
    engine._running = True
    task = asyncio.create_task(engine._action_diagnostic_loop())
    try:
        async def saved():
            while True:
                path = tmp_path / "dm-runtime-current.json"
                if path.exists() and json.loads(path.read_text()).get("captured_at") != "previous-session":
                    return
                await asyncio.sleep(0.01)
        await asyncio.wait_for(saved(), 2)
        assert json.loads((tmp_path / "dm-runtime-previous.json").read_text()) == old
        assert json.loads((tmp_path / "dm-runtime-current.json").read_text())["available"]
    finally:
        engine._running = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_wait_observations_are_bounded_and_stage_age_is_preserved(tmp_path):
    engine = MonitorEngine(Config(), BrowserManager(default_ua="", profiles_root=str(tmp_path)))
    engine._observe_action(1, "account_busy", 4)
    since = engine._action_observations[1]["since"]
    engine._observe_action(1, "account_busy", 4)
    assert engine._action_observations[1]["since"] == since
    for task_id in range(2, 220):
        engine._observe_action(task_id, "waiting_for_minimum_gap", 4)
    assert len(engine._action_observations) == 200
    assert 1 not in engine._action_observations


@pytest.mark.asyncio
async def test_sampler_cancellation_finishes_owned_write(monkeypatch, tmp_path):
    from app.engine import action_diagnostics
    entered, release = threading.Event(), threading.Event()
    original = action_diagnostics._save_snapshot

    def slow_write(directory, snapshot):
        entered.set()
        assert release.wait(3)
        original(directory, snapshot)

    monkeypatch.setattr(action_diagnostics, "_save_snapshot", slow_write)
    monkeypatch.delenv("CREATORHUB_DESKTOP_HOME", raising=False)
    monkeypatch.delenv("CREATORHUB_LOG_DIR", raising=False)
    cfg = Config()
    cfg.logging.dir = str(tmp_path)
    engine = MonitorEngine(cfg, BrowserManager(default_ua="", profiles_root=str(tmp_path)))
    engine._running = True
    task = asyncio.create_task(engine._action_diagnostic_loop())
    try:
        async def writing():
            while not entered.is_set():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(writing(), 2)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert (tmp_path / "dm-runtime-current.json").is_file()
