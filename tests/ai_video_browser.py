"""Opt-in desktop acceptance against the built UI and the actual isolated API."""
import asyncio
import contextlib
from pathlib import Path
import re
import socket
from urllib.parse import urlsplit

from patchright.async_api import async_playwright, expect
import pytest
import pytest_asyncio
import uvicorn
from PIL import Image
from sqlmodel import select

from app.ai_video_models import VideoGeneration, VideoOptimization
from app.db import get_session
from app.main import app
from app.services import ai_video as video
from test_ai_video import env, image_bytes, snapshot, get


@pytest.mark.asyncio
async def test_ai_video_desktop(env, tmp_path):
    client, configure, template, _, _ = env
    output = Path("artifacts/ai-video-acceptance")
    output.mkdir(parents=True, exist_ok=True)
    first_result = asyncio.Event()
    release_first = asyncio.Event()
    first_returned = asyncio.Event()
    optimization_requests = 0
    outbound = []
    errors = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    host = f"127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))

    async def serve(route):
        nonlocal optimization_requests
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != host:
            outbound.append(request.url)
            return await route.abort()
        if url.path in ("/api/progress/live", "/api/dm/stream") or request.headers.get("accept") == "text/event-stream":
            return await route.fulfill(status=204)
        if url.path == "/api/ai-video/optimize":
            optimization_requests += 1
            if optimization_requests == 1:
                response = await route.fetch()
                first_result.set()
                await release_first.wait()
                await route.fulfill(response=response)
                first_returned.set()
                return
        await route.continue_()

    worker = asyncio.create_task(video.run_worker())
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(0.05)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            context = await browser.new_context(viewport={"width": 1536, "height": 1120}, accept_downloads=False)
            await context.route("**/*", serve)
            await context.route_web_socket("**/*", lambda socket: socket.close())
            await context.add_init_script("""
                if (!localStorage.getItem('dym-global')) localStorage.setItem('dym-global','1');
                localStorage.setItem('creatorhub-appearance','{"theme":"light","density":"comfortable","motion":"reduced"}');
            """)
            page = await context.new_page()
            page.set_default_timeout(12000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(f"http://{host}/#ai-video", wait_until="domcontentloaded")
            close_onboarding = page.get_by_role("button", name="关闭新手向导", exact=True)
            await close_onboarding.click()
            nav = page.locator('.navitem[data-tab="ai-video"]')
            panel = page.locator('[data-panel="ai-video"]')

            async def select_platform(platform):
                tab = page.locator(f'.pswitch button[data-pf="{platform}"]')
                if await tab.is_visible():
                    await tab.click()
                else:
                    await page.locator("#pswitch-more-btn").click()
                    await page.locator(f'#pswitch-popover button[data-pf="{platform}"]').click()

            await expect(nav).to_be_hidden()
            await expect(panel).to_be_hidden()
            await expect(page.locator("#page-title")).to_have_text("指挥概览")
            for platform in sorted(video.PLATFORMS):
                await select_platform(platform)
                await expect(nav).to_be_visible()
                assert await nav.evaluate("el => el.nextElementSibling.dataset.tab") == "publish"
                await nav.click()
                await expect(panel).to_be_visible()
                await expect(page.locator("#av-points")).to_be_visible()
            await select_platform("all")
            await expect(panel).to_be_hidden()
            await page.evaluate("history.pushState({}, '', '#ai-video'); dispatchEvent(new HashChangeEvent('hashchange'))")
            await expect(panel).to_be_hidden()
            await page.go_back()
            await expect(panel).to_be_hidden()
            await page.screenshot(path=output / "03-全平台.png", full_page=True)

            await select_platform("douyin")
            await nav.click()
            await expect(page.locator("#av-balance")).to_have_text("24 积分")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-message")).to_have_text("请填写视频描述")
            await page.locator("#av-description").fill("旧请求")
            await page.locator("#av-optimize").click()
            await asyncio.wait_for(first_result.wait(), timeout=10)
            await page.locator("#av-description").fill("清晨咖啡馆")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-prompt")).to_have_value(re.compile("^清晨咖啡馆"))
            await page.locator("#av-prompt").fill("清晨咖啡馆，缓慢推镜")
            release_first.set()
            await asyncio.wait_for(first_returned.wait(), timeout=10)
            await expect(page.locator("#av-prompt")).to_have_value("清晨咖啡馆，缓慢推镜")
            yaml = template.read_bytes()
            template.unlink()
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-message")).to_contain_text("提示词模板缺失或无效")
            await expect(page.locator("#av-description")).to_have_value("清晨咖啡馆")
            await expect(page.locator("#av-prompt")).to_have_value("清晨咖啡馆，缓慢推镜")
            template.write_bytes(yaml)
            await page.locator("#av-generate").click()
            await expect(page.locator("#av-publish-open")).to_be_enabled(timeout=20000)
            await expect(page.locator("#av-balance")).to_have_text("16 积分")
            await page.wait_for_function("document.querySelector('#av-video').readyState >= 2")
            await page.screenshot(path=output / "01-文生视频.png", full_page=True)
            await page.locator("#av-play").click()
            await page.wait_for_function("document.querySelector('#av-video').currentTime > 0")
            await page.locator("#av-play").click()
            assert not await panel.locator("a[download]").count()
            assert not await page.locator("#av-video").get_attribute("controls")
            # A background recovery must reload media and clear the old error.
            recovery_id = (await snapshot(client))["jobs"][0]["id"]
            video.asset_path(recovery_id).write_bytes(b"temporarily broken local copy")
            configure(test_recovery_result="uncertain")
            await page.locator("#av-video").dispatch_event("error")
            await page.locator("#av-retry-play").click()
            await expect(page.locator("#av-empty-preview")).to_contain_text("核对")
            await expect(page.locator("#av-publish-open")).to_be_disabled()
            configure(test_recovery_result="available")
            await expect(page.locator("#av-publish-open")).to_be_enabled(timeout=20000)
            await page.wait_for_function("document.querySelector('#av-video').readyState >= 2")
            await expect(page.locator("#av-retry-play")).to_be_hidden()
            await page.screenshot(path=output / "05-后台恢复自动开放发布.png", full_page=True)
            before = len(outbound)
            with_requests = []
            page.on("request", lambda req: with_requests.append(req.url) if "/api/ai-video/" in req.url else None)
            await page.locator("#av-recharge").click()
            await expect(page.locator("#av-contact-dialog")).to_be_visible()
            await page.locator("#av-contact-dialog [data-av-close]").click()
            await expect(page.locator("#av-balance")).to_have_text("16 积分")
            assert len(outbound) == before and not with_requests and page.url.endswith("#ai-video")

            await page.locator("#av-mode-image").click()
            await page.locator("#av-description").fill("")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-message")).to_have_text("请选择一张参考图片")
            image = tmp_path / "参考图.png"
            image.write_bytes(image_bytes())
            await page.locator("#av-image").set_input_files(image)
            await expect(page.locator("#av-crop")).to_be_visible()
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-opt-state")).to_have_text("● 已优化")
            await page.locator("#av-generate").click()
            await expect(page.locator("#av-balance")).to_have_text("8 积分")
            await expect(page.locator("#av-recent-rows tr").first).to_contain_text("已生成", timeout=20000)
            await page.locator("#av-publish-open").click()
            await expect(page.locator("#av-publish-dialog")).to_be_visible()
            await expect(page.locator("#av-publish-submit")).to_be_enabled()
            await page.locator("#av-account").select_option("qa")
            await page.locator("#av-caption").fill("一杯晨间咖啡。")
            await page.locator("#av-visibility").select_option("private")
            await page.evaluate("window.scrollTo(0, 0)")
            await page.screenshot(path=output / "02-图生视频和发布确认.png")
            await page.locator("#av-publish-submit").click()
            await expect(page.locator("#av-publish-dialog")).to_be_hidden()
            await page.locator("#av-publish-open").click()
            await page.locator("#av-publish-records").click()
            await expect(page.locator("#pub-table")).to_contain_text("AI 视频 · 模拟")
            await expect(page.locator("#pub-table")).to_contain_text("已发布", timeout=20000)
            await page.locator("#pub-table").get_by_role("button", name="查看成片").click()
            await expect(page.locator("#av-player")).to_be_visible()
            await page.locator("#av-all").click()
            await expect(page.locator("#av-record-rows tr")).to_have_count(2)
            await page.locator("#av-ledger-open").click()
            await expect(page.locator("#av-ledger-rows")).to_contain_text("消耗")
            await page.locator("#av-ledger-dialog").get_by_role("button", name="关闭").click()
            # Failure, original final prompt restoration and explicit regeneration.
            await page.get_by_role("tab", name="生成视频", exact=True).click()
            configure(test_generation_result="rejected")
            await page.locator("#av-description").fill("失败后保留的图生描述")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-opt-state")).to_have_text("● 已优化")
            final_prompt = "  用户编辑后的最终提示词，保留空格\n"
            await page.locator("#av-prompt").fill(final_prompt)
            await page.locator("#av-generate").click()
            await expect(page.locator("#av-recent-rows tr").first).to_contain_text("生成失败", timeout=20000)
            await expect(page.locator("#av-empty-preview")).to_contain_text("修改参考图片或提示词")
            await expect(page.locator("#av-publish-open")).to_be_disabled()
            before_retry = len((await snapshot(client))["jobs"])
            configure(quote_points=7, test_generation_result="success")
            await page.locator("#av-recent-rows tr").first.get_by_role("button", name="重新生成").click()
            await expect(page.locator("#av-prompt")).to_have_value(final_prompt)
            await expect(page.locator("#av-description")).to_have_value("失败后保留的图生描述")
            await expect(page.locator("#av-crop")).to_be_visible()
            await expect(page.locator("#av-quote")).to_have_text("7 积分")
            assert len((await snapshot(client))["jobs"]) == before_retry
            await expect(page.locator("#av-generate")).to_have_text("确认重新生成")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-opt-state")).to_have_text("● 已优化")
            await page.locator("#av-prompt").fill("重新优化后再次编辑的最终提示词")
            await page.locator("#av-generate").dblclick()
            await expect(page.locator("#av-recent-rows tr").first).to_contain_text("已生成", timeout=20000)
            assert len((await snapshot(client))["jobs"]) == before_retry + 1
            current_id = (await snapshot(client))["jobs"][0]["id"]
            from app.db import get_session
            from app.ai_video_models import VideoGeneration
            with get_session() as session:
                generated = session.get(VideoGeneration, current_id)
                assert generated.prompt == "重新优化后再次编辑的最终提示词" and generated.points == 7
            await page.wait_for_function("document.querySelector('#av-video').readyState >= 2")
            current = (await snapshot(client))["jobs"][0]["id"]
            video.asset_path(current).write_bytes(b"broken after settlement")
            configure(test_recovery_result="unavailable")
            await page.locator("#av-video").dispatch_event("error")
            await expect(page.locator("#av-retry-play")).to_be_visible()
            await expect(page.locator("#av-publish-open")).to_be_disabled()
            await page.locator("#av-retry-play").click()
            await expect(page.locator("#av-recent-rows tr").first).to_contain_text("成片不可用", timeout=20000)
            await expect(page.locator("#av-recent-rows tr").first).to_contain_text("已返还 7")
            await expect(page.locator("#av-player")).to_be_hidden()
            await expect(page.locator("#av-publish-open")).to_be_disabled()
            await expect(page.locator("#av-retry-play")).to_be_hidden()
            await page.evaluate("window.scrollTo(0, 0)")
            await page.screenshot(path=output / "04-成片不可用和积分返还.png", full_page=True)
            await page.locator("#av-ledger-open").click()
            await expect(page.locator("#av-ledger-rows")).to_contain_text("返还")
            await page.locator("#av-ledger-dialog").get_by_role("button", name="关闭").click()
            await page.locator('.navitem[data-tab="accounts"]').click()
            await expect(page.locator("#page-title")).to_have_text("账号矩阵")
            await page.locator('.navitem[data-tab="publish"]').click()
            await page.get_by_role("tab", name="单号精细发布", exact=True).click()
            await expect(page.locator("#pub-title")).to_be_visible()
            await page.locator("#agent-launcher").click()
            await expect(page.get_by_role("button", name="收起 AI 助手", exact=True)).to_be_visible()
            assert not errors, errors
            await context.close()
            await browser.close()
    finally:
        release_first.set()
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        server.should_exit = True
        await server_task
        listener.close()


@pytest_asyncio.fixture
async def regeneration_page(env):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    host = f"127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    worker = asyncio.create_task(video.run_worker())
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    errors = []

    async def local_only(route):
        request = route.request
        if urlsplit(request.url).netloc != host:
            return await route.abort()
        if request.headers.get("accept") == "text/event-stream":
            return await route.fulfill(status=204)
        await route.continue_()

    try:
        async with asyncio.timeout(10):
            while not server.started:
                await asyncio.sleep(.05)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            context = await browser.new_context(viewport={"width": 1536, "height": 1120})
            await context.route("**/*", local_only)
            await context.route_web_socket("**/*", lambda socket: socket.close())
            await context.add_init_script("localStorage.setItem('dym-global','0');localStorage.setItem('dym-pf','douyin');")
            page = await context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.goto(f"http://{host}/", wait_until="domcontentloaded")
            await page.get_by_role("button", name="关闭新手向导", exact=True).click()
            await page.locator('.navitem[data-tab="ai-video"]').click()
            await expect(page.locator("#av-optimize")).to_be_enabled()
            yield page
            assert not errors, errors
            await context.close()
            await browser.close()
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        server.should_exit = True
        await server_task
        listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change,terminal", [("description", "failed"), ("image", "unavailable")])
async def test_regeneration_keeps_origin_after_source_change(env, regeneration_page, tmp_path, change, terminal):
    client, configure, _, _, _ = env
    page = regeneration_page
    if terminal == "failed":
        configure(test_generation_result="rejected")
    else:
        configure(test_asset_result="corrupt")
    await page.locator("#av-description").fill("原任务描述")
    if change == "image":
        await page.locator("#av-mode-image").click()
        original_image = tmp_path / "original.png"
        original_image.write_bytes(image_bytes())
        await page.locator("#av-image").set_input_files(original_image)
    await page.locator("#av-optimize").click()
    await expect(page.locator("#av-opt-state")).to_have_text("● 已优化")
    await page.locator("#av-prompt").fill("原任务由用户编辑的最终提示词")
    await page.locator("#av-generate").click()
    terminal_text = "生成失败" if terminal == "failed" else "成片不可用"
    await expect(page.locator("#av-recent-rows tr").first).to_contain_text(terminal_text, timeout=20000)
    old_summary = (await snapshot(client))["jobs"][0]
    old_id = old_summary["id"]
    old_entries = [row for row in await get(client, "/ledger") if row["task_id"] == old_id]
    with get_session() as session:
        old = session.get(VideoGeneration, old_id)
        old_optimization = old.optimization_id
        old_reference = session.get(VideoOptimization, old_optimization).reference
    configure(quote_points=7, test_generation_result="success", test_asset_result="valid")
    await page.locator(f'#av-recent-rows [data-av-regenerate="{old_id}"]').click()
    await expect(page.locator("#av-prompt")).to_have_value("原任务由用户编辑的最终提示词")
    await expect(page.locator("#av-generate")).to_have_text("确认重新生成")
    if change == "description":
        await page.locator("#av-description").fill("修改后的视频描述")
    else:
        replacement = tmp_path / "replacement.png"
        Image.new("RGB", (720, 1280), "green").save(replacement)
        await page.locator("#av-image").set_input_files(replacement)
    await expect(page.locator("#av-generate")).to_be_disabled()
    await expect(page.locator("#av-generate")).to_have_text("确认重新生成")
    async with page.expect_response(lambda r: urlsplit(r.url).path == "/api/ai-video/optimize") as optimized:
        await page.locator("#av-optimize").click()
    optimization = await (await optimized.value).json()
    assert optimization["id"] != old_optimization
    await expect(page.locator("#av-prompt")).to_have_value(optimization["prompt"])
    final_prompt = f"  {change}重新优化后用户最终编辑\n"
    await page.locator("#av-prompt").fill(final_prompt)
    await expect(page.locator("#av-quote")).to_have_text("7 积分")
    await expect(page.locator("#av-generate")).to_have_text("确认重新生成")
    await expect(page.locator("#av-generate")).to_be_enabled()
    assert len((await snapshot(client))["jobs"]) == 1
    await page.locator("#av-generate").dblclick()
    await expect(page.locator("#av-recent-rows tr").first).to_contain_text("已生成", timeout=20000)
    rows = (await snapshot(client))["jobs"]
    assert len(rows) == 2
    assert next(row for row in rows if row["id"] == old_id) == old_summary
    assert [row for row in await get(client, "/ledger") if row["task_id"] == old_id] == old_entries
    with get_session() as session:
        generated = session.get(VideoGeneration, rows[0]["id"])
        assert generated.retry_of == old_id
        assert generated.optimization_id == optimization["id"]
        assert generated.prompt == final_prompt and generated.points == 7
        new_input = session.get(VideoOptimization, generated.optimization_id)
        assert new_input.description == ("修改后的视频描述" if change == "description" else "原任务描述")
        if change == "image":
            assert new_input.reference and new_input.reference != old_reference
    output = Path("artifacts/ai-video-acceptance")
    output.mkdir(parents=True, exist_ok=True)
    await page.evaluate("window.scrollTo(0, 0)")
    await page.screenshot(path=output / f"06-重新生成-{change}.png", full_page=True)

    # Starting a normal creation explicitly exits the restored retry flow.
    await page.locator(f'#av-recent-rows [data-av-regenerate="{old_id}"]').click()
    await expect(page.locator("#av-generate")).to_have_text("确认重新生成")
    await page.locator("#av-new").click()
    await expect(page.locator("#av-generate")).to_have_text("生成视频")
    await expect(page.locator("#av-generate")).to_be_disabled()
    await expect(page.locator("#av-description")).to_have_value("")
    await expect(page.locator("#av-prompt")).to_have_value("")
    await expect(page.locator("#av-crop")).to_be_hidden()
    await page.locator("#av-description").fill("主动开始普通新建")
    await page.locator("#av-optimize").click()
    await expect(page.locator("#av-opt-state")).to_have_text("● 已优化")
    await page.locator("#av-prompt").fill("普通新建的最终提示词")
    await page.locator("#av-generate").dblclick()
    await expect(page.locator("#av-recent-rows tr").first).to_contain_text("已生成", timeout=20000)
    assert len((await snapshot(client))["jobs"]) == 3
    with get_session() as session:
        jobs = session.exec(select(VideoGeneration).order_by(VideoGeneration.created_at)).all()
        assert jobs[-1].retry_of == "" and jobs[-1].prompt == "普通新建的最终提示词"
        assert len([job for job in jobs if job.retry_of == old_id]) == 1
