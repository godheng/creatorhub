"""AI video workbench routes. Commercial providers remain gated."""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import re
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import tuple_
from sqlmodel import select

from app.agent.providers import ModelError
from app.ai_video_models import VideoGeneration, VideoLedgerEntry, VideoOptimization, VideoPublication
from app.db import get_session
from app.services import ai_video as video, ai_video_managed as managed
from app.submissions import submit_once

router = APIRouter(prefix="/api/ai-video")
RECORDS_PAGE = 20


class GenerationIn(BaseModel):
    platform: str
    optimization_id: str
    prompt: str = Field(min_length=1, max_length=8000)
    quote_points: int | float = Field(gt=0, le=100000, multiple_of=0.5)
    retry_id: str = ""
    duration: Literal[5, 10, 15] = 5

    @field_validator("quote_points")
    @classmethod
    def normalize_quote_points(cls, points: int | float) -> int | float:
        return int(points) if points == int(points) else points

    @field_validator("prompt")
    @classmethod
    def require_prompt_text(cls, prompt: str) -> str:
        if not prompt.strip():
            raise ValueError("请填写生成提示词")
        return prompt


class PublicationIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    platform: str
    account_id: str
    caption: str = Field(min_length=1, max_length=2200)
    visibility: Literal["public", "friends", "private"]
    confirmed: Literal[True]
    retry_id: str = ""


def _platform(platform: str) -> None:
    if platform not in video.PLATFORMS:
        raise HTTPException(422, "请选择单个发布平台")


def _owner(cfg: video.Settings) -> str:
    if cfg.mode == "commercial":
        return managed.customer()
    owner = video.owner_key()
    if not owner:
        raise HTTPException(403, "授权未激活或已到期")
    if cfg.mode != "test":
        raise HTTPException(503, "AI 视频服务尚未开通")
    return owner


def _job(session, task_id: str, owner: str) -> VideoGeneration:
    task = session.get(VideoGeneration, task_id)
    if not task or task.owner != owner:
        raise HTTPException(404, "视频记录不存在")
    return task


def _legacy_job(session, owner: str, task_id: str) -> VideoGeneration | None:
    row = session.get(VideoGeneration, task_id)
    return row if row and row.owner in managed.legacy_owners(session, owner) else None


def _summary(row: VideoGeneration, published: VideoPublication | None = None) -> dict:
    with get_session() as session:
        settled = session.get(VideoLedgerEntry, row.id + ":settled")
        refund = session.get(VideoLedgerEntry, row.id + ":refund")
        billing = "refunded" if refund else settled.kind if settled else "frozen"
    return {
        "id": row.id, "title": row.title, "mode": row.mode, "platform": row.platform,
        "points": row.points, "status": row.status, "error": row.error, "billing": billing,
        "spec": {**video.SPEC, "resolution": "720p"}, "local_saved": row.status == "ready",
        "downloadable": row.status == "ready",
        "created_at": row.created_at.isoformat() + "Z",
        "publication": _publication(published) if published else None,
        "updated_at": row.updated_at.isoformat() + "Z",
        "preview_url": f"/api/ai-video/jobs/{row.id}/preview" if row.status == "ready" else "",
    }


def _publication(row: VideoPublication) -> dict:
    return {
        "id": row.id, "task_id": row.task_id, "platform": row.platform, "title": row.title,
        "account_name": row.account_name, "status": row.status, "error": row.error,
        "created_at": row.created_at.isoformat() + "Z", "test": True,
    }


def _require_key(request: Request) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{15,127}", request.headers.get("idempotency-key", "")):
        raise HTTPException(422, "缺少提交编号")


