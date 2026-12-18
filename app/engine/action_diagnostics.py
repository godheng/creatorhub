"""Bounded, content-free observations for the diagnostic desktop build."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime
import json
import os
from pathlib import Path


def _stamp():
    return datetime.utcnow().isoformat(timespec="seconds") + "Z"


def _await_chain(task):
    frames = []
    current = task.get_coro() if task is not None else None
    for _ in range(20):
        if current is None:
            break
        frame = getattr(current, "cr_frame", None) or getattr(current, "gi_frame", None)
        if frame is not None:
            frames.append({"function": frame.f_code.co_name,
                           "file": Path(frame.f_code.co_filename).name,
                           "line": frame.f_lineno})
        current = getattr(current, "cr_await", None) or getattr(current, "gi_yieldfrom", None)
    return frames


def _save_snapshot(directory, snapshot):
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "dm-runtime-current.json"
    temporary = directory / "dm-runtime-current.json.tmp"
    temporary.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, target)


class ActionDiagnosticMixin:
    def _record_dm_progress(self, task_id, batch_id, step, fields):
        # Publish immutable records. Never store names, URLs or message bodies.
        records = getattr(self, "_dm_progress", {})
        old = {} if step == "open_page" else records.get(task_id, {})
        data = {**old, "task_id": task_id, "batch_id": batch_id, "stage": step}
        if fields.get("view") in ("loading", "list", "chat"):
            data["view"] = fields["view"]
        for key in ("name_available", "name_conflict", "first_name_match", "header_name_match", "header_id_conflict"):
            if type(fields.get(key)) is bool:
                data[key] = fields[key]
        for key in ("peak_rows", "first_list_ms", "list_rows", "list_checks", "mismatch_checks"):
            if type(fields.get(key)) is int:
                data[key] = fields[key]
        if fields.get("route") in ("list_first_name", "list_to_chat", "header_id", "direct_title", "panel_id"):
            data["route"] = fields["route"]
        if fields.get("state"):
            data["match_state"] = step
        if data == old:
            return
        data["updated_at"] = _stamp()
        updated = records.copy()
        updated.pop(task_id, None)
        updated[task_id] = data
        if len(updated) > 200:
            updated.pop(next(iter(updated)))
        self._dm_progress = updated

    def dm_progress(self, task_id, batch_id):
        row = getattr(self, "_dm_progress", {}).get(task_id)
        return row if row and row["batch_id"] == batch_id else None

    def _record_dm_page(self, task_id, batch_id, stage, shape):
        event = {"task_id": task_id, "batch_id": batch_id, "stage": stage,
                 "captured_at": _stamp(), **shape}
        self._dm_page_failures = [*getattr(self, "_dm_page_failures", [])[-19:], event]

    def _observe_action(self, task_id, stage, account_id=None):
        observations = getattr(self, "_action_observations", None)
        if observations is None:
            observations = self._action_observations = {}
        old = observations.get(task_id, {})
        observations[task_id] = {
            "task_id": task_id, "account_id": account_id or old.get("account_id"),
            "stage": stage, "since": old.get("since") if old.get("stage") == stage else _stamp(),
            "observed_at": _stamp(),
        }
        while len(observations) > 200:
            observations.pop(next(iter(observations)))

    def action_diagnostic_snapshot(self):
        # The HTTP export may run on a worker thread. Never inspect live asyncio
        # frames there; publish a newly allocated snapshot from the event loop.
        return {**getattr(self, "_action_diagnostic_cache", {"available": False}),
                "dm_matches": list(getattr(self, "_dm_progress", {}).values()),
                "dm_page_failures": getattr(self, "_dm_page_failures", [])}

    def _capture_action_diagnostics(self):
        worker = getattr(self, "_action_worker_task", None)
        sem = getattr(self, "_active_sem", None)
        operations = []
        for task, observation in list(getattr(self, "_operation_observations", {}).items()):
            operations.append({**observation, "await_chain": _await_chain(task)})
        locks = []
        for key, lock in list(getattr(self.browser, "_locks", {}).items()):
            if isinstance(key, int) and key > 0:
                locks.append({"account_id": key, "locked": lock.locked()})
            elif isinstance(key, str) and key.startswith("acc:") and key[4:].isdigit():
                locks.append({"account_id": int(key[4:]), "locked": lock.locked()})
        batch_pages = []
        for batch_id, (identity, page) in list(getattr(self.browser, "_douyin_dm_batch_pages", {}).items()):
            with suppress(Exception):
                batch_pages.append({"batch_id": batch_id, "account_id": identity.account_id,
                                    "closed": page.is_closed()})
        self._action_diagnostic_cache = {
            "available": True, "captured_at": _stamp(),
            "worker": {"exists": worker is not None,
                       "done": worker.done() if worker is not None else None,
                       "cancelled": worker.cancelled() if worker is not None else None,
                       "stage": getattr(self, "_action_worker_stage", "unknown"),
                       "last_poll_at": getattr(self, "_action_last_poll_at", None),
                       "poll_count": getattr(self, "_action_poll_count", 0),
                       "await_chain": _await_chain(worker)},
            "executing_task_ids": sorted(getattr(self, "_actioning", ())),
            "active_slots_available": getattr(sem, "_value", None),
            "active_slot_waiters": len(getattr(sem, "_waiters", None) or ()),
            "account_locks": locks, "operations": operations,
            "batch_pages": batch_pages,
            "dm_matches": list(getattr(self, "_dm_progress", {}).values()),
            "dm_page_failures": getattr(self, "_dm_page_failures", []),
            "task_observations": [dict(row) for row in getattr(self, "_action_observations", {}).values()],
        }

    async def _action_diagnostic_loop(self):
        from app.logging_setup import resolve_log_dir
        directory = resolve_log_dir(self.cfg)
        with suppress(OSError):
            current = directory / "dm-runtime-current.json"
            if current.is_file():
                os.replace(current, directory / "dm-runtime-previous.json")
        tick = 0
        while self._running:
            try:
                self._capture_action_diagnostics()
                if tick % 3 == 0:
                    write = asyncio.create_task(asyncio.to_thread(
                        _save_snapshot, directory, self._action_diagnostic_cache))
                    try:
                        await asyncio.shield(write)
                    except asyncio.CancelledError:
                        # Finish our small atomic write before a later start rotates
                        # current -> previous. Cancelling to_thread cannot stop its IO.
                        with suppress(Exception):
                            await write
                        raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Record only a type, never exception text or task locals.
                self._action_diagnostic_cache = {
                    **getattr(self, "_action_diagnostic_cache", {}),
                    "collector_error_type": type(exc).__name__,
                }
            tick += 1
            await asyncio.sleep(5)
