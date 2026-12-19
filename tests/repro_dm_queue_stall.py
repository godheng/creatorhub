"""Compare the committed scheduler with the patched scheduler, offline.

Run from the repository root: python tests/repro_dm_queue_stall.py
The 31-minute observation uses a virtual clock, not 31 wall-clock minutes.
"""
import asyncio
from datetime import datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
BASELINE_REVISION = "96b96d4fab8087fe75e00a30fcc1dd0aa295e1b7"
sys.path.insert(0, str(ROOT))

from app import db, licensing, runtime
from app.config import Config
from app.browser import douyin_dm_batch_sender
from app.engine import action_jobs, monitor
from app.models import AccountActionTask, DouyinAccount


async def scenario(engine_class, engine_module, version, fault):
    clock = SimpleNamespace(seconds=0)
    base = datetime(2026, 12, 6, 12)

    class VirtualDateTime(datetime):
        @classmethod
        def utcnow(cls):
            return base + timedelta(seconds=clock.seconds)

    real_sleep = asyncio.sleep

    async def virtual_sleep(seconds):
        deadline = clock.seconds + seconds
        while clock.seconds < deadline:
            await real_sleep(0)

    sent, events = [], []
    blocked = asyncio.Event()
    lock = asyncio.Lock()
    browser = Mock(lock_for=Mock(return_value=lock), finish_douyin_dm_batch=AsyncMock())
    cfg = Config()
    cfg.risk_control.enabled = False
    engine = engine_class(cfg, browser)
    engine.dm_automation.stop = AsyncMock()
    engine._native_write_environment_error = lambda *a, **kw: ""
    engine._prune_risk_events_if_due = Mock()
    engine._monitor_poll_seconds = lambda: 15
    for name in (
        "_collect_idle_browser_sessions", "_scan_comment_watches", "_scan_danmaku_watches",
        "_retry_failed", "_process_risk_recovery", "_check_accounts", "_check_work_health",
        "_process_xhs_dm_automation", "_process_publish", "_process_comment_rules",
        "_process_comment_tasks", "_process_collection_jobs",
    ):
        setattr(engine, name, AsyncMock())

    fault_calls = 0

    async def scan():
        nonlocal fault_calls
        if sent and fault != "healthy":
            fault_calls += 1
            if fault_calls == 1:
                events.append({"event": "scan_fault_injected", "type": fault, "at": clock.seconds})
            if fault == "blocked":
                await blocked.wait()
            else:
                raise RuntimeError("offline reproduction: scan failure after first send")

    engine._scan_once = scan
    queue_calls = []
    original_process = engine._process_action_tasks

    async def process():
        queue_calls.append(clock.seconds)
        await original_process()

    engine._process_action_tasks = process

    async def send(manager, identity, platform, target_uid, target_sec_uid, content, **kw):
        sent.append(target_sec_uid)
        events.append({"event": "simulated_platform_success", "recipient": target_sec_uid,
                       "at": clock.seconds})
        return True, ""

    virtual_time = SimpleNamespace(monotonic=lambda: clock.seconds,
                                   time=lambda: base.timestamp() + clock.seconds)
    with tempfile.TemporaryDirectory(prefix="dm-repro-") as temp, \
            patch.object(licensing, "is_active", return_value=True), \
            patch.object(runtime, "open_browsers", {}), \
            patch.object(action_jobs, "datetime", VirtualDateTime), \
            patch.object(engine_module, "datetime", VirtualDateTime), \
            patch.object(engine_module, "time", virtual_time), \
            patch.object(douyin_dm_batch_sender, "send_douyin_batch_dm", AsyncMock(side_effect=send)), \
            patch.object(asyncio, "sleep", virtual_sleep):
        db.init_db(str(Path(temp) / "isolated.db"))
        with db.get_session() as session:
            account = DouyinAccount(platform="douyin", status="active")
            session.add(account)
            session.commit()
            aid = account.id
            rows = [AccountActionTask(account_id=aid, action="send_dm", dm_batch_id=1,
                                      target_sec_uid=uid, content="offline fixture")
                    for uid in ("first", "second")]
            session.add_all(rows)
            session.commit()
            ids = [row.id for row in rows]
        engine.start()
        try:
            for _ in range(125):
                for _ in range(6):
                    await real_sleep(0)
                clock.seconds += 15
            with db.get_session() as session:
                states = [{"recipient": session.get(AccountActionTask, tid).target_sec_uid,
                           "status": session.get(AccountActionTask, tid).status,
                           "error": session.get(AccountActionTask, tid).error}
                          for tid in ids]
            result = {"version": version, "fault": fault,
                      "virtual_seconds": clock.seconds, "events": events,
                      "states": states, "send_calls": sent,
                      "queue_calls": len(queue_calls), "queue_last_at": queue_calls[-1],
                      "scan_fault_calls": fault_calls,
                      "account_lock_held": lock.locked(),
                      "gap_satisfied_at_end": engine._action_gap_ok(aid, 60),
                      "owned_tab_release_calls": browser.finish_douyin_dm_batch.await_count}
        finally:
            await engine.stop()
            db._engine.dispose()
    expected = ["done", "pending"] if version == "before" and fault != "healthy" else ["done", "done"]
    assert [row["status"] for row in result["states"]] == expected, result
    assert result["send_calls"] == (["first"] if expected[1] == "pending" else ["first", "second"])
    assert not result["account_lock_held"] and result["gap_satisfied_at_end"]
    if expected[1] == "pending":
        assert result["queue_calls"] == 1
    else:
        sends = [event["at"] for event in events if event["event"] == "simulated_platform_success"]
        assert sends[1] - sends[0] >= 60
    return result