@router.get("/workbench")
def workbench(platform: str, selected: str = ""):
    _platform(platform)
    cfg = video.settings()
    if cfg.mode == "commercial":
        try:
            state = managed.workbench(platform, selected)
            with get_session() as session:
                owners = managed.legacy_owners(session, state["customer_id"])
                query = select(VideoGeneration).where(
                    VideoGeneration.owner.in_(owners), VideoGeneration.platform == platform,
                )
                history = session.exec(query.order_by(
                    VideoGeneration.created_at.desc(), VideoGeneration.id.desc()).limit(3)).all()
                if selected and not any(row.id == selected for row in history):
                    history.extend(session.exec(query.where(VideoGeneration.id == selected)).all())
                state["jobs"].extend({**_summary(row), "legacy": True} for row in history)
            state["jobs"] = _ordered_records(state["jobs"])
            state["jobs"] = state["jobs"][:3] + [row for row in state["jobs"][3:] if row["id"] == selected]
            return state
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            return {"enabled": False, "reason": exc.detail, "jobs": [], "spec": managed.SPEC,
                    "publish_available": False}
    owner = video.owner_key()
    if not owner or cfg.mode != "test":
        return {
            "enabled": False, "reason": "AI 视频服务尚未开通" if owner else "请先激活商用设备授权",
            "jobs": [], "spec": video.SPEC, "publish_available": False,
        }
    with get_session() as session:
        if not session.get(VideoLedgerEntry, owner + ":initial"):
            session.rollback()
            video.write_lock(session)
            video.ensure_test_wallet(session, owner, cfg)
            session.commit()
        available, frozen = video.wallet(session, owner)
        jobs = session.exec(select(VideoGeneration).where(
            VideoGeneration.owner == owner, VideoGeneration.platform == platform,
        ).order_by(VideoGeneration.created_at.desc())).all()
        latest = {}
        if jobs:
            publications = session.exec(select(VideoPublication).where(
                VideoPublication.owner == owner, VideoPublication.platform == platform,
            ).order_by(VideoPublication.created_at)).all()
            latest = {entry.task_id: entry for entry in publications}
        return {
            "enabled": True, "test": True, "spec": video.SPEC,
            "reason": "" if cfg.video_model == "mock" else "视频模型尚未开通",
            "generation_available": cfg.video_model == "mock",
            "publish_available": video.test_publish_account(cfg, platform) is not None,
            "quote_points": cfg.quote_points, "available": available, "frozen": frozen,
            "jobs": [_summary(job, latest.get(job.id)) for job in jobs],
        }


def _ordered_records(rows):
    def key(row):
        created = row.get("created_order")
        return (datetime.fromisoformat(row["created_at"]).timestamp() if created is None else created, row["id"])

    return sorted(rows, key=key, reverse=True)


@router.get("/records")
def records(platform: str, before: str = Query("", max_length=80)):
    _platform(platform)
    if before:
        try:
            value, task_id = before.split("/")
            created_order = float(value)
            created = datetime.fromtimestamp(created_order, timezone.utc)
            if not re.fullmatch(r"[0-9a-f]{32}", task_id):
                raise ValueError()
        except (ValueError, OSError, OverflowError) as exc:
            raise HTTPException(422, "生成记录分页位置无效") from exc
    cfg = video.settings()
    limit = RECORDS_PAGE + 1
    if cfg.mode == "commercial":
        owner, jobs = managed.records(platform, before, limit)
    else:
        owner, jobs = _owner(cfg), []
    with get_session() as session:
        owners = managed.legacy_owners(session, owner) if cfg.mode == "commercial" else {owner}
        query = select(VideoGeneration).where(
            VideoGeneration.owner.in_(owners), VideoGeneration.platform == platform,
        )
        if before:
            local_created = created.replace(tzinfo=None)
            if created.timestamp() < created_order:
                query = query.where(VideoGeneration.created_at <= local_created)
            elif created.timestamp() > created_order:
                query = query.where(VideoGeneration.created_at < local_created)
            else:
                query = query.where(tuple_(VideoGeneration.created_at, VideoGeneration.id) < tuple_(local_created, task_id))
        rows = session.exec(query.order_by(VideoGeneration.created_at.desc(), VideoGeneration.id.desc()).limit(limit)).all()
        latest = {}
        if cfg.mode == "test" and rows:
            publications = session.exec(select(VideoPublication).where(
                VideoPublication.owner == owner, VideoPublication.platform == platform,
                VideoPublication.task_id.in_([row.id for row in rows]),
            ).order_by(VideoPublication.created_at)).all()
            latest = {entry.task_id: entry for entry in publications}
        for row in rows:
            item = _summary(row, latest.get(row.id))
            if cfg.mode == "commercial":
                item["legacy"] = True
            jobs.append(item)
    jobs = _ordered_records(jobs)
    page = jobs[:RECORDS_PAGE]
    cursor = ""
    if len(jobs) > RECORDS_PAGE:
        last = page[-1]
        order = last.get("created_order", datetime.fromisoformat(last["created_at"]).timestamp())
        cursor = f"{order}/{last['id']}"
    return {"jobs": page, "next_cursor": cursor}


