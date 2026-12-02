"""Phase-one video processing and the isolated, offline test adapters."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
from pathlib import Path
from typing import Literal

import yaml
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import text
from sqlmodel import func, select

from app import licensing, runtime
from app.agent.config import get_settings
from app.agent.providers import ModelSession
from app.ai_video_models import VideoGeneration, VideoLedgerEntry, VideoOptimization, VideoPublication, now
from app.db import get_session
from app.platforms.xhs.media import validate_media_size
from app.runtime_tools import find_ffmpeg

log = logging.getLogger(__name__)
PLATFORMS = frozenset(("douyin", "xhs", "rednote", "kuaishou", "shipinhao", "tiktok",
                       "bilibili", "instagram", "twitter", "facebook", "youtube"))
Mode = Literal["text_to_video", "image_to_video"]
WIDTH, HEIGHT, SECONDS = 720, 1280, 5
SPEC = {"width": WIDTH, "height": HEIGHT, "duration": SECONDS, "ratio": "9:16", "format": "mp4"}
MAX_IMAGE = 10 * 1024 * 1024
GEN_ACTIVE = ("queued", "generating", "uncertain")
PUB_ACTIVE = ("queued", "submitted", "reviewing", "uncertain")
VISIBILITY = ("public", "friends", "private")


class TestPublishAccount(BaseModel):
    id: str = Field(min_length=1, max_length=96)
    name: str = Field(min_length=1, max_length=120)
    authorized: bool = False


class Settings(BaseModel):
    mode: Literal["off", "test"] = "off"
    optimizer: Literal["mock", "assistant"] = "mock"
    assistant_vision: bool = False
    video_model: Literal["off", "mock"] = "off"
    template_path: str = "video-prompt-templates.yaml"
    quote_points: int = Field(default=8, gt=0, le=100000)
    test_initial_points: int = Field(default=0, ge=0, le=1000000)
    test_generation_result: Literal["success", "failed", "uncertain"] = "success"
    test_publish_result: Literal["success", "failed", "uncertain"] = "success"
    test_douyin_account: TestPublishAccount | None = None


def config_path() -> Path:
    return Path(os.getenv("CREATORHUB_CONFIG_PATH") or os.getenv("DY_CONFIG_PATH") or "config.yaml").resolve()


def settings() -> Settings:
    # Reload on consumption so operators can revoke test authorization or settle
    # simulated uncertain receipts without restarting the worker.
    try:
        content = yaml.safe_load(config_path().read_text(encoding="utf-8")) or {}
        return Settings.model_validate(content.get("ai_video", {}))
    except FileNotFoundError:
        return Settings()
    except (OSError, ValueError, AttributeError, yaml.YAMLError, ValidationError):
        return Settings()


def owner_key() -> str:
    state = licensing.status()
    if not state.get("valid") or not state.get("license_id"):
        return ""
    # This license-scoped account is for the local TEST ledger only. A commercial
    # implementation needs the authoritative customer identifier and remote ledger.
    return "test:" + hashlib.sha256(state["license_id"].encode()).hexdigest()


class TemplateError(ValueError):
    pass


def read_template(cfg: Settings, mode: Mode) -> tuple[str, str]:
    path = config_path().parent / cfg.template_path
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        version, template = data["version"], data[mode]
        if not isinstance(version, str) or not version.strip() or len(version) > 128:
            raise ValueError
        if not isinstance(template, str) or not template.strip() or len(template) > 30000:
            raise ValueError
        return version.strip(), template.strip()
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        raise TemplateError("提示词模板缺失或无效，请检查配置后重试") from exc


def normalize_reference(raw: bytes) -> bytes:
    if not raw:
        raise ValueError("参考图片为空，请重新选择")
    if len(raw) > MAX_IMAGE:
        raise ValueError("参考图片不得超过 10 MiB")
    validate_media_size("image", len(raw), len(raw))
    try:
        with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as original:
            if getattr(original, "n_frames", 1) != 1 or original.width * original.height > 24_000_000:
                raise ValueError("请选择 2400 万像素以内的静态参考图")
            image = ImageOps.exif_transpose(original).convert("RGB")
            image = ImageOps.fit(image, (WIDTH, HEIGHT), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, "JPEG", quality=90)
            return output.getvalue()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ValueError("请选择可读取的 JPG、PNG 或 WebP 静态图片") from exc


async def optimize(cfg: Settings, mode: Mode, description: str, reference: bytes) -> tuple[str, str]:
    version, template = await asyncio.to_thread(read_template, cfg, mode)
    inputs = {"视频描述": description, "已提交参考图": bool(reference),
              "图像输入可用": bool(reference and cfg.optimizer == "assistant" and cfg.assistant_vision)}
    if cfg.optimizer == "mock":
        prompt = "镜头平稳推进，保持主体清晰，背景自然过渡。"
        if reference:
            prompt = "以裁剪后的参考图为首帧，保持主体和构图稳定。" + prompt
        if description:
            prompt = description + "\n" + prompt
    else:
        session = ModelSession(get_settings(), template, json.dumps(inputs, ensure_ascii=False))
        if inputs["图像输入可用"]:
            session.attach_user_image(reference)
        prompt = (await session.complete([])).text.strip()
    if not prompt or len(prompt) > 8000:
        raise ValueError("模型返回的提示词为空或过长，请重试")
    return version, prompt


def write_lock(session) -> None:
    session.execute(text("BEGIN IMMEDIATE"))


def ensure_test_wallet(session, owner: str, cfg: Settings) -> None:
    key = owner + ":initial"
    if not session.get(VideoLedgerEntry, key):
        session.add(VideoLedgerEntry(key=key, owner=owner, kind="credit",
                                     points=cfg.test_initial_points, available_delta=cfg.test_initial_points))
        session.flush()


def wallet(session, owner: str) -> tuple[int, int]:
    result = session.exec(select(
        func.coalesce(func.sum(VideoLedgerEntry.available_delta), 0),
        func.coalesce(func.sum(VideoLedgerEntry.frozen_delta), 0),
    ).where(VideoLedgerEntry.owner == owner)).one()
    return int(result[0]), int(result[1])


def asset_path(task_id: str) -> Path:
    return Path(runtime.cfg.db_path).resolve().parent / "ai-video-private" / f"{task_id}.mp4"


async def render_mock(task: VideoGeneration, reference: bytes) -> None:
    """Produce a playable test clip from the exact submitted adapter inputs."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ValueError("测试视频生成需要 FFmpeg")
    path = asset_path(task.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    working = path.with_suffix(".working.mp4")
    # Text mode maps the submitted prompt to a distinctive test colour. Image
    # mode uses the normalized reference directly as the input frame.
    color = hashlib.sha256(task.prompt.encode()).hexdigest()[:6]
    if reference:
        # image2 cannot rewind a pipe. Loop the decoded single frame with a filter.
        source = ["-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", "24", "-i", "pipe:0",
                  "-vf", "loop=loop=-1:size=1:start=0"]
    else:
        source = ["-f", "lavfi", "-i", f"color=c=0x{color}:s={WIDTH}x{HEIGHT}:r=24"]
    process = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *source, "-t", str(SECONDS),
        "-an", "-r", "24", "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(working), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, _stderr = await asyncio.wait_for(process.communicate(reference or None), timeout=45)
        if process.returncode or not working.is_file() or working.stat().st_size == 0:
            raise ValueError("测试视频生成失败")
        working.replace(path)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        working.unlink(missing_ok=True)


def settle(task_id: str, status: str, error: str = "") -> None:
    """A completion receipt can be repeated or arrive after another terminal receipt."""
    if status not in ("ready", "failed", "uncertain"):
        raise ValueError("Unsupported video receipt")
    with get_session() as session:
        write_lock(session)
        task = session.get(VideoGeneration, task_id)
        if not task or task.status not in ("generating", "uncertain"):
            return
        if status == "ready" and not asset_path(task.id).is_file():
            status, error = "uncertain", "成片暂不可用，等待核对"
        if status in ("ready", "failed"):
            session.add(VideoLedgerEntry(
                key=task.id + ":settled", owner=task.owner, task_id=task.id,
                kind="consume" if status == "ready" else "release", points=task.points,
                available_delta=task.points if status == "failed" else 0, frozen_delta=-task.points,
            ))
        task.status, task.error, task.updated_at = status, error, now()
        session.commit()


def test_publish_account(cfg: Settings, platform: str):
    if cfg.mode == "test" and platform == "douyin":
        account = cfg.test_douyin_account
        if account and account.authorized:
            return account
    return None


def step_publications(cfg: Settings, owner: str) -> None:
    statuses = PUB_ACTIVE if cfg.test_publish_result != "uncertain" else ("queued", "submitted", "reviewing")
    with get_session() as session:
        write_lock(session)
        rows = session.exec(select(VideoPublication).where(
            VideoPublication.owner == owner, VideoPublication.status.in_(statuses),
        ).order_by(VideoPublication.created_at).limit(20)).all()
        for row in rows:
            if (now() - row.updated_at).total_seconds() < 1:
                continue
            if row.status == "queued":
                account = test_publish_account(cfg, row.platform)
                if not account or account.id != row.account_id:
                    row.status, row.error = "failed", "发布账号授权已失效"
                elif not asset_path(row.task_id).is_file():
                    row.status, row.error = "failed", "成片不可用"
                else:
                    row.status, row.receipt = "submitted", "mock-" + row.id
            elif row.status == "submitted":
                row.status = "reviewing"
            else:
                result = cfg.test_publish_result
                row.status = {"success": "done", "failed": "failed", "uncertain": "uncertain"}[result]
                row.error = {"failed": "模拟平台确认发布失败", "uncertain": "模拟平台回执待核对"}.get(result, "")
            row.updated_at = now()
        session.commit()


async def step_generation(cfg: Settings, owner: str) -> None:
    if cfg.video_model != "mock":
        return
    with get_session() as session:
        write_lock(session)
        task = session.exec(select(VideoGeneration).where(
            VideoGeneration.owner == owner, VideoGeneration.model == "mock",
            VideoGeneration.status.in_(GEN_ACTIVE if cfg.test_generation_result != "uncertain"
                                       else ("queued", "generating")),
        ).order_by(VideoGeneration.created_at).limit(1)).first()
        if not task:
            return
        if task.status == "queued":
            task.status, task.updated_at = "generating", now()
            session.commit()
            return
        # An interrupted mock render is safe to resume, since it never calls an
        # external provider. A saved asset can be reconciled without rendering again.
        opt = session.get(VideoOptimization, task.optimization_id)
        reference = opt.reference if opt and opt.owner == owner else b""
        session.expunge(task)
    if asset_path(task.id).is_file():
        settle(task.id, "ready")
    elif cfg.test_generation_result == "uncertain":
        settle(task.id, "uncertain", "模拟生成结果待核对")
    elif cfg.test_generation_result == "failed":
        settle(task.id, "failed", "模拟模型确认生成失败")
    else:
        try:
            await render_mock(task, reference)
        except (OSError, ValueError, TimeoutError):
            log.exception("Test video generation failed for %s", task.id)
            settle(task.id, "failed", "测试成片生成失败")
        else:
            settle(task.id, "ready")


async def run_worker() -> None:
    while True:
        try:
            cfg = settings()
            if cfg.mode == "test" and (owner := owner_key()):
                step_publications(cfg, owner)
                await step_generation(cfg, owner)
        except Exception:
            log.exception("AI video worker iteration failed")
        await asyncio.sleep(1)
