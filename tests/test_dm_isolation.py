"""Offline contracts for commercial single sends and Excel batches."""
import ast
import inspect
from pathlib import Path

from app.browser import hub_actions
from desktop.bundle_config import dependency_options


ROOT = Path(__file__).resolve().parents[1]


def source(module):
    return (ROOT / "app" / "browser" / (module + ".py")).read_text("utf-8")


def test_commercial_signature():
    sig = inspect.signature(hub_actions.send_dm)
    assert list(sig.parameters) == [
        "mgr", "identity", "platform", "target_uid", "target_sec_uid", "text",
        "on_submit", "_xhs_visible",
    ]
    args = sig.bind(None, None, "douyin")
    args.apply_defaults()
    assert args.args[3:] == ("", "", "")
    assert args.kwargs == {"on_submit": None, "_xhs_visible": False}


def test_single_has_no_batch_dependencies():
    for module in ("hub_actions", "dm_common", "douyin_dm_guard"):
        code = source(module)
        for symbol in ("douyin_dm_editor", "douyin_dm_batch_sender", "send_douyin_batch_dm",
                       "conversation-item", "inspectList", "capture_entry", "Composer",
                       "douyin_dm_batch_page", "wait_for_composer"):
            assert symbol not in code, (module, symbol)
    jobs = ast.parse((ROOT / "app/engine/action_jobs.py").read_text("utf-8"))
    assert not any(isinstance(n, ast.ImportFrom) and n.module == "app.browser.douyin_dm_batch_sender"
                   for n in jobs.body)


def test_batch_has_no_single_dependencies():
    for module in ("douyin_dm_batch_sender", "douyin_dm_editor", "dm_common"):
        code = source(module)
        assert "hub_actions" not in code and "douyin_dm_guard" not in code
        assert not any(isinstance(n, (ast.Name, ast.Attribute)) and
                       getattr(n, "id", getattr(n, "attr", "")) == "send_dm"
                       for n in ast.walk(ast.parse(code)))


def test_windows_collects_dm_package():
    options = dependency_options("windows")
    assert ("--collect-submodules", "app") in zip(options, options[1:])
    for module in ("dm_common", "douyin_dm_guard", "douyin_dm_batch_sender", "douyin_dm_editor"):
        assert source(module)
