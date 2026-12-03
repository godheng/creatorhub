import asyncio
import subprocess
from pathlib import Path

import pytest
from app.db import init_db
from app.db import get_session
from app.ai_video_models import VideoGeneration
from app.services import ai_video as video
from test_ai_video import env, generate, get, optimize, snapshot, FINAL_PROMPT


async def step(owner):
    await video.step_generation(video.settings(), owner)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"", b"nonempty broken MP4"])
async def test_corrupt_restart_freezes_then_releases_once(env, content):
    client, configure, _, _, db = env
    owner = video.owner_key()
    opt = (await optimize(client)).json()["id"]
    task = (await generate(client, opt, 1))["id"]
    await step(owner)
    path = video.asset_path(task)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    init_db(db)
    await step(owner)
    state = await snapshot(client)
    assert state["jobs"][0]["status"] == "uncertain"
    assert state["available"] == 16 and state["frozen"] == 8
    assert not state["jobs"][0]["preview_url"]
    assert not any(e["kind"] == "consume" for e in await get(client, "/ledger"))
    await step(owner)
    for _ in range(3):
        video.settle(task, "ready")
        video.settle(task, "failed")
        await client.post(f"/api/ai-video/jobs/{task}/recheck")
    state = await snapshot(client)
    assert state["jobs"][0]["status"] == "unavailable"
    assert state["available"] == 24 and state["frozen"] == 0
    assert [e["kind"] for e in await get(client, "/ledger")].count("release") == 1
    assert (await client.get(f"/api/ai-video/jobs/{task}/preview")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["empty", "corrupt"])
async def test_normal_generation_uses_same_validation(env, result):
    client, configure, _, _, _ = env
    configure(test_asset_result=result)
    task = (await generate(client, (await optimize(client)).json()["id"], 1))["id"]
    owner = video.owner_key()
    await step(owner)
    await step(owner)
    assert (await snapshot(client))["jobs"][0]["status"] == "uncertain"
    await step(owner)
    assert (await snapshot(client))["jobs"][0]["status"] == "unavailable"
    assert not any(e["kind"] == "consume" for e in await get(client, "/ledger"))


@pytest.mark.asyncio
async def test_recheck_recovers_original_then_refunds_only_once(env, monkeypatch):
    client, configure, _, auth, db = env
    owner = video.owner_key()
    task = (await generate(client, (await optimize(client)).json()["id"], 1))["id"]
    await step(owner)
    await step(owner)
    async def forbid_resubmission(*args):
        pytest.fail("Recovery must retrieve the original output")
    monkeypatch.setattr(video, "render_mock", forbid_resubmission)
    # Browser feedback for a playable clip cannot refund it.
    for _ in range(2):
        assert (await client.post(f"/api/ai-video/jobs/{task}/recheck")).json()["status"] == "ready"
    assert (await snapshot(client))["available"] == 16
    path = video.asset_path(task)
    path.write_bytes(b"")
    configure(test_recovery_result="uncertain")
    assert (await client.get(f"/api/ai-video/jobs/{task}/preview")).status_code == 409
    init_db(db)
    await step(owner)
    assert (await snapshot(client))["jobs"][0]["billing"] == "consume"
    assert (await snapshot(client))["available"] == 16
    configure(test_recovery_result="available")
    await step(owner)
    assert video.valid_asset(path)
    assert (await snapshot(client))["jobs"][0]["status"] == "ready"
    path.write_bytes(b"corrupt")
    publish = await client.post(f"/api/ai-video/jobs/{task}/publish", json={
        "platform": "douyin", "account_id": "qa", "caption": "测试",
        "visibility": "private", "confirmed": True,
    }, headers={"Idempotency-Key": "invalid-asset-publish"})
    assert publish.status_code == 409
    await asyncio.gather(*(asyncio.to_thread(video.inspect_ready, task) for _ in range(3)))
    configure(test_recovery_result="unavailable")
    await step(owner)
    await asyncio.gather(*(asyncio.to_thread(video.settle, task, "unavailable") for _ in range(3)))
    for _ in range(2):
        await client.post(f"/api/ai-video/jobs/{task}/recheck")
        video.settle(task, "ready")
    entries = await get(client, "/ledger")
    assert [e["kind"] for e in entries].count("consume") == 1
    assert [e["kind"] for e in entries].count("refund") == 1
    assert (await snapshot(client))["available"] == 24
    auth["license_id"] = "other"
    assert (await client.post(f"/api/ai-video/jobs/{task}/recheck")).status_code == 404
    assert (await client.get(f"/api/ai-video/jobs/{task}/inputs")).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("final", ["success", "failed", "rejected"])