@router.get("/status")
def status(platform: str, id: list[str] = Query(default=[], max_length=managed.POLL_LIMIT)):
    _platform(platform)
    if video.settings().mode != "commercial":
        raise HTTPException(404, "AI 视频服务尚未开通")
    return managed.status(platform, id)


@router.get("/ledger")
def ledger():
    cfg = video.settings()
    if cfg.mode == "commercial":
        return managed.cloud("/ledger")
    owner = _owner(cfg)
    with get_session() as session:
        rows = session.exec(select(VideoLedgerEntry).where(
            VideoLedgerEntry.owner == owner,
        ).order_by(VideoLedgerEntry.created_at.desc())).all()
        return [
            {"kind": row.kind, "task_id": row.task_id, "points": row.points,
             "created_at": row.created_at.isoformat() + "Z"}
            for row in rows
        ]


@router.post("/optimize")
async def optimize(platform: str = Form(...), mode: video.Mode = Form(...),
                   description: str = Form("", max_length=4000),
                   image: list[UploadFile] | None = File(None)):
    _platform(platform)
    cfg = video.settings()
    owner = await asyncio.to_thread(_owner, cfg)
    description = description.strip()
    reference = b""
    if mode == "text_to_video" and (not description or image):
        raise HTTPException(422, "文生视频须填写描述")
    if mode == "image_to_video":
        if not image or len(image) != 1:
            raise HTTPException(422, "图生视频须选择一张参考图片")
        raw = await image[0].read(video.MAX_IMAGE + 1)
        try:
            reference = await asyncio.to_thread(video.normalize_reference, raw)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    try:
        version, prompt = await video.optimize(cfg, mode, description, reference)
    except video.TemplateError as exc:
        raise HTTPException(503, str(exc)) from exc
    except (ModelError, ValueError) as exc:
        raise HTTPException(502, "提示词优化未完成，请重试") from exc
    if await asyncio.to_thread(_owner, cfg) != owner:
        raise HTTPException(403, "账户已切换，请重新提交素材")
    with get_session() as session:
        row = VideoOptimization(owner=owner, platform=platform, mode=mode, description=description,
                                prompt=prompt, template_version=version, reference=reference)
        session.add(row)
        receipt = {"id": row.id, "prompt": prompt, "template_version": version}
        session.commit()
        return receipt


