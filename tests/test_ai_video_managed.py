"""Offline contract tests for managed AI video, using real SQLite and FFmpeg."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from urllib.parse import urlsplit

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
from license_service.video import Adjustment, VideoService
from test_ai_video import env, get, headers, optimize, snapshot

PRICES = {5: 7, 10: 12, 15: 16}
DIRECT_DOWNLOAD = media.download
DESKTOP_CLOUD = managed.cloud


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
        return self.video.adjustment(owner, Adjustment(points=points, request_id=request,
                                                        reason="QA fixture", operator="tester"))

    def reverse_initial_credit(self):
        return self.video.adjustment(self.owner, Adjustment(
            request_id="reverse-initial-credit", reverse_id=self.owner + ":manual:test-top-up-original",
            reason="QA fixture", operator="tester",
        ))

    def use_http_bridge(self, monkeypatch, *, legacy=False):
        creates = []

        def request(method, url, *, json, headers, **kwargs):
            if url.startswith(compshare.HOST):
                return self.sim.request(method, url, json=json, headers=headers, **kwargs)
            response = self.public.request(method, url, json=json, headers=headers)
            if method == "POST" and urlsplit(url).path == "/v1/ai-video/jobs":
                creates.append((headers["Idempotency-Key"], response))
                if legacy:
                    response.headers.pop("X-AI-Video-Error-Code", None)
            return response

        monkeypatch.setattr(managed, "cloud", DESKTOP_CLOUD)
        monkeypatch.setattr(managed.httpx, "request", request)
        return creates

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


def make_media(tmp_path, duration, size="1088x1920", sar="1", *, audio_duration=None):
    output = tmp_path / f"asset-{duration}-{size}.mp4"
    audio = ["-f", "lavfi", "-i", f"anullsrc=d={audio_duration}", "-c:a", "aac"] if audio_duration else []
    subprocess.run([media.find_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"color=c=blue:s={size}:r=24:d={duration}", *audio,
                    "-vf", f"setsar={sar}", "-c:v", "libx264",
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


def reject_create_at_proxy(rig, monkeypatch, body, content_type):
    calls = []

    def request(method, url, *, json, headers, **kwargs):
        if url.startswith(compshare.HOST):
            return rig.sim.request(method, url, json=json, headers=headers, **kwargs)
        path = urlsplit(url).path
        if method == "POST" and path == "/v1/ai-video/jobs":
            calls.append(headers["Idempotency-Key"])
            return httpx.Response(413, content=body, headers={"content-type": content_type})
        return rig.public.request(method, url, json=json, headers=headers)

    monkeypatch.setattr(managed, "cloud", DESKTOP_CLOUD)
    monkeypatch.setattr(managed.httpx, "request", request)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(("body", "content_type"), [
    (b"<html><h1>413 Request Entity Too Large</h1></html>", "text/html"),
    (b'{"detail":"Payload Too Large"}', "application/json"),
    (b"", "text/plain"),
], ids=["html", "json", "empty"])
async def test_proxy_413_stops_outbox_retries(env, rig, monkeypatch, body, content_type):
    client, *_ = env
    calls = reject_create_at_proxy(rig, monkeypatch, body, content_type)
    opt = (await optimize(client, image=True)).json()["id"]
    response = await create_job(client, 5, opt=opt)
    for _ in range(2):
        rig.now += 100
        await asyncio.to_thread(managed.step)
    replay = await create_job(client, 5, opt=opt)
    assert len(calls) == 1
    assert response.status_code == replay.status_code == 413
    assert "缩小或更换参考图" in response.json()["detail"]
    state = await snapshot(client)
    assert not state["submission_pending"] and not state["jobs"]
    assert (state["available"], state["frozen"]) == (200, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["current", "legacy-cloud", "legacy-outbox"])
async def test_insufficient_points_rejection_can_be_resubmitted_after_credit(env, rig, monkeypatch, source):
    client, *_ = env
    rig.reverse_initial_credit()
    opt = (await optimize(client)).json()["id"]
    code_header = "X-AI-Video-Error-Code"
    if source != "legacy-outbox":
        creates = rig.use_http_bridge(monkeypatch, legacy=source == "legacy-cloud")
    first = await create_job(client, 5, opt=opt)
    assert first.status_code == 409 and first.json() == {"detail": "AI 视频积分不足"}
    if source == "legacy-outbox":
        assert code_header not in first.headers
        creates = rig.use_http_bridge(monkeypatch)
    else:
        assert first.headers[code_header] == "insufficient_points"
        assert len(creates) == 1
        assert creates[0][1].headers.get(code_header) == (
            "insufficient_points" if source == "current" else None
        )
    state = await snapshot(client)
    assert (state["available"], state["frozen"]) == (0, 0)
    assert not state["jobs"] and not state["submission_pending"]
    assert not [entry for entry in await get(client, "/ledger") if entry["kind"] == "freeze"]
    assert not rig.sim.requests

    rig.credit(rig.owner, 10, "test-retry-top-up")
    call_count = len(creates)
    cached = await create_job(client, 5, opt=opt)
    assert cached.status_code == 409 and cached.json() == first.json()
    assert cached.headers[code_header] == "insufficient_points"
    assert len(creates) == call_count
    retry = await create_job(client, 5, opt=opt, number=2)
    assert retry.status_code == 202
    task = retry.json()["id"]
    state = await snapshot(client)
    assert (state["available"], state["frozen"]) == (3, 7)
    assert [job["id"] for job in state["jobs"]] == [task]
    assert len([entry for entry in await get(client, "/ledger") if entry["kind"] == "freeze"]) == 1
    rig.poll(count=1)
    assert len(rig.sim.jobs) == 1


@pytest.mark.asyncio
async def test_operator_cannot_release_during_unknown_create_replay(env, rig, monkeypatch):
    import threading

    from license_service.video import Review

    client, *_ = env
    task = (await create_job(client, 5)).json()["id"]
    rig.sim.lost_once = True
    rig.poll(count=1)
    entered, resume = threading.Event(), threading.Event()

    def delay_receipt(method, url, **kwargs):
        response = rig.sim.request(method, url, **kwargs)
        if method == "POST":
            entered.set()
            assert resume.wait(10)
        return response

    monkeypatch.setattr(compshare.httpx, "request", delay_receipt)
    worker = asyncio.create_task(asyncio.to_thread(rig.video.process_next))
    review = Review(operator="QA", reason="尝试退回原任务积分")
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        assert [request[0] for request in rig.sim.requests] == ["POST", "POST"]
        with rig.store.connect() as db:
            claimed = rig.video.job(db, rig.owner, task)
        rig.now += 61
        assert not rig.video.process_next()
        with pytest.raises(HTTPException) as rejected:
            rig.video.review(rig.owner, task, review)
        assert rejected.value.status_code == 409
        state = await snapshot(client)
        assert (state["available"], state["frozen"]) == (193, 7)
    finally:
        resume.set()
        await worker
    with rig.store.connect() as db:
        row = rig.video.job(db, rig.owner, task)
        assert row["upstream_id"] == "upstream-" + row["upstream_key"]
        assert row["status"] == "generating"
    rig.video.record_poll(claimed, "generating", upstream_id=row["upstream_id"], delay=0)
    assert [r[2]["Idempotency-Key"] for r in rig.sim.requests if r[0] == "POST"] == [row["upstream_key"]] * 2
    assert len(rig.sim.jobs) == 1
    rig.sim.status = "failed"
    rig.poll()
    for _ in range(2):
        with pytest.raises(HTTPException) as terminal:
            rig.video.review(rig.owner, task, review)
        assert terminal.value.status_code == 409
    assert [r["kind"] for r in await get(client, "/ledger")].count("release") == 1
    assert (await snapshot(client))["available"] == 200


@pytest.mark.asyncio
async def test_unknown_create_after_retry_window_can_link_original(env, rig):
    from license_service.video import Review

    client, *_ = env
    task = (await create_job(client, 5)).json()["id"]
    rig.sim.lost_once = True
    rig.poll(count=1)
    rig.now += 901
    assert rig.video.process_next()
    assert not rig.video.process_next()
    review = Review(operator="QA", reason="核对原任务")
    with pytest.raises(HTTPException) as rejected:
        rig.video.review(rig.owner, task, review)
    assert rejected.value.status_code == 409
    assert (await snapshot(client))["frozen"] == 7
    upstream_id = next(iter(rig.sim.jobs.values()))[0]
    receipt = review.model_copy(update={"upstream_id": upstream_id})
    for _ in range(2):
        assert rig.video.review(rig.owner, task, receipt)["status"] == "uncertain"
    rig.sim.status = "failed"
    rig.poll()
    assert (await snapshot(client))["frozen"] == 0
    assert [entry["kind"] for entry in await get(client, "/ledger")].count("release") == 1
    assert [request[0] for request in rig.sim.requests] == ["POST", "GET"]


@pytest.mark.asyncio
async def test_nginx_jobs_limit_accepts_local_reference_over_one_mib(env, rig, tmp_path, monkeypatch):
    from io import BytesIO
    import random
    import socket

    from PIL import Image
    import uvicorn

    nginx = os.environ.get("AISPACE_TEST_NGINX") or shutil.which("nginx")
    if not nginx:
        pytest.skip("Set AISPACE_TEST_NGINX to an nginx executable")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    service_port = listener.getsockname()[1]
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        proxy_port = free.getsockname()[1]
    example = Path(__file__).resolve().parents[1] / "license_service/nginx-ai-video-jobs.conf.example"
    location = example.read_text(encoding="utf-8").replace("127.0.0.1:8088", f"127.0.0.1:{service_port}")
    (tmp_path / "logs").mkdir()
    (tmp_path / "temp").mkdir()
    (tmp_path / "nginx.conf").write_text(f"""
        daemon off;
        master_process off;
        events {{}}
        http {{
            client_max_body_size 1m;
            server {{
                listen 127.0.0.1:{proxy_port};
                {location}
                location / {{ proxy_pass http://127.0.0.1:{service_port}; }}
            }}
        }}
    """, encoding="utf-8")
    command = [nginx, "-p", "./", "-c", "nginx.conf"]
    subprocess.run([*command, "-t"], cwd=tmp_path, check=True, timeout=10)
    server = uvicorn.Server(uvicorn.Config(rig.public.app, lifespan="off", log_level="warning"))
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    proxy = subprocess.Popen(command, cwd=tmp_path)
    origin = f"http://127.0.0.1:{proxy_port}"
    client, *_ = env
    bridge = rig.bridge
    submissions = []

    def submit_through_proxy(path, *, method="GET", body=None, key=None, identity=None):
        if path != "/jobs" or method != "POST":
            return bridge(path, method=method, body=body, key=key, identity=identity)
        with httpx.Client(trust_env=False) as http:
            request = http.build_request(method, origin + "/v1/ai-video/jobs",
                                         headers={**identity, "Idempotency-Key": key}, json=body)
            response = http.send(request)
        submissions.append((len(body["reference"]), request.content, response.status_code))
        assert response.status_code == 202, response.text
        return response.json()

    monkeypatch.setattr(managed, "cloud", submit_through_proxy)
    try:
        async with httpx.AsyncClient(trust_env=False) as http:
            async with asyncio.timeout(12):
                while True:
                    try:
                        if (await http.get(origin + "/health")).status_code == 200:
                            break
                    except httpx.ConnectError:
                        pass
                    assert proxy.poll() is None
                    await asyncio.sleep(.05)
            pixels = random.Random(19).randbytes(720 * 1280 * 3)
            image = Image.frombytes("RGB", (720, 1280), pixels)
            raw = BytesIO()
            image.save(raw, "PNG")
            optimized = await client.post("/api/ai-video/optimize", data={
                "platform": "douyin", "mode": "image_to_video", "description": "本机大图验收",
            }, files={"image": ("large.png", raw.getvalue(), "image/png")})
            assert optimized.status_code == 200, optimized.text
            created = await create_job(client, 5, opt=optimized.json()["id"])
            assert created.status_code == 202 and created.json()["id"]
            [(encoded_size, payload, status)] = submissions
            assert 1024**2 < encoded_size < 4 * 1024**2
            print(f"reference_base64={encoded_size} request_body={len(payload)} create_status={status}")
            other = await http.post(origin + "/v1/ai-video/status", content=payload)
            assert other.status_code == 413 and "text/html" in other.headers["content-type"]

            # Exercise the cloud contract separately from the desktop's smaller JPEG output.
            large_job = json.loads(payload)
            jpeg = base64.b64decode(large_job["reference"])
            app_segment = b"\xff\xef\xff\xff" + bytes(65_533)
            large_job["reference"] = base64.b64encode(jpeg[:2] + app_segment * 268 + jpeg[2:]).decode("ascii")
            large_job["optimization_id"] = "synthetic-large-reference"
            maximum = 25 * 1024 * 1024
            large_body = json.dumps(large_job).encode("utf-8")
            assert 5 * 1024 * 1024 < len(large_body) < maximum
            large_body = large_body.ljust(maximum, b" ")
            job_url = origin + "/v1/ai-video/jobs"
            create_headers = {**rig.ident, **headers(2), "Content-Type": "application/json"}
            accepted = await http.post(job_url, content=large_body, headers=create_headers)
            assert accepted.status_code == 202, accepted.text[:300]
            assert accepted.json()["id"] != created.json()["id"]

            over_limit = await http.post(job_url, content=large_body + b" ", headers=create_headers)
            assert over_limit.status_code == 413
            assert (await snapshot(client))["frozen"] == 14
            assert not rig.sim.requests
    finally:
        proxy.terminate()
        await asyncio.to_thread(proxy.wait, 10)
        server.should_exit = True
        await asyncio.wait_for(server_task, 6)


@pytest.mark.asyncio
@pytest.mark.parametrize("sar,ordered_seconds,actual_duration,audio_duration,expected", [
    ("0", 5, 5, None, "ready"), ("2", 5, 5, None, "delivery"),
    ("1", 5, 4, None, "ready"), ("1", 10, 4, None, "ready"), ("1", 15, 4, None, "ready"),
    ("1", 5, 5.18, None, "ready"), ("1", 5, 3.95, 6, "delivery"),
])
async def test_native_sar_delivery(env, rig, tmp_path, monkeypatch, sar, ordered_seconds,
                                   actual_duration, audio_duration, expected):
    client, *_ = env
    task = (await create_job(client, ordered_seconds)).json()["id"]
    rig.poll()
    rig.asset = make_media(tmp_path, actual_duration, size="1080x1920", sar=sar, audio_duration=audio_duration)
    ffmpeg = media.find_ffmpeg()
    report = media.ffmpeg_run(ffmpeg, ["-i", str(rig.asset), "-vf", "showinfo",
                                     "-frames:v", "1", "-f", "null", "-"], 15)
    assert f"sar:{sar}/1".encode() in report.stderr
    downloads = []

    def asset_response(request):
        assert str(request.url) == rig.sim.address and "Authorization" not in request.headers
        downloads.append(request.url)
        return httpx.Response(200, content=rig.asset.read_bytes())

    direct = httpx.Client(transport=httpx.MockTransport(asset_response), follow_redirects=False)
    monkeypatch.setattr(media.httpx, "Client", lambda **_: direct)
    monkeypatch.setattr(media, "download", DIRECT_DOWNLOAD)
    managed.step()
    [row] = (await snapshot(client))["jobs"]
    assert row["status"] == expected
    if expected == "ready":
        assert row["local_saved"] and row["billing"] == "consume"
        saved = managed.local_path(task)
        assert media.media_info(ffmpeg, saved) == (1080, 1920, True)
        if sar == "1":
            assert saved.read_bytes() == rig.asset.read_bytes()
        assert (await client.get(row["preview_url"])).content == saved.read_bytes()
        managed.step()
        ledger = await get(client, "/ledger")
        assert len(downloads) == 1
        assert [entry["kind"] for entry in ledger].count("consume") == 1
    else:
        assert row["delivery_problem"] == "invalid_media" and not row["local_saved"]
        assert all(entry["kind"] != "consume" for entry in await get(client, "/ledger"))


@pytest.mark.asyncio
async def test_due_receipts_share_delivery_rounds_with_continuous_new_results(env, rig, tmp_path, monkeypatch):
    client, *_ = env
    rig.asset = make_media(tmp_path, 5, size="1080x1920")
    old_ids = []
    block_receipts = True

    def bridge(path, **kwargs):
        if block_receipts and path.endswith("/delivered"):
            raise HTTPException(503, "Simulated receipt failure before settlement")
        return rig.bridge(path, **kwargs)

    monkeypatch.setattr(managed, "cloud", bridge)
    cursor = ""
    for number in range(1, 3):
        task_id = (await create_job(client, 5, number=number)).json()["id"]
        old_ids.append(task_id)
        rig.poll(2)
        cursor = managed.step(cursor)
        assert managed.local_path(task_id).is_file()
    assert (await snapshot(client))["frozen"] == 2 * PRICES[5]

    rig.now += 20
    block_receipts = False
    new_ids, settled_by_round = [], []
    for number in range(3, 7):
        new_ids.append((await create_job(client, 5, number=number)).json()["id"])
        rig.poll(2)
        cursor = managed.step(cursor)
        settled_by_round.append({entry["task_id"] for entry in await get(client, "/ledger")
                                 if entry["kind"] == "consume"})

    assert old_ids[0] in settled_by_round[1]
    assert settled_by_round[1].intersection(new_ids)
    assert set(old_ids) <= settled_by_round[3]
    assert len(settled_by_round[3].intersection(new_ids)) >= 2

    for _ in range(2):
        cursor = managed.step(cursor)
    all_ids = sorted(old_ids + new_ids)
    assert sorted(target.stem for _, target in rig.local_downloads) == all_ids
    assert sorted(entry["task_id"] for entry in await get(client, "/ledger")
                  if entry["kind"] == "consume") == all_ids
    assert (await snapshot(client))["frozen"] == 0


@pytest.mark.asyncio
async def test_slow_delivery_backoff_and_receipt_survive_restart(env, rig, tmp_path, monkeypatch):
    client, _, _, _, desktop_db = env
    older = (await create_job(client, 5)).json()["id"]
    rig.now += 1
    newer = (await create_job(client, 5, number=2)).json()["id"]
    rig.poll(4)
    rig.asset = make_media(tmp_path, 5, size="1080x1920")
    attempts = []
    lose_receipt = True

    def download(url, target):
        attempts.append(target.stem)
        if target.stem == newer and attempts.count(newer) == 1:
            rig.now += 25
            raise httpx.ReadTimeout("Slow simulated download")
        rig.download(url, target)

    def bridge(path, **kwargs):
        nonlocal lose_receipt
        result = rig.bridge(path, **kwargs)
        if path == f"/jobs/{older}/delivered" and lose_receipt:
            lose_receipt = False
            raise HTTPException(503, "Receipt response lost after settlement")
        return result

    monkeypatch.setattr(media, "download", download)
    monkeypatch.setattr(managed, "cloud", bridge)
    managed.step()
    failed_at = rig.now
    assert attempts == [newer]
    rig.restart_cloud()
    init_db(desktop_db)
    managed.step()
    assert attempts == [newer, older]
    assert managed.local_path(older).is_file()
    rig.restart_cloud()
    init_db(desktop_db)
    rig.now = failed_at + 19
    managed.step()
    assert attempts == [newer, older]
    from app.ai_video_models import VideoLocalDelivery
    from app.db import get_session
    rig.now = failed_at + 20
    for _ in range(3):
        managed.step()
    with get_session() as session:
        assert session.get(VideoLocalDelivery, older).acknowledged
        assert session.get(VideoLocalDelivery, newer).acknowledged
    assert attempts == [newer, older, newer]
    ledger = await get(client, "/ledger")
    assert sorted(e["task_id"] for e in ledger if e["kind"] == "consume") == sorted([older, newer])


@pytest.mark.asyncio
async def test_poll_skips_history_and_records_page_by_customer_platform(env, rig, monkeypatch):
    import base64
    from contextlib import contextmanager
    import sqlite3

    client, _, _, license_state, _ = env
    reference = base64.b64encode(b"\xff\xd8\xff" + b"x" * 150_000).decode()
    payload = json.dumps({"mode": "image_to_video", "reference": reference})
    records = [(f"{index:032x}", rig.owner, "douyin") for index in range(1, 61)]
    records += [("a" * 32, rig.owner, "xhs"), ("b" * 32, rig.other_owner, "douyin")]
    with rig.store.connect() as db:
        db.executemany("""
            INSERT INTO video_jobs (id, customer_id, request_key, input_hash, upstream_key, platform,
                input, title, duration, resolution, ratio, points, status, created, updated)
            VALUES (?, ?, ?, '', ?, ?, ?, 'History', 5, '1080P', '9:16', 7, 'ready', ?, ?)
        """, [(i, owner, i, i, platform, payload, rig.now, rig.now) for i, owner, platform in records])
        # Test both a tied timestamp and a boundary that would round in an ISO display string.
        fractional_id = f"{41:032x}"
        db.execute("UPDATE video_jobs SET created=? WHERE customer_id=? AND platform=? AND id>=?",
                   (rig.now + 0.00000025, rig.owner, "douyin", fractional_id))

    queries = []
    connect = rig.store.connect

    @contextmanager
    def observe_poll():
        with connect() as db:
            db.set_trace_callback(queries.append)
            db.set_authorizer(lambda op, table, column, *_:
                sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_READ and table == "video_jobs" and column == "input"
                else sqlite3.SQLITE_OK)
            yield db

    with monkeypatch.context() as patch:
        patch.setattr(rig.store, "connect", observe_poll)
        managed.step()
    job_queries = [query for query in queries if "video_jobs" in query]
    assert len(job_queries) == 1 and "LIMIT" in job_queries[0]
    assert "status = 'delivery'" in job_queries[0]

    seen, cursor = [], None
    while True:
        params = {"platform": "douyin"}
        if cursor:
            params["before"] = cursor
        response = await client.get("/api/ai-video/records", params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        assert 0 < len(page["jobs"]) <= 20
        assert all(row["mode"] == "image_to_video" for row in page["jobs"])
        seen.extend(row["id"] for row in page["jobs"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    expected = sorted((i for i, owner, platform in records if (owner, platform) == (rig.owner, "douyin")),
                      reverse=True)
    assert seen == expected
    rig.bind_desktop(license_state, rig.other)
    other_page = await get(client, "/records?platform=douyin")
    assert [row["id"] for row in other_page["jobs"]] == ["b" * 32]
    assert not (await get(client, "/status?platform=douyin&id=" + fractional_id))["jobs"]
    rig.bind_desktop(license_state, rig.ident)
    assert [row["id"] for row in (await get(client, "/records?platform=xhs"))["jobs"]] == ["a" * 32]
    active = (await create_job(client, 5, image=True)).json()["id"]
    rig.poll(1)
    with monkeypatch.context() as patch:
        patch.setattr(rig.store, "connect", observe_poll)
        assert rig.video.process_next()
        response = await client.get("/api/ai-video/status", params={"platform": "douyin", "id": active})
        assert response.status_code == 200, response.text
        assert [(row["id"], row["status"]) for row in response.json()["jobs"]] == [(active, "delivery")]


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
    assert body["model"] == "MiniMax-H3" and body["aigc_watermark"] is False and not body["use_context_ir"]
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
    assert media.media_info(media.find_ffmpeg(), path) == (1080, 1920, True)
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
async def test_formal_half_point_quotes_settle_and_release_once(env, rig, tmp_path, monkeypatch):
    client, *_ = env
    rig.video.prices = None
    for duration, points in ((5, "2.5"), (10, "5"), (15, "7.5")):
        monkeypatch.setenv(f"AISPACE_VIDEO_POINTS_{duration}S", points)
    assert (await snapshot(client))["quotes"] == {"5": 2.5, "10": 5, "15": 7.5}
    assert (await create_job(client, 5, price=2.75)).status_code == 422
    opted = (await optimize(client)).json()["id"]
    submitted = await create_job(client, 5, opt=opted, price=2.5)
    assert submitted.status_code == 202, submitted.text
    delivered = submitted.json()["id"]
    assert (await create_job(client, 5, opt=opted, price=2.5)).json()["id"] == delivered
    snapshot_with_freeze = await snapshot(client)
    assert (snapshot_with_freeze["available"], snapshot_with_freeze["frozen"]) == (197.5, 2.5)
    rig.poll()
    rig.asset = await asyncio.to_thread(make_media, tmp_path, 5)
    await asyncio.to_thread(managed.step)

    failed = await create_job(client, 15, number=2, price=7.5)
    assert failed.status_code == 202, failed.text
    snapshot_with_freeze = await snapshot(client)
    assert (snapshot_with_freeze["available"], snapshot_with_freeze["frozen"]) == (190, 7.5)
    rig.restart_cloud()
    rig.video.prices = None
    rig.sim.status = "failed"
    rig.poll()
    rig.poll()
    finished = await snapshot(client)
    assert (finished["available"], finished["frozen"]) == (197.5, 0)
    ledger = await get(client, "/ledger")
    assert [entry["points"] for entry in ledger if entry["kind"] == "consume"] == [2.5]
    assert [entry["points"] for entry in ledger if entry["kind"] == "release"] == [7.5]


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
