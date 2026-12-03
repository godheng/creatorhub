"""Offline contract tests for managed AI video, using real SQLite and FFmpeg."""
import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest

from app import licensing
from app.db import init_db
from app.services import ai_video_managed as managed, ai_video_media as media
from app.settings import set_setting
from license_service import compshare
from license_service.admin import create_admin_app
from license_service.core import Store, create_app
from license_service.video import VideoService
from test_ai_video import env, get, headers, optimize, snapshot

PRICES = {5: 7, 10: 12, 15: 16}


class Simulator:
    def __init__(self):
        self.requests = []
        self.jobs = {}
        self.status = "succeeded"
        self.lost_once = False
        self.address = "https://media.invalid/result.mp4"

    def request(self, method, url, *, json, headers, **_):
        assert headers["Authorization"] == "Bearer sk-ml-placeholder"
        self.requests.append((method, url, headers.copy(), json))
        if method == "POST":
            assert url == compshare.HOST + compshare.CREATE
            key = headers["Idempotency-Key"]
            task_id = self.jobs.setdefault(key, ("upstream-" + key, json))[0]
            if self.lost_once:
                self.lost_once = False
                raise httpx.ReadTimeout("simulated response lost")
            return httpx.Response(200, json={"task_id": task_id}, request=httpx.Request(method, url))
        assert url.startswith(compshare.HOST + compshare.QUERY)
        task_id = url.rsplit("/", 1)[-1]
        spec = next(body for identifier, body in self.jobs.values() if identifier == task_id)
        record = {"task": {"id": task_id, "status": self.status,
                           **{field: spec[field] for field in ("duration", "resolution", "ratio")},
                           "content": {"url": self.address}, "usage": {"output_seconds": spec["duration"]}}}
        return httpx.Response(200, json=record, request=httpx.Request(method, url))


class Rig:
    def __init__(self, tmp_path, monkeypatch):
        self.now = 1785800000
        self.sim = Simulator()
        monkeypatch.setenv("COMPSHARE_VIDEO_API_KEY", "sk-ml-placeholder")
        monkeypatch.setattr(compshare.httpx, "request", self.sim.request)
        self.key = Ed25519PrivateKey.generate()
        self.db = tmp_path / "licenses.sqlite3"
        self.store = Store(self.db, self.key, clock=lambda: self.now)
        self.video = VideoService(self.store, prices=PRICES)
        self.public = TestClient(create_app(self.store, self.video))
        self.owner = self.video.create_customer("Acceptance customer")
        self.lid, self.code, self.ident = self.license(self.owner, "a")
        self.other_owner = self.video.create_customer("Another customer")
        _, _, self.other = self.license(self.other_owner, "b")
        self.credit(self.owner, 200, "test-top-up-original")
        self.credit(self.other_owner, 30, "test-top-up-other")
        self.local_downloads = []
        self.asset = None
        self.bridge_fault = False
        self.remote_accepted_then_lost = False
        monkeypatch.setattr(managed, "cloud", self.bridge)
        monkeypatch.setattr(media, "download", self.download)
        self.download_directory = tmp_path / "saved"
        set_setting("download_dir", str(self.download_directory))
        from types import SimpleNamespace
        monkeypatch.setattr(managed, "time", SimpleNamespace(time=lambda: self.now))

    def bridge(self, path, *, method="GET", body=None, key=None, identity=None):
        if self.bridge_fault:
            raise HTTPException(503, "Simulated offline")
        hdrs = dict(identity or managed.credentials())
        if key:
            hdrs["Idempotency-Key"] = key
        response = self.public.request(method, "/v1/ai-video" + path, json=body, headers=hdrs)
        data = response.json()
        if response.is_error:
            raise HTTPException(response.status_code, data["detail"])
        if path == "/jobs" and method == "POST" and self.remote_accepted_then_lost:
            self.remote_accepted_then_lost = False
            raise HTTPException(503, "Lost application receipt")
        return data

    def license(self, owner, char):
        created = self.store.create(self.now + 200000)
        self.video.link_license(owner, created["license_id"])
        return created["license_id"], created["code"], self.activate(created["code"], char)

    def activate(self, code, char):
        response = self.public.post("/v1/activate", json={"device": char * 64, "nonce": "a" * 25, "code": code})
        import base64
        signed = response.json()["payload"]
        data = json.loads(base64.urlsafe_b64decode(signed + "=" * (-len(signed) % 4)))
        assert data["status"] == "active"
        return {"X-License-ID": data["license_id"], "X-Device-ID": char * 64,
                "Authorization": "Bearer " + data["credential"]}

    def bind_desktop(self, state, identity):
        state.update(license_id=identity["X-License-ID"], device_digest=identity["X-Device-ID"])
        set_setting(licensing.KEY, json.dumps({"license_id": identity["X-License-ID"],
                    "credential": identity["Authorization"].split()[1]}))

    def credit(self, owner, points, request):
        from license_service.video import Adjustment
        return self.video.adjustment(owner, Adjustment(points=points, request_id=request,
                                                        reason="QA fixture", operator="tester"))

    def download(self, url, target):
        assert url == self.sim.address
        self.local_downloads.append((url, target))
        assert self.asset is not None
        shutil.copyfile(self.asset, target)

    def poll(self, count=3):
        for _ in range(count):
            self.video.process_next()
            self.now += 7

    def restart_cloud(self):
        self.store = Store(self.db, self.key, clock=lambda: self.now)
        self.video = VideoService(self.store, prices=PRICES)
        self.public = TestClient(create_app(self.store, self.video))