async def test_timeout_reconciliation_and_regenerate_inputs(env, final):
    client, configure, _, _, db = env
    owner = video.owner_key()
    configure(test_generation_result="uncertain")
    opt = (await optimize(client, "保持构图", image=True)).json()["id"]
    task = (await generate(client, opt, 1))["id"]
    await step(owner)
    await step(owner)
    await generate(client, opt, 2, expected=409)
    assert (await snapshot(client))["jobs"][0]["status"] == "uncertain"
    init_db(db)
    configure(test_generation_result=final)
    await step(owner)
    video.settle(task, "ready")
    video.settle(task, "failed")
    state = await snapshot(client)
    assert state["frozen"] == 0
    if final == "success":
        assert state["jobs"][0]["status"] == "ready"
        assert state["available"] == 16
        return
    assert state["jobs"][0]["status"] == "failed"
    assert state["available"] == 24
    if final == "rejected":
        assert "修改参考图片或提示词" in state["jobs"][0]["error"]
    original = await get(client, f"/jobs/{task}/inputs")
    assert original["prompt"] == FINAL_PROMPT
    assert original["description"] == "保持构图" and original["mode"] == "image_to_video"
    assert (await client.get(original["reference_url"])).content
    configure(quote_points=9)
    assert (await snapshot(client))["quote_points"] == 9
    body = {"platform": "douyin", "optimization_id": opt, "prompt": original["prompt"],
            "quote_points": 9, "retry_id": task}
    response = await client.post("/api/ai-video/jobs", json=body, headers={"Idempotency-Key": "regenerate-test-0001"})
    assert response.status_code == 202
    assert response.json()["id"] != task
    replay = await client.post("/api/ai-video/jobs", json=body, headers={"Idempotency-Key": "regenerate-test-0001"})
    assert replay.json()["id"] == response.json()["id"]
    assert (await snapshot(client))["frozen"] == 9
    entries = await get(client, "/ledger")
    assert len([e for e in entries if e["task_id"] == task and e["kind"] == "release"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("size,duration", [("320x568", "5"), ("720x1280", "2")])
async def test_decodable_wrong_spec_cannot_charge(env, size, duration):
    client, _, _, _, db = env
    owner = video.owner_key()
    task = (await generate(client, (await optimize(client)).json()["id"], 1))["id"]
    await step(owner)
    path = video.asset_path(task)
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([video.find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"color=s={size}:r=24", "-t", duration,
                    "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", str(path)],
                   check=True, capture_output=True)
    init_db(db)
    await step(owner)
    assert (await snapshot(client))["jobs"][0]["status"] == "uncertain"
    assert (await snapshot(client))["frozen"] == 8
    await step(owner)
    assert (await snapshot(client))["available"] == 24
    assert not any(e["kind"] == "consume" for e in await get(client, "/ledger"))


@pytest.mark.asyncio
@pytest.mark.parametrize("paid", [False, True])
@pytest.mark.parametrize("fault", ["start", "missing_executable", "read", "timeout", "io_result"])
async def test_temporary_validation_never_settles(env, monkeypatch, paid, fault):
    client, configure, _, _, db = env
    owner = video.owner_key()
    task = (await generate(client, (await optimize(client)).json()["id"], 1))["id"]
    await step(owner)
    if paid:
        await step(owner)
    else:
        with get_session() as session:
            row = session.get(VideoGeneration, task)
            session.expunge(row)
        await video.render_mock(row, b"")
    before = await get(client, "/ledger")
    original_open = Path.open
    def temporarily_locked(path, *args, **kwargs):
        if path == video.asset_path(task):
            raise PermissionError("temporary sharing violation")
        return original_open(path, *args, **kwargs)
    with monkeypatch.context() as temporary:
        if fault == "read":
            temporary.setattr(Path, "open", temporarily_locked)
        else:
            errors = {
                "start": PermissionError("temporary FFmpeg startup failure"),
                "missing_executable": FileNotFoundError(2, "temporary runtime missing", "ffmpeg.exe"),
                "timeout": subprocess.TimeoutExpired("ffmpeg", 25),
            }
            if fault == "io_result":
                temporary.setattr(video.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
                    a, 1, b"", b"Input/output error"))
            else:
                temporary.setattr(video.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(errors[fault]))
        configure(test_recovery_result="unavailable")
        if paid:
            assert (await client.post(f"/api/ai-video/jobs/{task}/recheck")).json()["status"] == "uncertain"
        for _ in range(2):
            video.settle(task, "ready")
            init_db(db)
            await step(owner)
        state = await snapshot(client)
        assert state["jobs"][0]["status"] == "uncertain"
        assert (state["available"], state["frozen"]) == (16, 0 if paid else 8)
        assert await get(client, "/ledger") == before
    await step(owner)
    state = await snapshot(client)
    assert state["jobs"][0]["status"] == "ready"
    assert (state["available"], state["frozen"]) == (16, 0)
    for _ in range(2):
        video.settle(task, "ready")
        await client.post(f"/api/ai-video/jobs/{task}/recheck")
    entries = await get(client, "/ledger")
    assert sum(e["kind"] == "consume" for e in entries) == 1
    assert not any(e["kind"] in ("refund", "release") for e in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("sar", ["1/1", "2/1"])
async def test_display_aspect_ratio_before_charge(env, sar):
    client, _, _, _, _ = env
    owner = video.owner_key()
    task = (await generate(client, (await optimize(client)).json()["id"], 1))["id"]
    await step(owner)
    path = video.asset_path(task)
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([video.find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", "color=s=720x1280:r=24", "-t", "5", "-vf", f"setsar={sar}",
                    "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", str(path)],
                   check=True, capture_output=True)
    await step(owner)
    row = (await snapshot(client))["jobs"][0]
    assert row["status"] == ("ready" if sar == "1/1" else "uncertain")
    assert bool(row["preview_url"]) == (sar == "1/1")
    assert sum(e["kind"] == "consume" for e in await get(client, "/ledger")) == (sar == "1/1")
    if sar == "2/1":
        response = await client.post(f"/api/ai-video/jobs/{task}/publish", json={
            "platform": "douyin", "account_id": "qa", "caption": "比例错误",
            "visibility": "private", "confirmed": True,
        }, headers={"Idempotency-Key": "invalid-ratio-publish"})
        assert response.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("paid", [False, True])
async def test_temporary_fault_then_confirmed_unavailable(env, monkeypatch, paid):
    client, configure, _, _, db = env
    owner = video.owner_key()
    task = (await generate(client, (await optimize(client)).json()["id"], 1))["id"]
    await step(owner)
    if paid:
        await step(owner)
        await client.post(f"/api/ai-video/jobs/{task}/recheck")
    # The local copy and provider original will both be confirmed corrupt,
    # but an unavailable validator must not decide their outcome yet.
    path = video.asset_path(task)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"corrupt")
    video.upstream_asset(task).write_bytes(b"corrupt original")
    original_open = Path.open
    def locked(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("temporary read failure")
        return original_open(candidate, *args, **kwargs)
    with monkeypatch.context() as temporary:
        temporary.setattr(Path, "open", locked)
        if paid:
            await client.post(f"/api/ai-video/jobs/{task}/recheck")
        await step(owner)
        init_db(db)
        await step(owner)
        state = await snapshot(client)
        assert state["jobs"][0]["status"] == "uncertain"
        assert (state["available"], state["frozen"]) == (16, 0 if paid else 8)
        assert not any(e["kind"] in ("refund", "release") for e in await get(client, "/ledger"))
    await step(owner)
    await step(owner)
    for _ in range(2):
        video.settle(task, "unavailable")
        video.settle(task, "ready")
        await client.post(f"/api/ai-video/jobs/{task}/recheck")
    state = await snapshot(client)
    assert state["jobs"][0]["status"] == "unavailable"
    assert (state["available"], state["frozen"]) == (24, 0)
    entries = await get(client, "/ledger")
    assert sum(e["kind"] == ("refund" if paid else "release") for e in entries) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
async def test_regenerate_after_reoptimization(env, image):
    client, configure, _, auth, _ = env
    owner = video.owner_key()
    configure(test_generation_result="rejected")
    original_opt = (await optimize(client, "原描述", image=image)).json()["id"]
    old = (await generate(client, original_opt, 1))["id"]
    await step(owner)
    await step(owner)
    prior = (await snapshot(client))["jobs"][0]
    prior_entries = [e for e in await get(client, "/ledger") if e["task_id"] == old]
    inputs = await get(client, f"/jobs/{old}/inputs")
    assert inputs["prompt"] == FINAL_PROMPT and inputs["description"] == "原描述"
    if image:
        assert (await client.get(inputs["reference_url"])).content
    new_opt = (await optimize(client, "重新优化描述", image=image)).json()["id"]
    configure(quote_points=9, test_generation_result="success")
    body = {"platform": "douyin", "optimization_id": new_opt, "prompt": "  重新优化后用户最终编辑\n",
            "quote_points": 9, "retry_id": old}
    headers = {"Idempotency-Key": "new-optimization-retry"}
    first, replay = await asyncio.gather(*(
        client.post("/api/ai-video/jobs", json=body, headers=headers) for _ in range(2)))
    assert first.status_code == replay.status_code == 202
    assert first.json()["id"] == replay.json()["id"]
    with get_session() as session:
        task = session.get(VideoGeneration, first.json()["id"])
        assert task.optimization_id == new_opt and task.prompt == body["prompt"] and task.points == 9
        assert task.retry_of == old
    rows = (await snapshot(client))["jobs"]
    assert len(rows) == 2 and next(r for r in rows if r["id"] == old) == prior
    assert [e for e in await get(client, "/ledger") if e["task_id"] == old] == prior_entries
    other_opt = (await optimize(client, platform="xhs")).json()["id"]
    response = await client.post("/api/ai-video/jobs", json={**body, "platform": "xhs", "optimization_id": other_opt},
                                 headers={"Idempotency-Key": "cross-platform-retry"})
    assert response.status_code == 409
    auth["license_id"] = "another-account"
    own_opt = (await optimize(client)).json()["id"]
    response = await client.post("/api/ai-video/jobs", json={**body, "optimization_id": own_opt},
                                 headers={"Idempotency-Key": "cross-account-retry"})
    assert response.status_code == 404
