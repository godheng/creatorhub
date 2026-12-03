"""Browser acceptance for the managed client, desktop recovery and save-as."""
import asyncio
from contextlib import suppress
import re
import socket
from urllib.parse import urlsplit

from patchright.async_api import async_playwright, expect
import pytest
import uvicorn

from app.main import app
from app.services import ai_video_managed as managed
from test_ai_video import env, image_bytes, snapshot
from test_ai_video_managed import rig, make_media


@pytest.mark.asyncio
async def test_managed_desktop(env, rig, tmp_path, monkeypatch):
    client, *_ = env
    rig.asset = await asyncio.to_thread(make_media, tmp_path, 10)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    host = f"127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    errors, revealed = [], []
    from app.services import contents
    monkeypatch.setattr(contents, "_reveal_in_file_manager", revealed.append)

    async def intercept(route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != host:
            return await route.abort()
        if request.headers.get("accept") == "text/event-stream":
            return await route.fulfill(status=204)
        return await route.continue_()

    try:
        async with asyncio.timeout(12):
            while not server.started:
                await asyncio.sleep(.05)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            context = await browser.new_context(viewport={"width": 1536, "height": 1120},
                accept_downloads=True, permissions=["clipboard-read", "clipboard-write"])
            await context.add_init_script("localStorage.setItem('dym-global','1')")
            await context.route("**/*", intercept)
            await context.route_web_socket("**/*", lambda ws: ws.close())
            await context.add_init_script("""
                window.showSaveFilePicker = async options => {
                    window.savedAs = {name: options.suggestedName, bytes: 0};
                    return {createWritable: async () => new WritableStream({
                        write(chunk) { window.savedAs.bytes += chunk.byteLength; }
                    })};
                };
            """)
            page = await context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(15000)
            await page.goto(f"http://{host}/#ai-video", wait_until="domcontentloaded")
            await page.get_by_role("button", name="关闭新手向导", exact=True).click()
            await page.get_by_role("tab", name="抖音", exact=True).click()
            await page.locator('.navitem[data-tab="ai-video"]').click()
            await expect(page.locator("#av-quote")).to_have_text("7 积分")
            await expect(page.locator("#av-duration")).to_have_value("5")
            await page.locator("#av-duration").select_option("15")
            await expect(page.locator("#av-quote")).to_have_text("16 积分")
            await page.locator("#av-duration").select_option("10")
            await expect(page.locator("#av-quote")).to_have_text("12 积分")
            await page.locator("#av-recharge").click()
            await expect(page.locator("#av-customer")).to_have_text(rig.owner)
            await page.locator("#av-copy-customer").click()
            assert await page.evaluate("navigator.clipboard.readText()") == rig.owner
            await page.locator("#av-contact-dialog [data-av-close]").click()
            await page.locator("#av-mode-image").click()
            await page.locator("#av-image").set_input_files(
                {"name": "still.png", "mimeType": "image/png", "buffer": image_bytes()})
            await expect(page.locator("#av-crop")).to_be_visible()
            assert await page.locator("#av-crop").evaluate("el => Math.abs(el.clientWidth/el.clientHeight-9/16) < .02")
            await page.locator("#av-description").fill("第一条")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-prompt")).to_have_value(re.compile("第一条"))
            await page.locator("#av-prompt").fill("最终的提示词")
            async with page.expect_response(lambda response: urlsplit(response.url).path == "/api/ai-video/jobs") as submitted:
                await page.locator("#av-generate").click()
            task = (await (await submitted.value).json())["id"]
            rig.poll()
            await asyncio.to_thread(managed.step)
            await expect(page.locator("#av-local-status")).to_have_text("已保存到本机", timeout=25000)
            await expect(page.locator("#av-preview-spec")).to_contain_text("10 秒")
            await expect(page.locator("#av-publish-open")).to_be_enabled()
            async with page.expect_download() as event:
                await page.locator("#av-download").click()
            download = await event.value
            copy = tmp_path / download.suggested_filename
            await download.save_as(copy)
            assert copy.read_bytes() == managed.local_path(task).read_bytes()
            await page.locator("#av-save-as").click()
            await expect(page.locator("#av-message")).to_have_text("已另存视频")
            assert await page.evaluate("window.savedAs", isolated_context=False) == {"name": copy.name, "bytes": copy.stat().st_size}
            async with page.expect_response(lambda r: urlsplit(r.url).path.endswith("/reveal")) as reveal:
                await page.locator("#av-reveal").click()
            assert (await reveal.value).ok and revealed == [managed.local_path(task)]
            await page.locator("#av-all").click()
            async with page.expect_download() as record_event:
                await page.locator("#av-record-rows [data-av-download]").click()
            assert (await record_event.value).suggested_filename == copy.name
            await page.locator('#av-record-rows [data-av-job]').click()
            canonical = managed.local_path(task)
            canonical.write_bytes(b"temporarily invalid")
            await page.locator("#av-video").dispatch_event("error")
            await page.locator("#av-retry-play").click()
            await expect(page.locator("#av-publish-open")).to_be_enabled(timeout=35000)
            await page.locator("#av-publish-open").click()
            await expect(page.locator("#pub-filelist")).to_contain_text("本机 AI 视频")
            assert (await client.get(f"/api/ai-video/jobs/{task}/publish-source?platform=douyin")).json()["path"] == str(canonical)
            await page.locator('.navitem[data-tab="ai-video"]').click()
            rig.sim.status = "failed"
            await page.locator("#av-mode-text").click()
            await page.locator("#av-description").fill("生成失败的描述")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-prompt")).to_have_value(re.compile("生成失败的描述"))
            async with page.expect_response(lambda response: urlsplit(response.url).path == "/api/ai-video/jobs") as submitted:
                await page.locator("#av-generate").click()
            failed = (await (await submitted.value).json())["id"]
            rig.poll()
            await page.locator(f'#av-recent-rows [data-av-regenerate="{failed}"]').click()
            await expect(page.locator("#av-opt-state")).to_have_text("已恢复原任务输入")
            await page.locator("#av-description").fill("重新优化的描述")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-prompt")).to_have_value(re.compile("重新优化的描述"))
            await expect(page.locator("#av-generate")).to_have_text("确认重新生成")
            async with page.expect_response(lambda response: urlsplit(response.url).path == "/api/ai-video/jobs") as resubmitted:
                await page.locator("#av-generate").click()
            result = await resubmitted.value
            assert result.status == 202 and (await result.json())["id"] != failed
            assert (await snapshot(client))["customer_id"] == rig.owner
            assert not errors, errors
            await browser.close()
    finally:
        server.should_exit = True
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(server_task, timeout=6)