@pytest.fixture
def rig(env, tmp_path, monkeypatch):
    _, configure, _, state, _ = env
    configure(mode="commercial")
    fixture = Rig(tmp_path, monkeypatch)
    fixture.bind_desktop(state, fixture.ident)
    return fixture


def make_media(tmp_path, duration, size="1088x1920", sar="1"):
    output = tmp_path / f"asset-{duration}-{size}.mp4"
    subprocess.run([media.find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"color=c=blue:s={size}:r=24",
                    "-vf", f"setsar={sar}", "-t", str(duration), "-c:v", "libx264",
                    "-preset", "ultrafast", "-threads", "2", "-pix_fmt", "yuv420p",
                    "-metadata", "aigc=AI-generated", "-movflags", "use_metadata_tags", str(output)],
                   check=True, timeout=45)
    return output


async def create_job(client, duration, *, number=1, image=False, price=None, opt=None, retry_id=""):
    if opt is None:
        opt = (await optimize(client, image=image)).json()["id"]
    return await client.post("/api/ai-video/jobs", headers=headers(number), json={
        "platform": "douyin", "optimization_id": opt, "duration": duration,
        "quote_points": PRICES[duration] if price is None else price,
        "prompt": "  edited exact prompt\n", "retry_id": retry_id,
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [5, 10, 15])
@pytest.mark.parametrize("image", [False, True])
async def test_duration_direct_delivery_and_single_settlement(env, rig, tmp_path, duration, image):
    client, *_ = env
    opt = (await optimize(client, image=image)).json()["id"]
    wrong = await create_job(client, duration, opt=opt, number=9, price=1)
    assert wrong.status_code == 409
    submit = await create_job(client, duration, opt=opt)
    assert submit.status_code == 202, submit.text
    task = submit.json()["id"]
    assert (await create_job(client, duration, opt=opt)).json()["id"] == task
    state = await snapshot(client)
    assert state["quotes"][str(duration)] == PRICES[duration]
    assert state["frozen"] == PRICES[duration] and state["available"] == 200 - PRICES[duration]
    rig.poll()
    assert not rig.local_downloads
    job = (await snapshot(client))["jobs"][0]
    assert job["status"] == "delivery" and not job["local_saved"]
    body = next(data for method, _, _, data in rig.sim.requests if method == "POST")
    assert {field: body[field] for field in ("duration", "resolution", "ratio")} == job["spec"]
    assert body["model"] == "MiniMax-H3" and body["aigc_watermark"] and not body["use_context_ir"]
    assert body["content"][0] == {"type": "text", "text": "  edited exact prompt\n"}
    assert len(body["content"]) == 1 + image
    if image:
        assert body["content"][1]["role"] == "first_frame"
        assert body["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    rig.asset = await asyncio.to_thread(make_media, tmp_path, duration)
    await asyncio.to_thread(managed.step)
    job = (await snapshot(client))["jobs"][0]
    assert job["status"] == "ready" and job["local_saved"] and job["billing"] == "consume"
    assert (await snapshot(client))["frozen"] == 0
    path = managed.local_path(task)
    assert path.is_relative_to(rig.download_directory)
    assert media.media_info(media.find_ffmpeg(), path, duration) == (1080, 1920, True)
    assert b"AI-generated" in path.read_bytes()
    assert len(rig.local_downloads) == 1
    receipt = {"width": 1080, "height": 1920, "duration": duration, "ratio": "9:16", "size": path.stat().st_size,
               "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    for _ in range(2):
        rig.bridge(f"/jobs/{task}/delivered", method="POST", body=receipt)
    saved = await client.get(f"/api/ai-video/jobs/{task}/download")
    preview = await client.get(f"/api/ai-video/jobs/{task}/preview")
    assert saved.content == preview.content == path.read_bytes() and "attachment" in saved.headers["content-disposition"]
    source = await get(client, f"/jobs/{task}/publish-source?platform=douyin")
    assert Path(source["path"]) == path
    ledger = await get(client, "/ledger")
    assert [entry["kind"] for entry in ledger].count("consume") == 1
    with rig.store.connect() as db:
        usage = db.execute("SELECT * FROM video_upstream_usage WHERE task_id=?", (task,)).fetchone()
        assert json.loads(usage["usage_json"]) == {"output_seconds": duration}


@pytest.mark.asyncio
async def test_restart_bad_media_transient_ffmpeg_and_expired_address(env, rig, tmp_path, monkeypatch):
    client, _, _, _, desktop_db = env
    rig.remote_accepted_then_lost = True
    receipt = await create_job(client, 5)
    assert receipt.json()["status"] == "submission_pending"
    rig.sim.lost_once = True
    rig.poll(1)
    state = await snapshot(client)
    task = state["jobs"][0]["id"]
    assert state["jobs"][0]["status"] == "uncertain" and state["frozen"] == PRICES[5]
    rig.restart_cloud()
    init_db(desktop_db)
    rig.poll()
    calls = [(url, hdrs["Idempotency-Key"]) for method, url, hdrs, _ in rig.sim.requests if method == "POST"]
    assert len(calls) == 2 and calls[0] == calls[1] and len(rig.sim.jobs) == 1
    old = tmp_path / "bad.mp4"
    old.write_bytes(b"broken")
    rig.asset = old
    await asyncio.to_thread(managed.step)
    assert "损坏" in (await snapshot(client))["jobs"][0]["error"]
    rig.asset = await asyncio.to_thread(make_media, tmp_path, 5)
    old_ffmpeg = media.find_ffmpeg
    monkeypatch.setattr(media, "find_ffmpeg", lambda: "")
    rig.sim.address = "https://media.invalid/refreshed.mp4"
    rig.now += 21
    await asyncio.to_thread(managed.step)
    assert rig.local_downloads[-1][0] == rig.sim.address
    assert "FFmpeg" in (await snapshot(client))["jobs"][0]["error"]
    assert (await snapshot(client))["frozen"] == PRICES[5]
    assert rig.local_downloads[-1][1].is_file()
    init_db(desktop_db)
    monkeypatch.setattr(media, "find_ffmpeg", old_ffmpeg)
    blocked_dir = tmp_path / "not-a-directory"
    blocked_dir.write_text("blocked")
    set_setting("download_dir", str(blocked_dir))
    rig.now += 21
    await asyncio.to_thread(managed.step)
    assert "无法写入" in (await snapshot(client))["jobs"][0]["error"]
    assert (await snapshot(client))["frozen"] == PRICES[5]
    set_setting("download_dir", str(rig.download_directory))
    rig.now += 21
    await asyncio.to_thread(managed.step)
    assert len(rig.local_downloads) == 2
    assert managed.local_path(task).is_file()
    assert (await snapshot(client))["jobs"][0]["id"] == task
    assert (await snapshot(client))["frozen"] == 0


@pytest.mark.asyncio
async def test_failure_retry_and_owner_boundary(env, rig):
    client, _, _, state, _ = env
    rig.sim.status = "blocked"
    response = await create_job(client, 10, image=True)
    task = response.json()["id"]
    rig.poll()
    rig.poll()
    assert (await snapshot(client))["available"] == 200
    assert [entry["kind"] for entry in await get(client, "/ledger")].count("release") == 1
    inputs = await get(client, f"/jobs/{task}/inputs")
    assert inputs["duration"] == 10 and inputs["prompt"] == "  edited exact prompt\n"
    reference = await client.get(inputs["reference_url"])
    assert reference.status_code == 200 and reference.content.startswith(b"\xff\xd8")
    from app.api.ai_video import GenerationIn
    opt = (await optimize(client, image=True, description="retry prompt")).json()["id"]
    assert GenerationIn(optimization_id=opt, platform="douyin", quote_points=7, prompt="valid").duration == 5
    fresh = await create_job(client, 5, opt=opt, retry_id=task, number=2)
    assert fresh.status_code == 202 and fresh.json()["id"] != task
    rig.store.admin("unbind", rig.lid)
    assert rig.public.get("/v1/ai-video/ledger", headers=rig.ident).status_code == 403
    moved = rig.activate(rig.code, "f")
    rig.bind_desktop(state, moved)
    assert (await snapshot(client))["customer_id"] == rig.owner
    assert (await snapshot(client))["available"] == 200 - PRICES[5]
    _, _, replacement = rig.license(rig.owner, "e")
    rig.bind_desktop(state, replacement)
    assert (await snapshot(client))["available"] == 200 - PRICES[5]
    assert (await get(client, f"/jobs/{task}/inputs"))["optimization_id"] == inputs["optimization_id"]
    rig.bind_desktop(state, rig.other)
    assert (await snapshot(client))["available"] == 30 and not (await snapshot(client))["jobs"]
    for suffix in ("inputs", "asset", "preview", "download", "publish-source?platform=douyin", "reference"):
        base = rig.public if suffix in {"inputs", "asset"} else client
        path = ("/v1/ai-video" if base is rig.public else "/api/ai-video") + f"/jobs/{task}/{suffix}"
        result = base.get(path, headers=rig.other) if base is rig.public else await base.get(path)
        assert result.status_code == 404
    assert rig.public.post(f"/v1/ai-video/jobs/{task}/delivered", headers=rig.other, json={
        "width": 1080, "height": 1920, "duration": 10, "ratio": "9:16", "sha256": "a" * 64, "size": 1,
    }).status_code == 404


def test_admin_credit_idempotency_reversal_and_csrf(rig, tmp_path):
    password = "local-test-password"
    salt = b"simulated-salt"
    hashed = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()
    (tmp_path / "admin-password.json").write_text(json.dumps({"salt": salt.hex(), "hash": hashed}))
    admin = TestClient(create_admin_app(rig.store, tmp_path, rig.video))
    path = f"/api/video/customers/{rig.owner}"
    assert admin.get(path).status_code == 401
    assert admin.post("/login", json={"password": password}, headers={"x-admin-login": "1"}).status_code == 200
    assert "video-adjust" in admin.get("/").text
    csrf = admin.get("/api/licenses").json()["csrf"]
    body = {"points": 10, "request_id": "confirmed-recharge-1", "operator": "Acceptance", "reason": "Test"}
    assert admin.post(path + "/adjustments", json=body).status_code == 403
    def post(payload):
        return admin.post(path + "/adjustments", json=payload, headers={"x-csrf-token": csrf})
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(post, [body] * 4))
    assert all(r.status_code == 200 and r.json()["available"] == 210 for r in results)
    added = results[0].json()["id"]
    assert post({**body, "points": 20}).status_code == 409
    reverse = {**body, "request_id": "confirmed-reversal-1", "points": 0, "reverse_id": added}
    assert post(reverse).json()["available"] == 200
    assert post(reverse).json()["available"] == 200
    assert post({**reverse, "request_id": "confirmed-reversal-2"}).status_code == 409
    ledger = admin.get(path).json()["ledger"]
    assert ledger[0]["reverses"] == added and ledger[0]["actor"] == "Acceptance" and ledger[0]["reason"] == "Test"
    assert rig.public.get(path).status_code == 404


@pytest.mark.asyncio
async def test_credit_reversal_after_points_have_been_used(env, rig):
    client, *_ = env
    from license_service.video import Adjustment
    task = (await create_job(client, 5)).json()["id"]
    rig.poll()
    receipt = {"width": 1080, "height": 1920, "ratio": "9:16", "duration": 5,
               "sha256": "a" * 64, "size": 1024}
    rig.bridge(f"/jobs/{task}/delivered", method="POST", body=receipt)
    reversal = Adjustment(request_id="spent-reversal-001", operator="QA", reason="Wrong account",
                          reverse_id=rig.owner + ":manual:test-top-up-original")
    for _ in range(2):
        assert rig.video.adjustment(rig.owner, reversal)["available"] == -PRICES[5]
    assert (await create_job(client, 5, number=2)).status_code == 409


@pytest.mark.asyncio
async def test_operator_confirms_unrecoverable_only_once(env, rig):
    client, *_ = env
    task = (await create_job(client, 5)).json()["id"]
    rig.poll()
    from license_service.video import Review
    review = Review(operator="QA", reason="Original asset unavailable")
    for _ in range(2):
        assert rig.video.review(rig.owner, task, review)["status"] == "unavailable"
    assert (await snapshot(client))["available"] == 200
    assert [entry["kind"] for entry in await get(client, "/ledger")].count("release") == 1
    assert (await get(client, f"/jobs/{task}/inputs"))["prompt"].strip() == "edited exact prompt"




def test_streamed_direct_download_uses_only_the_result_url(tmp_path, monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        assert request.headers.get("Authorization") is None
        assert request.headers.get("Cookie") is None
        if request.url.host == "results.invalid":
            return httpx.Response(302, headers={"location": "https://cdn.invalid/video.mp4"})
        return httpx.Response(200, content=b"simulated-result-media")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(media.httpx, "Client", lambda **_: client)
    output = tmp_path / "original.mp4"
    media.download("https://results.invalid/signed?v=1", output)
    assert [request.url.host for request in calls] == ["results.invalid", "cdn.invalid"]
    assert output.read_bytes() == b"simulated-result-media"
    assert not output.with_suffix(".part").exists()


@pytest.mark.asyncio
async def test_legacy_asset_retains_its_saved_spec_in_managed_workbench(env, rig):
    client, configure, _, _, _ = env
    from app.services import ai_video as legacy
    from test_ai_video import generate
    configure(mode="test")
    optimization = (await optimize(client)).json()["id"]
    task = (await generate(client, optimization, 1))["id"]
    await legacy.step_generation(legacy.settings(), legacy.owner_key())
    await legacy.step_generation(legacy.settings(), legacy.owner_key())
    configure(mode="commercial")
    state = await snapshot(client)
    [row] = state["jobs"]
    assert row["id"] == task and row["legacy"]
    assert row["spec"]["duration"] == 5 and row["spec"]["height"] == 1280
    assert (await client.get(row["preview_url"])).content == legacy.asset_path(task).read_bytes()
    assert (await client.get(f"/api/ai-video/jobs/{task}/download")).content == legacy.asset_path(task).read_bytes()
    assert state["available"] == 200  # Local mock credits never enter the managed ledger.
