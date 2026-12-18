from datetime import datetime, timedelta
from io import BytesIO
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from sqlmodel import select

from app import db, diagnostics, runtime
from app.config import Config
from app.engine.action_diagnostics import ActionDiagnosticMixin
from app.models import AccountActionTask, DouyinAccount


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "_engine", db._engine)
    db.init_db(str(tmp_path / "diagnostics.db"))
    monkeypatch.setattr(runtime, "cfg", Config())
    monkeypatch.setattr(runtime, "engine", None)
    monkeypatch.setattr(runtime, "browser", None)
    monkeypatch.setattr(runtime, "open_browsers", {})
    monkeypatch.setattr(runtime, "channels_proxy", SimpleNamespace(status=lambda: {}))
    monkeypatch.setattr(runtime, "channels_bridge", SimpleNamespace(status=lambda **_kw: {}))
    monkeypatch.setattr(diagnostics, "resolve_log_dir", lambda *_: tmp_path)
    monkeypatch.setattr(diagnostics, "read_log_tail", lambda *_a, **_kw: "")
    monkeypatch.setattr(diagnostics, "_configured_secrets", lambda: ("CONFIGURED_SECRET_SENTINEL",))
    try:
        with db.get_session() as session:
            account = DouyinAccount(platform="douyin", status="active")
            session.add(account)
            session.commit()
            aid = account.id
        yield aid
    finally:
        db._engine.dispose()


def test_match_records_are_bounded_and_redacted(isolated, monkeypatch):
    engine = ActionDiagnosticMixin()
    monkeypatch.setattr(runtime, "engine", engine)
    for task in range(201):
        engine._record_dm_progress(task, 2, "list_waiting", {
            "state": "list_waiting", "first_name_match": False, "profile_avatar": False,
            "nickname": "SENSITIVE", "route": "SENSITIVE", "list_avatar": "SENSITIVE"})
    engine._record_dm_progress(200, 2, "ready", {"state": "ready", "route": "list_first_name", "first_name_match": True})
    engine._record_dm_progress(200, 2, "accepted", {})
    assert engine.dm_progress(200, 3) is None
    with ZipFile(BytesIO(diagnostics.build_diagnostic_zip())) as archive:
        rows = json.loads(archive.read("dm-matches.json"))
        assert len(rows) == 200 and rows[0]["task_id"] == 1
        assert rows[-1]["stage"] == "accepted" and rows[-1]["route"] == "list_first_name"
        assert rows[-1]["first_name_match"] is True
        assert "SENSITIVE" not in json.dumps(rows) and "avatar" not in json.dumps(rows)
    engine._record_dm_progress(200, 2, "open_page", {})
    assert "route" not in engine.dm_progress(200, 2)


def test_zip_links_recent_page_failures_to_tasks(isolated, monkeypatch):
    engine = ActionDiagnosticMixin()
    monkeypatch.setattr(runtime, "engine", engine)
    for task in range(25):
        engine._record_dm_page(task, 8, "editor_lookup", {"new_tabs": 1, "frames": []})
    with ZipFile(BytesIO(diagnostics.build_diagnostic_zip())) as archive:
        events = json.loads(archive.read("dm-page-failures.json"))
        assert [event["task_id"] for event in events] == list(range(5, 25))
        assert events[-1]["batch_id"] == 8 and events[-1]["stage"] == "editor_lookup"
        assert events == json.loads(archive.read("dm-diagnostics.json"))["runtime"]["dm_page_failures"]


