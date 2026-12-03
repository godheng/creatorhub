"""Offline acceptance tests for the AI video API, stored receipts and media."""
import asyncio
from datetime import timedelta
from io import BytesIO

from httpx import ASGITransport, AsyncClient
from imageio_ffmpeg import read_frames
from PIL import Image
import pytest
import pytest_asyncio
import yaml

from app import licensing, runtime
from app.agent.config import AgentSettings
from app.agent.providers import ModelError, ModelSession, Turn
from app.ai_video_models import VideoOptimization, VideoPublication, now
from app.db import get_session, init_db
from app.main import app
from app.services import ai_video as video

FINAL_PROMPT = "  手工编辑后的最终提示词\n"


def image_bytes():
    image = Image.new("RGB", (400, 180), "red")
    image.paste("blue", (140, 0, 260, 180))
    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def test_reference_photo_accepts_48_megapixels_and_reports_input_limits():
    with BytesIO() as source:
        with Image.new("L", (8000, 6000), 128) as photo:
            photo.save(source, "JPEG")
        with Image.open(BytesIO(video.normalize_reference(source.getvalue()))) as result:
            assert result.size == (video.WIDTH, video.HEIGHT)
            assert result.format == "JPEG"

    with BytesIO() as source:
        with Image.new("L", (8000, 6300), 128) as photo:
            photo.save(source, "JPEG")
        with pytest.raises(ValueError, match="5000 万像素"):
            video.normalize_reference(source.getvalue())

    with pytest.raises(ValueError, match="25 MiB"):
        video.normalize_reference(bytes(25 * 1024 * 1024 + 1))


