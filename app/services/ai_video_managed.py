"""Desktop bridge for the authorized cloud ledger and local video delivery."""
from __future__ import annotations

import base64
from collections import defaultdict
import json
import logging
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlencode, urlsplit

from fastapi import HTTPException
import httpx
from sqlalchemy import func, update
from sqlmodel import select

from app import licensing, runtime
from app.ai_video_models import VideoCustomerBinding, VideoLocalDelivery, VideoOptimization, VideoSubmissionOutbox
from app.db import get_session
from app.services import ai_video_media
from app.settings import get_setting

log = logging.getLogger(__name__)
PREFIX = "/v1/ai-video"
INSUFFICIENT_POINTS = "AI 视频积分不足"
ERROR_CODE_HEADER = "X-AI-Video-Error-Code"
INSUFFICIENT_POINTS_CODE = "insufficient_points"
POLL_LIMIT = 50
SPEC = {"width": 1080, "height": 1920, "ratio": "9:16", "resolution": "1080P", "format": "mp4",
        "duration": 5, "durations": [5, 10, 15]}
LOCKS = defaultdict(threading.RLock)
_prefer_local_retry = False
PROBLEMS = {
    "download": "成片暂时无法取回，恢复后将继续查询原任务",
    "storage": "无法写入本机下载目录，恢复后将继续保存",
    "invalid_media": "原任务成片损坏或规格不符，等待核对",
    "validation_pending": "本机 FFmpeg 校验暂未完成，恢复后将继续",
}


def credentials():
    state = licensing.status()
    if not state.get("valid"):
        raise HTTPException(403, "授权未激活或已到期")
    try:
        saved = json.loads(get_setting(licensing.KEY) or "{}")
        if saved["license_id"] == state["license_id"] and state["device_digest"] and saved["credential"]:
            return {"X-License-ID": state["license_id"], "X-Device-ID": state["device_digest"],
                    "Authorization": "Bearer " + saved["credential"]}
    except (TypeError, ValueError, KeyError):
        pass
    raise HTTPException(403, "请重新校验设备授权")