@router.post("/jobs", status_code=202)
def generate(body: GenerationIn, request: Request):
    _platform(body.platform)
    _require_key(request)
    cfg = video.settings()
    if cfg.mode == "commercial":
        identity = managed.credentials()
        owner = managed.customer(identity, refresh=True)
        with get_session() as session:
            opt = session.get(VideoOptimization, body.optimization_id)
            if not opt or opt.owner != owner or opt.platform != body.platform:
                raise HTTPException(404, "请先在当前平台提交描述或素材")
            payload = {**body.model_dump(), "mode": opt.mode, "description": opt.description,
                       "template_version": opt.template_version,
                       "reference": base64.b64encode(opt.reference).decode("ascii")}
            if body.retry_id and (old := _legacy_job(session, owner, body.retry_id)):
                if old.status not in ("failed", "unavailable") or old.platform != body.platform:
                    raise HTTPException(409, "请先核对原任务结果")
                payload["retry_id"] = ""
                payload["legacy_retry_id"] = body.retry_id
        return managed.post_outbox(request.headers["idempotency-key"], owner, payload, identity)
    owner = _owner(cfg)
    with get_session() as session:
        video.write_lock(session)

        def create():
            if cfg.video_model != "mock":
                raise HTTPException(503, "视频模型尚未开通")
            if body.quote_points != cfg.quote_points:
                raise HTTPException(409, "报价已更新，请确认新报价后再次提交")
            opt = session.get(VideoOptimization, body.optimization_id)
            if not opt or opt.owner != owner or opt.platform != body.platform:
                raise HTTPException(404, "请先在当前平台提交描述或素材")
            if body.retry_id:
                original = _job(session, body.retry_id, owner)
                if original.status not in ("failed", "unavailable") or original.platform != body.platform:
                    raise HTTPException(409, "请先核对原任务结果，再重新生成")
            active = session.exec(select(VideoGeneration).where(
                VideoGeneration.owner == owner, VideoGeneration.optimization_id == opt.id,
                VideoGeneration.status.in_(video.GEN_ACTIVE),
            )).first()
            if active:
                raise HTTPException(409, "原任务仍在处理中，请先核对生成记录")
            video.ensure_test_wallet(session, owner, cfg)
            available, _ = video.wallet(session, owner)
            if available < cfg.quote_points:
                raise HTTPException(409, "AI 视频积分不足")
            title = (opt.description or body.prompt.strip()).splitlines()[0][:30]
            task = VideoGeneration(owner=owner, platform=body.platform, optimization_id=opt.id,
                                   retry_of=body.retry_id,
                                   mode=opt.mode, title=title, prompt=body.prompt,
                                   template_version=opt.template_version, model=cfg.video_model,
                                   points=cfg.quote_points)
            session.add(task)
            session.add(VideoLedgerEntry(key=task.id + ":freeze", owner=owner, task_id=task.id,
                                        kind="freeze", points=task.points,
                                        available_delta=-task.points, frozen_delta=task.points))
            return {"id": task.id, "status": task.status}

        receipt, _ = submit_once(session, request=request, scope=f"ai-video-generate:{owner}", body=body, create=create)
        return receipt


@router.api_route("/jobs/{task_id}/preview", methods=["GET", "HEAD"])
def preview(task_id: str):
    if video.settings().mode == "commercial":
        return FileResponse(_download_path(task_id), media_type="video/mp4",
                            headers={"Content-Disposition": "inline"})
    owner = _owner(video.settings())
    with get_session() as session:
        task = _job(session, task_id, owner)
        path = video.asset_path(task.id)
        if task.status != "ready":
            raise HTTPException(404, "成片尚不可用")
    if not video.inspect_ready(task_id):
        raise HTTPException(409, "成片正在复查，请稍后重试播放")
    return FileResponse(path, media_type="video/mp4", headers={
        "Cache-Control": "private, no-store", "Content-Disposition": "inline",
    })


@router.get("/publish-options")
def publish_options(platform: str):
    _platform(platform)
    cfg = video.settings()
    _owner(cfg)
    account = video.test_publish_account(cfg, platform)
    return {
        "accounts": [{"id": account.id, "name": account.name}] if account else [],
        "reason": ("请开启模拟账号授权" if platform == "douyin" else "该平台暂未开通一键发布") if not account else "",
        "visibilities": video.VISIBILITY, "test": True,
    }