@pytest_asyncio.fixture
async def env(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    template = tmp_path / "video-prompt-templates.yaml"
    db = str(tmp_path / "test.db")
    monkeypatch.setenv("CREATORHUB_CONFIG_PATH", str(config))
    monkeypatch.setattr(runtime.cfg, "db_path", db)
    state = {"valid": True, "status": "active", "license_id": "isolated-test"}
    monkeypatch.setattr(licensing, "status", lambda: state.copy())
    monkeypatch.setattr(licensing, "is_active", lambda: state["valid"])
    init_db(db)
    values = {"mode": "test", "video_model": "mock", "quote_points": 8, "test_initial_points": 24,
              "test_douyin_account": {"id": "qa", "name": "抖音 · 模拟自有账号", "authorized": True}}

    def configure(**kwargs):
        values.update(kwargs)
        config.write_text(yaml.safe_dump({"ai_video": values}, allow_unicode=True), encoding="utf-8")

    configure()
    template.write_text("version: v1\ntext_to_video: text-v1\nimage_to_video: image-v1\n", encoding="utf-8")
    transport = ASGITransport(app=app, client=("127.0.0.1", 50001))
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        yield client, configure, template, state, db


def headers(number):
    return {"Idempotency-Key": f"test-submission-{number:04}"}


async def get(client, route, status=200):
    response = await client.get("/api/ai-video" + route)
    assert response.status_code == status, response.text
    return response.json()


async def snapshot(client, platform="douyin"):
    return await get(client, "/workbench?platform=" + platform)


async def optimize(client, description="午后的窗边", platform="douyin", image=False):
    form = {"platform": platform, "mode": "image_to_video" if image else "text_to_video", "description": description}
    files = {"image": ("material.png", image_bytes(), "image/png")} if image else None
    return await client.post("/api/ai-video/optimize", data=form, files=files)


async def generate(client, opt, number, expected=202, platform="douyin", points=8):
    response = await client.post("/api/ai-video/jobs", headers=headers(number), json={
        "platform": platform, "optimization_id": opt, "prompt": FINAL_PROMPT, "quote_points": points,
    })
    assert response.status_code == expected, response.text
    return response.json()


@pytest.mark.asyncio
async def test_modes_live_template_reload_and_assistant_routing(env, monkeypatch):
    client, configure, template, _, _ = env
    configure(optimizer="assistant")
    calls = []
    monkeypatch.setattr(video, "get_settings", lambda: AgentSettings(
        provider="openai_compatible", base_url="https://example.invalid/v1", api_key="fake-key", model="test-model",
    ))

    async def completion(self, tools):
        url, sent_headers, body = self.request(tools)
        assert url.startswith("https://example.invalid/")
        assert sent_headers["Authorization"] == "Bearer fake-key"
        assert body["model"] == "test-model" and "tools" not in body
        calls.append(body["messages"])
        if "fail" in body["messages"][0]["content"]:
            raise ModelError("synthetic upstream failure")
        return Turn(text="优化正文")

    monkeypatch.setattr(ModelSession, "_complete_stream", completion)
    assert (await optimize(client, "")).status_code == 422
    assert (await client.post("/api/ai-video/optimize", data={
        "platform": "douyin", "mode": "image_to_video",
    })).status_code == 422
    duplicate = [("image", ("a.png", image_bytes(), "image/png"))] * 2
    assert (await client.post("/api/ai-video/optimize",
                              data={"platform": "douyin", "mode": "image_to_video"}, files=duplicate)).status_code == 422
    first = (await optimize(client)).json()
    assert first["template_version"] == "v1" and first["prompt"] == "优化正文"
    assert calls[-1][0]["content"] == "text-v1"
    template.write_text("version: v2\ntext_to_video: text-v2\nimage_to_video: image-v2\n", encoding="utf-8")
    second = (await optimize(client)).json()
    assert second["template_version"] == "v2" and calls[-1][0]["content"] == "text-v2"
    img = (await optimize(client, "", image=True)).json()
    assert img["template_version"] == "v2" and calls[-1][0]["content"] == "image-v2"
    assert isinstance(calls[-1][1]["content"], str)  # No invented description or image for a text-only channel.
    configure(assistant_vision=True)
    with_image = (await optimize(client, "", image=True)).json()
    assert calls[-1][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    count = len(calls)
    template.write_text("version: [\n", encoding="utf-8")
    assert (await optimize(client)).status_code == 503
    template.write_text("version: v3\ntext_to_video: text-v3\n", encoding="utf-8")
    assert (await optimize(client, "", image=True)).status_code == 503
    template.unlink()
    assert (await optimize(client)).status_code == 503
    assert len(calls) == count
    template.write_text("version: v4\ntext_to_video: fail\n", encoding="utf-8")
    assert (await optimize(client)).status_code == 502
    assert len(calls) == count + 1
    assert not (await snapshot(client))["jobs"]
    assert [e["kind"] for e in await get(client, "/ledger")] == ["credit"]
    with get_session() as session:
        row = session.get(VideoOptimization, with_image["id"])
        with Image.open(BytesIO(row.reference)) as frame:
            assert frame.size == (720, 1280)
            assert frame.getpixel((0, 0))[2] > 245 and frame.getpixel((719, 0))[2] > 245


@pytest.mark.asyncio
async def test_wallet_atomicity_receipts_restart_and_inline_asset(env, monkeypatch):
    client, configure, _, state, db = env
    owner = video.owner_key()
    assert (await get(client, "/workbench?platform=all", status=422))["detail"]
    opt = (await optimize(client)).json()["id"]
    left, right = await asyncio.gather(generate(client, opt, 1), generate(client, opt, 1))
    task_id = left["id"]
    assert right["id"] == task_id
    assert left.get("replayed", False) != right.get("replayed", False)
    await generate(client, opt, 1, expected=409, points=9)
    await generate(client, opt, 51, expected=409, points=9)
    assert (await snapshot(client, "youtube"))["available"] == 16  # All 11 platforms share a wallet.
    assert (await snapshot(client))["frozen"] == 8
    adapter = video.render_mock
    calls = []

    async def recording(task, reference):
        calls.append((task.prompt, reference))
        await adapter(task, reference)

    monkeypatch.setattr(video, "render_mock", recording)
    await video.step_generation(video.settings(), owner)
    assert (await snapshot(client))["jobs"][0]["status"] == "generating"
    init_db(db)
    await video.step_generation(video.settings(), owner)
    video.settle(task_id, "ready")
    video.settle(task_id, "failed")
    assert calls == [(FINAL_PROMPT, b"")]
    row = (await snapshot(client))["jobs"][0]
    assert row["status"] == "ready" and row["preview_url"]
    previews = await client.get(row["preview_url"], headers={"Range": "bytes=0-511"})
    assert previews.status_code == 206 and len(previews.content) == 512
    assert previews.headers["content-disposition"] == "inline" and b"ftyp" in previews.content
    download = await client.get(f"/api/ai-video/jobs/{task_id}/download")
    assert download.status_code == 200 and "attachment" in download.headers["content-disposition"]
    assert download.content == video.asset_path(task_id).read_bytes()
    reader = read_frames(str(video.asset_path(task_id)))
    assert (meta := next(reader))["size"] == (720, 1280)
    assert meta["duration"] == pytest.approx(5)
    assert next(reader)
    reader.close()
    assert (await snapshot(client))["frozen"] == 0
    assert state["valid"]
    state["license_id"] = "other"
    assert (await client.get(row["preview_url"])).status_code == 404
    assert not (await snapshot(client))["jobs"]
    state["license_id"] = "isolated-test"

    image_opt = (await optimize(client, "", image=True)).json()["id"]
    image_task = (await generate(client, image_opt, 2))["id"]
    await video.step_generation(video.settings(), owner)
    await video.step_generation(video.settings(), owner)
    assert calls[-1][0] == FINAL_PROMPT and calls[-1][1].startswith(b"\xff\xd8")
    assert (await snapshot(client))["jobs"][0]["id"] == image_task
    assert (await snapshot(client))["jobs"][0]["status"] == "ready"

    configure(test_generation_result="uncertain")
    uncertain = (await generate(client, opt, 3))["id"]
    await generate(client, opt, 4, expected=409)
    await video.step_generation(video.settings(), owner)
    await video.step_generation(video.settings(), owner)
    assert (await snapshot(client))["jobs"][0]["status"] == "uncertain"
    assert (await snapshot(client))["frozen"] == 8
    configure(test_generation_result="failed")
    await video.step_generation(video.settings(), owner)
    video.settle(uncertain, "failed")
    kinds = [row["kind"] for row in await get(client, "/ledger")]
    assert sorted(kinds) == sorted(["credit", "freeze", "freeze", "freeze", "consume", "consume", "release"])
    assert ((state := await snapshot(client))["available"], state["frozen"]) == (8, 0)


@pytest.mark.asyncio
async def test_publication_confirm_authorization_review_and_retry(env):
    client, configure, _, auth, _ = env
    owner = video.owner_key()
    opt = (await optimize(client)).json()["id"]
    task = (await generate(client, opt, 1))["id"]
    await video.step_generation(video.settings(), owner)
    await video.step_generation(video.settings(), owner)
    balance = (await snapshot(client))["available"]
    assert not (await get(client, "/publish-options?platform=xhs"))["accounts"]

    async def submit(number, status, **changes):
        body = {"platform": "douyin", "confirmed": True, "account_id": "qa",
                "caption": "测试文案", "visibility": "private", **changes}
        response = await client.post(f"/api/ai-video/jobs/{task}/publish", headers=headers(number), json=body)
        assert response.status_code == status, response.text
        return response.json()

    def next_step(expected, publication_id):
        with get_session() as session:
            row = session.get(VideoPublication, publication_id)
            row.updated_at = now() - timedelta(seconds=2)
            session.commit()
        video.step_publications(video.settings(), owner)
        with get_session() as session:
            row = session.get(VideoPublication, publication_id)
            assert row.status == expected
            assert row.task_id == task and row.caption == "测试文案" and row.visibility == "private"

    await submit(2, 422, confirmed=False)
    await submit(3, 403, platform="xhs")
    await submit(4, 403, account_id="ungranted")
    queued = (await submit(5, 202))["id"]
    assert (await submit(5, 202))["id"] == queued
    await submit(6, 409)
    configure(test_douyin_account={"id": "qa", "name": "抖音 · 模拟自有账号", "authorized": False})
    assert not (await get(client, "/publish-options?platform=douyin"))["accounts"]
    next_step("failed", queued)
    await submit(7, 403, retry_id=queued)
    configure(test_douyin_account={"id": "qa", "name": "抖音 · 模拟自有账号", "authorized": True},
              test_publish_result="uncertain")
    attempt = (await submit(8, 202, retry_id=queued))["id"]
    next_step("submitted", attempt)
    next_step("reviewing", attempt)
    next_step("uncertain", attempt)
    await submit(9, 409, retry_id=attempt)
    configure(test_publish_result="failed")
    next_step("failed", attempt)
    final = (await submit(10, 202, retry_id=attempt))["id"]
    configure(test_publish_result="success")
    next_step("submitted", final)
    next_step("reviewing", final)
    next_step("done", final)
    rows = await get(client, "/publications?platform=douyin")
    assert {row["id"]: row["status"] for row in rows} == {queued: "failed", attempt: "failed", final: "done"}
    assert (await snapshot(client))["available"] == balance
    auth["valid"] = False
    assert not (await snapshot(client))["enabled"]
    assert (await client.get(f"/api/ai-video/jobs/{task}/preview")).status_code == 403
    assert (await optimize(client)).status_code == 403
