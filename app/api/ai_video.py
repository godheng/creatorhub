"""AI video workbench routes. Commercial providers remain gated."""
from __future__ import annotations

import asyncio
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlmodel import select

from app.agent.providers import ModelError
from app.ai_video_models import VideoGeneration, VideoLedgerEntry, VideoOptimization, VideoPublication
from app.db import get_session
from app.services import ai_video as video
from app.submissions import submit_once

router = APIRouter(prefix="/api/ai-video")


class GenerationIn(BaseModel):
    platform: str
    optimization_id: str
    prompt: str = Field(min_length=1, max_length=8000)
    quote_points: int = Field(gt=0)
    retry_id: str = ""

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


def _summary(row: VideoGeneration, published: VideoPublication | None = None) -> dict:
    with get_session() as session:
        settled = session.get(VideoLedgerEntry, row.id + ":settled")
        refund = session.get(VideoLedgerEntry, row.id + ":refund")
        billing = "refunded" if refund else settled.kind if settled else "frozen"
    return {
        "id": row.id, "title": row.title, "mode": row.mode, "platform": row.platform,
        "points": row.points, "status": row.status, "error": row.error, "billing": billing,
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
    if not request.headers.get("idempotency-key"):
        raise HTTPException(422, "缺少提交编号")


@router.get("/workbench")
def workbench(platform: str):
    _platform(platform)
    cfg = video.settings()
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


@router.get("/ledger")
def ledger():
    owner = _owner(video.settings())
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
    owner = _owner(cfg)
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
    if _owner(cfg) != owner:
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
    owner = _owner(video.settings())
    with get_session() as session:
        _job(session, task_id, owner)
    video.inspect_ready(task_id)
    with get_session() as session:
        return _summary(_job(session, task_id, owner))


@router.get("/jobs/{task_id}/inputs")
def generation_inputs(task_id: str):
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
    owner = _owner(video.settings())
    with get_session() as session:
        task = _job(session, task_id, owner)
        opt = session.get(VideoOptimization, task.optimization_id)
        if not opt or opt.owner != owner or not opt.reference:
            raise HTTPException(404, "参考图不存在")
        return Response(opt.reference, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