@router.get("/publications")
def publications(platform: str):
    _platform(platform)
    cfg = video.settings()
    owner = video.owner_key()
    if not owner or cfg.mode != "test":
        return []
    with get_session() as session:
        rows = session.exec(select(VideoPublication).where(
            VideoPublication.owner == owner, VideoPublication.platform == platform,
        ).order_by(VideoPublication.created_at.desc())).all()
        return [_publication(row) for row in rows]


@router.post("/jobs/{task_id}/publish", status_code=202)
def publish(task_id: str, body: PublicationIn, request: Request):
    _platform(body.platform)
    _require_key(request)
    cfg = video.settings()
    owner = _owner(cfg)
    account = video.test_publish_account(cfg, body.platform)
    if not account or body.account_id != account.id:
        raise HTTPException(403, "当前平台或账号尚未开通一键发布，或授权已失效")
    with get_session() as session:
        task = _job(session, task_id, owner)
        if task.platform != body.platform:
            raise HTTPException(409, "请选择当前平台的成片")
    if not video.inspect_ready(task_id):
        raise HTTPException(409, "成片尚不可发布，请先核对生成记录")
    with get_session() as session:
        video.write_lock(session)

        def create():
            account = video.test_publish_account(cfg, body.platform)
            if not account or body.account_id != account.id:
                raise HTTPException(403, "当前平台或账号尚未开通一键发布，或授权已失效")
            task = _job(session, task_id, owner)
            if task.platform != body.platform or task.status != "ready":
                raise HTTPException(409, "当前平台的成片尚不可发布")
            from app.api.publishing import _validate_publish_media_for_platform
            _validate_publish_media_for_platform(body.platform, "video", [str(video.asset_path(task.id))])
            previous = session.exec(select(VideoPublication).where(
                VideoPublication.owner == owner, VideoPublication.task_id == task.id,
            ).order_by(VideoPublication.created_at.desc()).limit(1)).first()
            if previous and (previous.status != "failed" or previous.id != body.retry_id):
                raise HTTPException(409, "请先核对最新发布记录，只有明确失败的记录可重试")
            if not previous and body.retry_id:
                raise HTTPException(409, "找不到对应的失败记录")
            row = VideoPublication(owner=owner, task_id=task.id, platform=body.platform,
                                   account_id=account.id, account_name=account.name, title=task.title,
                                   caption=body.caption, visibility=body.visibility)
            session.add(row)
            return _publication(row)

        receipt, _ = submit_once(session, request=request, scope=f"ai-video-publish:{owner}:{task_id}",
                                 body=body, create=create)
        return receipt


@router.post("/jobs/{task_id}/recheck")
def recheck(task_id: str):
    if video.settings().mode == "commercial":
        identity = managed.credentials()
        snap = managed.job_detail(task_id, identity)
        owner = snap["customer_id"]
        job = snap["job"]
        if job is None:
            with get_session() as session:
                old = _legacy_job(session, owner, task_id)
                if not old:
                    raise HTTPException(404, "视频记录不存在")
                if old.status == "ready" and video.inspect_ready(task_id):
                    return _summary(old)
            with get_session() as session:
                old = _legacy_job(session, owner, task_id)
                if old and old.status == "uncertain" and old.upstream_status == "success":
                    try:
                        video.recover_asset(old, video.settings())
                    except (OSError, video.AssetCheckPending):
                        pass
                    session.refresh(old)
                return _summary(old)
        if job["status"] in {"delivery", "ready"}:
            managed.recheck(owner, job, identity)
        return managed.decoration(owner, job)
    owner = _owner(video.settings())
    with get_session() as session:
        _job(session, task_id, owner)
    video.inspect_ready(task_id)
    with get_session() as session:
        return _summary(_job(session, task_id, owner))