def cloud(path, *, method="GET", body=None, key=None, identity=None):
    root = os.environ.get("AISPACE_VIDEO_SERVICE_URL", licensing.SERVICE_URL).rstrip("/")
    endpoint = urlsplit(root)
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password:
        raise HTTPException(503, "AI 视频服务地址须使用 HTTPS")
    headers = dict(identity or credentials())
    if key:
        headers["Idempotency-Key"] = key
    try:
        response = httpx.request(method, root + PREFIX + path, headers=headers, json=body,
                                 timeout=15, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise HTTPException(503, "AI 视频服务暂不可用，恢复后继续") from exc
    if response.status_code == 413:
        raise HTTPException(413, "参考图上传超过服务限制，请缩小或更换参考图后重试")
    try:
        data = response.json()
    except ValueError as exc:
        raise HTTPException(503, "AI 视频服务暂不可用，恢复后继续") from exc
    if not response.is_success:
        detail = data.get("detail") if isinstance(data, dict) else None
        if method == "POST" and path == "/jobs" and response.status_code == 409 and (
            response.headers.get(ERROR_CODE_HEADER) == INSUFFICIENT_POINTS_CODE or detail == INSUFFICIENT_POINTS
        ):
            raise HTTPException(409, INSUFFICIENT_POINTS, headers={ERROR_CODE_HEADER: INSUFFICIENT_POINTS_CODE})
        raise HTTPException(response.status_code if 400 <= response.status_code <= 599 else 503,
                            detail if isinstance(detail, str) else "AI 视频服务暂无法处理此次请求")
    return data


def snapshot(platform="", identity=None, *, selected=""):
    identity = identity or credentials()
    data = cloud("/workbench?" + urlencode({"platform": platform, "selected": selected}), identity=identity)
    bind_customer(identity, data)
    return data


def bind_customer(identity, data):
    with get_session() as session:
        binding = session.get(VideoCustomerBinding, identity["X-License-ID"])
        if binding is None:
            session.add(VideoCustomerBinding(license_id=identity["X-License-ID"], customer_id=data["customer_id"]))
        elif binding.customer_id != data["customer_id"]:
            binding.customer_id = data["customer_id"]
        for license_id in data.get("license_ids", []):
            if not session.get(VideoCustomerBinding, license_id):
                session.add(VideoCustomerBinding(license_id=license_id, customer_id=data["customer_id"]))
        session.commit()


def customer(identity=None, *, refresh=False):
    identity = identity or credentials()
    if not refresh:
        with get_session() as session:
            binding = session.get(VideoCustomerBinding, identity["X-License-ID"])
            if binding:
                return binding.customer_id
    return snapshot(identity=identity)["customer_id"]


def legacy_owners(session, owner):
    from app.services.ai_video import legacy_owner
    ids = session.exec(select(VideoCustomerBinding.license_id).where(
        VideoCustomerBinding.customer_id == owner,
    )).all()
    return {legacy_owner(license_id) for license_id in ids}


def post_outbox(key, owner, body, identity):
    payload = json.dumps(body, sort_keys=True, ensure_ascii=False)
    with LOCKS[key], get_session() as session:
        row = session.get(VideoSubmissionOutbox, key)
        if row and (row.owner != owner or row.payload != payload):
            raise HTTPException(409, "提交编号已用于其他内容")
        if row is None:
            pending = session.exec(select(VideoSubmissionOutbox).where(
                VideoSubmissionOutbox.owner == owner, VideoSubmissionOutbox.receipt_id == "",
                VideoSubmissionOutbox.error == "",
            )).all()
            if any(json.loads(item.payload)["optimization_id"] == body["optimization_id"] for item in pending):
                raise HTTPException(409, "原提交仍在核对，请先查看生成记录")
            row = VideoSubmissionOutbox(key=key, owner=owner, payload=payload, created=time.time())
            session.add(row)
            session.commit()
        if row.receipt_id:
            return {"id": row.receipt_id, "replayed": True}
        if row.error:
            if row.error_status == 409 and row.error == INSUFFICIENT_POINTS:
                raise HTTPException(409, row.error, headers={ERROR_CODE_HEADER: INSUFFICIENT_POINTS_CODE})
            raise HTTPException(row.error_status, row.error)
        try:
            receipt = cloud("/jobs", method="POST", body=body, key=key, identity=identity)
        except HTTPException as exc:
            if exc.status_code not in {400, 404, 409, 413, 422}:
                return {"id": "", "status": "submission_pending"}
            row.error, row.error_status = exc.detail, exc.status_code
            session.commit()
            raise
        row.receipt_id = receipt["id"]
        session.commit()
        return receipt


def restored_optimization(owner, task_id, original):
    # A replacement machine can recover the originals from the customer task.
    optimization_id = task_id + "-restore"
    with LOCKS[task_id], get_session() as session:
        row = session.get(VideoOptimization, optimization_id)
        if not row:
            row = VideoOptimization(id=optimization_id, owner=owner, platform=original["platform"],
                mode=original["mode"], description=original["description"], prompt=original["prompt"],
                template_version=original["template_version"], reference=base64.b64decode(original["reference"]))
            session.add(row)
            session.commit()
    return optimization_id


def owned_delivery(session, owner, task_id):
    row = session.get(VideoLocalDelivery, task_id)
    return row if row and row.owner == owner else None


def path_is_current(row):
    if not row or not row.sha256:
        return False
    try:
        info = Path(row.path).stat()
        return info.st_size == row.size and info.st_mtime_ns == row.mtime_ns
    except OSError:
        return False


def local_path(task_id):
    owner = customer()
    with get_session() as session:
        row = owned_delivery(session, owner, task_id)
        if not path_is_current(row):
            raise HTTPException(404, "本机成片暂不可用，请重新取回原任务")
        return Path(row.path)


def target_path(owner, task_id):
    root = get_setting("download_dir", runtime.cfg.engine.media_dir) or runtime.cfg.engine.media_dir
    return Path(root).resolve() / "AiSpaceKit AI 视频" / owner / (task_id + ".mp4")


def get_or_request_delivery(session, owner, job):
    row = owned_delivery(session, owner, job["id"])
    if not row:
        row = VideoLocalDelivery(id=job["id"], owner=owner, path=str(target_path(owner, job["id"])),
                                 duration=job["spec"]["duration"])
        session.add(row)
    return row


def deliver(owner, job, identity, *, force=False):
    task_id = job["id"]
    with LOCKS[task_id], get_session() as session:
        row = get_or_request_delivery(session, owner, job)
        if not force and row.next_attempt > time.time():
            return
        valid = path_is_current(row)
        if not valid:
            destination = target_path(owner, task_id)
            if row.path != str(destination):
                row.path = str(destination)
        # Keep an interrupted attempt discoverable even if the cloud accepts the receipt before we get it.
        row.next_attempt = time.time()
        session.commit()
        temporary_dir = Path(runtime.cfg.db_path).resolve().parent / "ai-video-private" / "incoming"
        source = temporary_dir / (task_id + ".mp4")
        try:
            if not valid:
                row.sha256 = ""
                row.acknowledged = False
                session.commit()
                temporary_dir.mkdir(parents=True, exist_ok=True)
                if not source.is_file():
                    try:
                        address = cloud(f"/jobs/{task_id}/asset", identity=identity)
                        ai_video_media.download(address["url"], source)
                    except (httpx.HTTPError, HTTPException, ValueError) as exc:
                        raise ai_video_media.DeliveryPending("download", PROBLEMS["download"]) from exc
                target = Path(row.path)
                row.sha256 = ai_video_media.verify_and_save(source, target, row.duration)
                stat = target.stat()
                row.size, row.mtime_ns = stat.st_size, stat.st_mtime_ns
                session.commit()
                source.unlink(missing_ok=True)
            if not row.acknowledged:
                cloud(f"/jobs/{task_id}/delivered", method="POST", identity=identity,
                      body={"width": 1080, "height": 1920, "ratio": "9:16", "duration": row.duration,
                            "sha256": row.sha256, "size": row.size})
                row.acknowledged = True
            row.problem = ""
        except (ai_video_media.DeliveryPending, OSError) as exc:
            row.problem = exc.code if isinstance(exc, ai_video_media.DeliveryPending) else "storage"
            if row.problem == "invalid_media":
                try:
                    source.unlink(missing_ok=True)
                except OSError:
                    row.problem = "storage"
            try:
                cloud(f"/jobs/{task_id}/problem", method="POST", body={"code": row.problem}, identity=identity)
            except HTTPException:
                pass
        except HTTPException:
            # A validated local file and its digest remain durable if ACK times out.
            row.problem = ""
        row.next_attempt = 0 if row.acknowledged and not row.problem else time.time() + 20
        session.commit()


def recheck(owner, job, identity):
    task_id = job["id"]
    with LOCKS[task_id], get_session() as session:
        row = get_or_request_delivery(session, owner, job)
        if path_is_current(row):
            ffmpeg = ai_video_media.find_ffmpeg()
            if not ffmpeg:
                return
            try:
                if ai_video_media.media_info(ffmpeg, Path(row.path), row.duration) == (1080, 1920, True):
                    return
            except (ai_video_media.DeliveryPending, OSError):
                return
        row.sha256, row.acknowledged, row.next_attempt = "", False, time.time()
        session.commit()
        deliver(owner, job, identity, force=True)


def decoration(owner, job):
    with get_session() as session:
        row = owned_delivery(session, owner, job["id"])
        local = path_is_current(row) and job["status"] in {"delivery", "ready"}
        error = PROBLEMS.get(row.problem, "") if row else ""
        updated = str(row.mtime_ns) if local else ""
        recovering = bool(row and job["status"] in {"delivery", "ready"} and
                          (not local or not row.acknowledged or row.problem))
        if recovering and not row.next_attempt:
            session.exec(update(VideoLocalDelivery).where(
                VideoLocalDelivery.id == row.id, VideoLocalDelivery.owner == owner,
                VideoLocalDelivery.next_attempt == 0, VideoLocalDelivery.mtime_ns == row.mtime_ns,
            ).values(next_attempt=time.time()))
            session.commit()
    task_id = job["id"]
    return {**job, "preview_url": f"/api/ai-video/jobs/{task_id}/preview" if local else "",
            "local_saved": local, "local_recovering": recovering, "updated_at": job["updated_at"] + updated,
            "downloadable": local or job["status"] in {"delivery", "ready"},
            "error": job["error"] or error or ("成片已生成，等待下载到本机" if not local and job["status"] == "ready" else "")}


def submission_status(owner, platform, *, include_error=False):
    query = select(VideoSubmissionOutbox.error).where(
        VideoSubmissionOutbox.owner == owner,
    )
    matches_platform = func.json_extract(VideoSubmissionOutbox.payload, "$.platform") == platform
    with get_session() as session:
        pending = session.exec(query.where(VideoSubmissionOutbox.receipt_id == "",
                                         VideoSubmissionOutbox.error == "", matches_platform).limit(1)).first() is not None
        error = (session.exec(query.where(matches_platform).order_by(VideoSubmissionOutbox.created.desc())
                              .limit(1)).first() if include_error else "")
    return {"submission_pending": pending, "submission_error": error or ""}


def workbench(platform, selected=""):
    identity = credentials()
    snap = snapshot(platform, identity, selected=selected)
    snap.pop("license_ids", None)
    return {**snap, "enabled": True, "test": False, "managed": True, "spec": SPEC,
            "reason": "" if snap["generation_available"] else "视频生成服务尚未开通",
            "publish_available": True, **submission_status(snap["customer_id"], platform, include_error=True),
            "jobs": [decoration(snap["customer_id"], job) for job in snap["jobs"]]}


def records(platform, before, limit):
    data = cloud("/records?" + urlencode({"platform": platform, "before": before, "limit": limit}))
    owner = data["customer_id"]
    return owner, [decoration(owner, job) for job in data["jobs"]]


def status(platform, ids):
    data = cloud("/status?" + urlencode({"platform": platform, "id": ids}, doseq=True))
    owner = data["customer_id"]
    return {**data, **submission_status(owner, platform),
            "jobs": [decoration(owner, job) for job in data["jobs"]]}


def job_detail(task_id, identity):
    try:
        return cloud(f"/jobs/{task_id}", identity=identity)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
    return {"customer_id": customer(identity), "job": None}


def step(before=""):
    global _prefer_local_retry

    identity = credentials()
    snap = cloud("/pending?" + urlencode({"before": before}) if before else "/pending", identity=identity)
    bind_customer(identity, snap)
    owner = snap["customer_id"]
    with get_session() as session:
        pending = [(r.key, json.loads(r.payload)) for r in session.exec(select(VideoSubmissionOutbox).where(
            VideoSubmissionOutbox.owner == owner, VideoSubmissionOutbox.receipt_id == "",
            VideoSubmissionOutbox.error == "",
        )).all()]
    for key, payload in pending:
        try:
            post_outbox(key, owner, payload, identity)
        except HTTPException:
            pass
    new_job = None
    if snap["jobs"]:
        with get_session() as session:
            scheduled = set(session.exec(select(VideoLocalDelivery.id).where(
                VideoLocalDelivery.owner == owner, VideoLocalDelivery.next_attempt > 0,
                VideoLocalDelivery.id.in_([job["id"] for job in snap["jobs"]]),
            )).all())
        new_job = next((job for job in snap["jobs"] if job["id"] not in scheduled), None)

    # Alternate when both queues can run. Local retries include receipts already accepted by the cloud.
    retry_ids = []
    if _prefer_local_retry or new_job is None:
        with get_session() as session:
            retry_ids = session.exec(select(VideoLocalDelivery.id).where(
                VideoLocalDelivery.owner == owner, VideoLocalDelivery.next_attempt > 0,
                VideoLocalDelivery.next_attempt <= time.time(),
            ).order_by(VideoLocalDelivery.next_attempt, VideoLocalDelivery.id).limit(POLL_LIMIT)).all()
    if retry_ids:
        _prefer_local_retry = False
        retry = cloud("/pending?" + urlencode({"id": retry_ids}, doseq=True), identity=identity)
        if retry["customer_id"] != owner:
            return ""
        jobs = {job["id"]: job for job in retry["jobs"]}
        for task_id in retry_ids:
            if task_id in jobs:
                deliver(owner, jobs[task_id], identity)
                return before if new_job is not None else snap["next_cursor"]
            with LOCKS[task_id], get_session() as session:
                row = owned_delivery(session, owner, task_id)
                if row and row.next_attempt <= time.time():
                    row.next_attempt = 0
                    session.commit()
    if new_job is not None:
        _prefer_local_retry = True
        deliver(owner, new_job, identity)
        return before
    return snap["next_cursor"]