async def main():
    output = ROOT / "validation" / "dm-queue-reproduction"
    output.mkdir(parents=True, exist_ok=True)
    git = ["git", "-c", f"safe.directory={ROOT.as_posix()}"]
    revision = BASELINE_REVISION
    source = subprocess.check_output(git + ["show", f"{revision}:app/engine/monitor.py"], cwd=ROOT)
    (output / "before-monitor.py").write_bytes(source)
    before = ModuleType("app.engine._repro_before_monitor")
    before.__package__ = "app.engine"
    sys.modules[before.__name__] = before
    exec(compile(source, str(output / "before-monitor.py"), "exec"), before.__dict__)
    logger = logging.getLogger("creatorhub.engine")
    handler = logging.FileHandler(output / "scheduler.log", mode="w", encoding="utf-8")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        results = []
        for version, module in (("before", before), ("after", monitor)):
            for fault in ("healthy", "blocked", "exception"):
                result = await scenario(module.MonitorEngine, module, version, fault)
                results.append(result)
                print(version, fault, [r["status"] for r in result["states"]],
                      "sends=", result["send_calls"], "virtual_seconds=", result["virtual_seconds"])
        evidence = {"baseline_revision": revision,
                    "baseline_monitor_sha256": hashlib.sha256(source).hexdigest(),
                    "patched_monitor_sha256": hashlib.sha256((ROOT / "app/engine/monitor.py").read_bytes()).hexdigest(),
                    "clock": "virtual; 1875 seconds per scenario; no 31-minute wall-clock wait",
                    "real_components": ["MonitorEngine lifecycle", "scheduler loop", "action queue",
                                        "SQLite task states", "account operation lock", "60-second task gap"],
                    "simulated_components": ["platform send success", "browser manager and tabs",
                                             "monitor scan block/error", "other background reads", "license eligibility"],
                    "risk_controls": "disabled only in isolated reproduction; task gap remains 60 seconds",
                    "scope_limit": "Fault injection demonstrates scheduler starvation; does not establish the user's incident trigger.",
                    "results": results}
        (output / "results.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        logger.removeHandler(handler)
        handler.close()


if __name__ == "__main__":
    asyncio.run(main())