@router.get("/jobs/{task_id}/inputs")
def generation_inputs(task_id: str):
    if video.settings().mode == "commercial":
        identity = managed.credentials()
        owner = managed.customer(identity)
        with get_session() as session:
            old = _legacy_job(session, owner, task_id)
            legacy = session.get(VideoOptimization, old.optimization_id) if old else None
            if old and old.status not in ("failed", "unavailable"):
                raise HTTPException(409, "请先核对任务结果")
            original = {"platform": old.platform, "mode": old.mode, "description": legacy.description,
                        "prompt": old.prompt, "template_version": old.template_version,
                        "reference": base64.b64encode(legacy.reference).decode("ascii"), "duration": 5
                        } if legacy and legacy.owner == old.owner else None
        if original is None:
            original = managed.cloud(f"/jobs/{task_id}/inputs", identity=identity)
        opt_id = managed.restored_optimization(owner, task_id, original)
        return {"optimization_id": opt_id, "mode": original["mode"], "description": original["description"],
                "prompt": original["prompt"], "duration": original["duration"],
                "reference_url": f"/api/ai-video/jobs/{task_id}/reference" if original["reference"] else ""}
    owner = _owner(video.settings())
    with get_session() as session:
        task = _job(session, task_id, owner)
        if task.status not in ("failed", "unavailable"):
            raise HTTPException(409, "请先核对任务结果")
        opt = session.get(VideoOptimization, task.optimization_id)
        if not opt or opt.owner != owner:
            raise HTTPException(404, "原任务素材不存在")
        return {"optimization_id": opt.id, "mode": task.mode, "description": opt.description,
                "prompt": task.prompt, "reference_url": f"/api/ai-video/jobs/{task.id}/reference" if opt.reference else ""}


@router.get("/jobs/{task_id}/reference")
def generation_reference(task_id: str):
    from fastapi.responses import Response
    cfg = video.settings()
    owner = _owner(cfg)
    with get_session() as session:
        opt_id = task_id + "-restore" if cfg.mode == "commercial" else _job(session, task_id, owner).optimization_id
        opt = session.get(VideoOptimization, opt_id)
        if not opt or opt.owner != owner or not opt.reference:
            raise HTTPException(404, "参考图不存在")
        return Response(opt.reference, media_type="image/jpeg", headers={"Cache-Control": "no-store"})



def _download_path(task_id: str):
    cfg = video.settings()
    owner = _owner(cfg)
    with get_session() as session:
        if cfg.mode == "commercial":
            if not _legacy_job(session, owner, task_id):
                return managed.local_path(task_id)
        else:
            _job(session, task_id, owner)
    if not video.inspect_ready(task_id):
        raise HTTPException(409, "本机成片暂不可用")
    return video.asset_path(task_id)


@router.get("/jobs/{task_id}/download")
def download(task_id: str):
    return FileResponse(_download_path(task_id), filename=f"AiSpaceKit-{task_id}.mp4", media_type="video/mp4")


@router.post("/jobs/{task_id}/reveal")
def reveal(task_id: str, request: Request):
    from app.services.contents import _reveal_in_file_manager
    from app.services.share_downloads import _require_local_action
    _require_local_action(request)
    path = _download_path(task_id)
    try:
        _reveal_in_file_manager(path)
    except OSError as exc:
        raise HTTPException(500, "暂时无法打开本机文件位置") from exc
    return {"ok": True}


@router.get("/jobs/{task_id}/publish-source")
def publish_source(task_id: str, platform: str):
    _platform(platform)
    if video.settings().mode != "commercial":
        raise HTTPException(404, "视频记录不存在")
    state = managed.job_detail(task_id, managed.credentials())
    job = state["job"]
    if not job or job["platform"] != platform or job["status"] not in {"delivery", "ready"}:
        with get_session() as session:
            old = _legacy_job(session, state["customer_id"], task_id)
            if not old or old.platform != platform or old.status != "ready":
                raise HTTPException(404, "当前平台没有这项可用成片")
    return {"path": str(_download_path(task_id))}