def test_zip_exports_complete_private_safe_action_diagnostics_without_writes(isolated, monkeypatch):
    now = datetime.utcnow()
    private = ["PRIVATE_CONTENT_SENTINEL", "PRIVATE_UID_SENTINEL", "PRIVATE_SEC_SENTINEL",
               "小王", "PRIVATE_CONV_SENTINEL", "PRIVATE_RESULT_SENTINEL"]
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # Fixed cutoffs prove counts follow the engine's boundary rather than export defaults.
    engine = SimpleNamespace(
        action_diagnostic_snapshot=lambda: {"worker_active": True, "error": "CONFIGURED_SECRET_SENTINEL"},
        _today_start=lambda _aid: day_start,
        _hour_ago=lambda: now - timedelta(hours=1),
    )
    monkeypatch.setattr(runtime, "engine", engine)
    runtime.cfg.engine.action_hourly_cap_per_account = 7
    runtime.cfg.engine.action_daily_cap_per_account = 23
    runtime.cfg.engine.action_min_gap_seconds = 91
    with db.get_session() as session:
        for index, status in enumerate(("pending", "doing", "done", "failed", "uncertain", "canceled")):
            session.add(AccountActionTask(
                account_id=isolated, action="send_dm", dm_batch_id=9, status=status,
                content=private[0], target_uid=private[1], target_sec_uid=private[2],
                target_nick=private[3], conv_id=private[4], result=private[5],
                error=" ".join(private) + " CONFIGURED_SECRET_SENTINEL",
                blocked_reason=" ".join(private), blocked_signal="account_busy",
                scheduled_at=now, next_allowed_at=now + timedelta(minutes=5),
                done_at=now if status == "done" else None, method="browser"))
        session.commit()
        before = [row.model_dump() for row in session.exec(select(AccountActionTask)).all()]
    data = diagnostics.build_diagnostic_zip()
    with ZipFile(BytesIO(data)) as archive:
        assert {"summary.json", "recent-issues.json", "dm-diagnostics.json", "README.txt"} <= set(archive.namelist())
        all_text = "\n".join(archive.read(name).decode("utf-8") for name in archive.namelist())
        for value in private + ["CONFIGURED_SECRET_SENTINEL"]:
            assert value not in all_text
        dm = json.loads(archive.read("dm-diagnostics.json"))
        summary = json.loads(archive.read("summary.json"))
        issues = json.loads(archive.read("recent-issues.json"))
    assert summary["engine_config"]["action_hourly_cap_per_account"] == 7
    assert summary["engine_config"]["action_daily_cap_per_account"] == 23
    assert summary["engine_config"]["action_min_gap_seconds"] == 91
    assert dm["runtime"]["worker_active"] is True

    with ZipFile(BytesIO(data)) as archive:
        assert json.loads(archive.read("dm-page-failures.json")) == []
    assert [row["status"] for row in dm["tasks"]] == ["canceled", "uncertain", "failed", "done", "doing", "pending"]
    assert dm["account_success_counts"][0]["hour_done"] == 1
    assert dm["account_success_counts"][0]["day_done"] == 1
    assert dm["account_success_counts"][0]["count_basis"].startswith("engine")
    for row in dm["tasks"]:
        assert not {"content", "target_uid", "target_sec_uid", "target_nick", "conv_id", "result"} & row.keys()
        assert row["blocked_signal"] == "account_busy"
        assert row["next_allowed_at"] and row["scheduled_at"]
    assert {row["status"] for row in issues["failed_tasks"] if row["kind"] == "account_action"} == {"failed", "uncertain"}
    with db.get_session() as session:
        assert [row.model_dump() for row in session.exec(select(AccountActionTask)).all()] == before


def test_export_limits_to_newest_200_and_handles_absent_engine(isolated):
    with db.get_session() as session:
        session.add_all([AccountActionTask(account_id=isolated, action="send_dm") for _ in range(205)])
        session.commit()
    result = diagnostics.build_dm_diagnostics()
    assert len(result["tasks"]) == 200
    assert [row["id"] for row in result["tasks"]] == list(range(205, 5, -1))
    assert result["runtime"] == {"available": False}
    assert result["account_success_counts"][0]["count_basis"] == "UTC fallback"


def test_runtime_snapshot_error_is_sanitized(isolated, monkeypatch):
    def fail():
        raise RuntimeError("CONFIGURED_SECRET_SENTINEL")
    monkeypatch.setattr(runtime, "engine", SimpleNamespace(action_diagnostic_snapshot=fail))
    result = diagnostics.build_dm_diagnostics()
    assert result["runtime"]["available"] is False
    assert "CONFIGURED_SECRET_SENTINEL" not in result["runtime"]["error"]


def test_zip_includes_current_and_previous_runtime_without_overwriting(isolated, tmp_path):
    current = tmp_path / "dm-runtime-current.json"
    previous = tmp_path / "dm-runtime-previous.json"
    current.write_text('{"session": "current", "error": "CONFIGURED_SECRET_SENTINEL"}', encoding="utf-8")
    previous.write_text('{"session": "previous", "task_id": 7}', encoding="utf-8")
    before = previous.read_bytes()
    with ZipFile(BytesIO(diagnostics.build_diagnostic_zip())) as archive:
        assert json.loads(archive.read(current.name))["session"] == "current"
        assert "CONFIGURED_SECRET_SENTINEL" not in archive.read(current.name).decode()
        assert json.loads(archive.read(previous.name))["session"] == "previous"
        assert "上一次运行" in archive.read("README.txt").decode()
    assert previous.read_bytes() == before
    current.write_bytes(b"x" * (256 * 1024 + 1))
    with ZipFile(BytesIO(diagnostics.build_diagnostic_zip())) as archive:
        assert json.loads(archive.read(current.name))["available"] is False
