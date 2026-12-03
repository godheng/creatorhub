import asyncio
import subprocess

import pytest
from app.db import init_db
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
