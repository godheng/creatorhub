"""Douyin Excel batch delivery. The scheduler owns the account's batch page."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Tuple
from urllib.parse import urlsplit

from patchright.async_api import Error as BrowserError, TimeoutError as BrowserTimeoutError

from app.browser.douyin_dm_editor import (
    capture_entry,
    entry_snapshot,
    failure_shape,
    wait_for_composer,
)
from app.browser.dm_common import (
    DOUYIN_PROFILE_URL,
    _douyin_dm_accepted,
    _DOUYIN_DM_ENTRY_TEXT,
    _is_douyin_dm_send_request,
    _notify_submit_hook,
)
from app.browser.human_interaction import human_wait
from app.browser.manager import BrowserManager

_log = logging.getLogger("creatorhub.browser.hub")


def _batch_profile_dm_entry(page):
    """Select one enabled profile action independently of follow state/order."""
    # The profile can render two responsive copies. Keep strict matching so
    # that two visible candidates cannot silently target the wrong entry.
    return page.locator(
        ':is(div:has(> [data-e2e="user-info"]) button, '
        'body:not(:has([data-e2e="user-info"])) button.semi-button:has(> .semi-button-content)):enabled'
        ':not(nav *, [role=navigation] *, [role=banner] *, [role=dialog] *, '
        '.StackLayoutpagespageRoot *, [inert], [inert] *, [aria-hidden=true], '
        '[aria-hidden=true] *, [aria-disabled=true], [aria-disabled=true] *)'
    ).filter(has_text=_DOUYIN_DM_ENTRY_TEXT, visible=True)


async def send_douyin_batch_dm(
    mgr: BrowserManager, identity, platform: str, target_uid: str = "",
    target_sec_uid: str = "", text: str = "", *, batch_id: int,
    on_submit: Any = None, target_nickname: str = "",
    on_page_failure: Any = None, on_progress: Any = None,
) -> Tuple[bool, str]:
    if platform != "douyin" or not batch_id:
        return False, "无效的抖音私信批次"
    text = (text or "").strip()
    if not text:
        return False, "空内容"
    sec = target_sec_uid or target_uid
    url = DOUYIN_PROFILE_URL.format(sec=sec)
    initial_pages = ()
    before_entry = None
    entry_context = None
    stage = "open_page"

    def report(step, fields=None):
        if on_progress is not None:
            try:
                on_progress(step, fields or {})
            except Exception as exc:
                _log.warning("DM progress unavailable type=%s", type(exc).__name__)

    report(stage)

    async def failed(stage, reason):
        if on_page_failure is not None and page is not None:
            try:
                shape = await asyncio.wait_for(failure_shape(page, initial_pages), 2)
                if before_entry is not None:
                    shape["before_entry"] = before_entry
                on_page_failure(stage, shape)
                frames = shape["frames"]
                if any(f.get("restricted") for f in frames):
                    reason += "；检测到私信限制提示"
                elif any(f.get("verification") for f in frames):
                    reason += "；检测到验证或登录提示"
                elif shape["new_tabs"]:
                    reason += "；检测到新增标签页"
                elif any(c["visible"] and c["panel"] and c["disabled"]
                         for f in frames for c in f.get("candidates", [])):
                    reason += "；会话内存在禁用或只读输入框"
            except Exception as exc:
                _log.warning("DM page diagnostic unavailable stage=%s type=%s", stage, type(exc).__name__)
        return False, reason

    async def browser_failure(exc, message):
        # Browser exception messages may contain profile URLs or page text.
        closed = page is not None and page.is_closed() is True
        if closed or type(exc).__name__ == "TargetClosedError":
            code, message = "page_closed", "浏览器页面或上下文已关闭"
        elif isinstance(exc, BrowserTimeoutError):
            code = stage + "_timeout"
        else:
            code = stage + "_error"
        kind = type(exc).__name__
        _log.warning("Douyin DM stage=%s state=%s type=%s", stage, code, kind)
        return await failed(code, f"{message}，未发送。stage={stage} state={code} type={kind}")

    page = None
    keep_page_open = False
    try:
        page = await mgr.douyin_dm_batch_page(identity, batch_id)
        if on_page_failure is not None:
            initial_pages = tuple(page.context.pages)
        stage = "navigation"
        report(stage)
        # Deferred scripts can block DOMContentLoaded after the profile is usable.
        await page.goto(url, wait_until="commit",
                        timeout=30000)
        stage = "profile"
        await human_wait(page, 1800)
        if "passport" in page.url or "/login" in page.url:
            return False, "logged_out:账号未登录"
        expected = urlsplit(url)
        landed = urlsplit(page.url)
        if (landed.scheme, landed.netloc, landed.path.rstrip("/")) != (
                expected.scheme, expected.netloc, expected.path.rstrip("/")):
            return False, "未进入当前收件人的抖音主页，未发送"
        stage = "entry"
        report(stage)
        entry = _batch_profile_dm_entry(page)
        try:
            await entry.wait_for(state="visible", timeout=30000)
        except BrowserTimeoutError as exc:
            return await browser_failure(exc, "收件人主页等待私信入口超时（30 秒）")
        except BrowserError as exc:
            return await browser_failure(exc, "无法确认收件人主页上唯一可见的私信入口")
        if on_page_failure is not None:
            before_entry = await entry_snapshot(page)
        stage = "entry_capture"
        entry_context = await capture_entry(entry, target_nickname)
        current = urlsplit(page.url)
        if (current.scheme, current.netloc, current.path.rstrip("/")) != (
                expected.scheme, expected.netloc, expected.path.rstrip("/")):
            return await failed("redirect", "私信入口加载期间已离开收件人主页，未发送")
        stage = "entry_click"
        report(stage)
        try:
            await entry.click(timeout=20000)
        except BrowserError as exc:
            return await browser_failure(exc, "已找到收件人的私信入口，但点击失败")
        stage = "editor_lookup"
        report(stage)
        composer, error = await wait_for_composer(
            page, sec, entry=entry_context,
            **({"on_progress": report} if on_progress else {}))
        if composer is None:
            if page.is_closed() is True:
                return await failed("page_closed", "等待会话时页面已关闭，未发送。state=page_closed")
            if "state=list_" in error:
                return await failed("conversation_list", error)
            return await failed("editor_lookup", error)
        editor = composer.editor
        stage = "before_fill"
        report(stage)
        state = await composer.check()
        if state != "ready":
            return await failed("before_fill", f"填写前私信会话校验失败，未发送。state={state}")
        try:
            report("fill")
            await editor.fill(text, timeout=8000)
        except BrowserError:
            return await failed("fill_failed", "抖音私信输入框不可编辑或已变化，未发送。state=fill_failed")
        stage = "button_lookup"
        report(stage)
        submit, state = await composer.send_button()
        if submit is None:
            keep_page_open = True
            if state != "no_unique_button":
                return await failed("after_fill", f"填写后私信会话变化，未点击发送。state={state}")
            return await failed("button_missing", "未找到唯一可点击的抖音私信发送按钮，未点击发送。state=no_unique_button")
        try:
            await submit.click(trial=True, timeout=10000)
        except BrowserError:
            keep_page_open = True
            return await failed("button_trial", "未找到唯一可点击的抖音私信发送按钮，未点击发送")

        stage = "before_submit"
        report(stage)
        state = await composer.check(submit)
        if state != "ready":
            return await failed("before_submit", f"提交前私信会话校验失败，未发送。state={state}")
        try:
            async with page.expect_request(
                    lambda request: keep_page_open and _is_douyin_dm_send_request(request),
                    timeout=12000) as request_info:
                await _notify_submit_hook(on_submit)
                keep_page_open = True
                await submit.click(timeout=3000)
                report("receipt")
            request = await request_info.value
            if await asyncio.wait_for(_douyin_dm_accepted(request), timeout=8000):
                report("accepted")
                keep_page_open = False
                return True, ""
            return False, "write_uncertain:已观察到私信发送请求，未收到成功回执，请在抖音会话核对"
        except Exception:
            if keep_page_open:
                return False, "write_uncertain:已尝试触发私信发送，未确认平台结果，请在抖音会话核对"
            raise
    except Exception as e:
        if isinstance(e, BrowserError):
            message = "打开抖音主页超时（30 秒）" if stage == "navigation" and isinstance(
                e, BrowserTimeoutError) else "抖音私信页面操作异常"
            return await browser_failure(e, message)
        return False, f"发私信异常: {e!r}"
    finally:
        if entry_context is not None:
            try:
                await entry_context.dispose()
            except BrowserError:
                pass
