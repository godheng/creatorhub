"""Browser acceptance for the managed client, desktop recovery and save-as."""
import asyncio
from contextlib import suppress
import random
import re
import socket
from urllib.parse import urlsplit

from patchright.async_api import async_playwright, expect
from PIL import Image
import pytest
import uvicorn

from app.main import app
from app.services import ai_video_managed as managed
from test_ai_video import env, get, snapshot
from test_ai_video_managed import rig, make_media, reject_create_at_proxy


@pytest.mark.asyncio
async def test_managed_desktop(env, rig, tmp_path, monkeypatch):
    client, *_ = env
    rig.reverse_initial_credit()
    with rig.store.connect() as db:
        db.execute("DELETE FROM video_license_customers WHERE license_id=?", (rig.lid,))
    rig.asset = await asyncio.to_thread(make_media, tmp_path, 10, "1080x1920", "0")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    host = f"127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    errors, revealed, reads = [], [], []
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
            await context.add_init_script("if (localStorage.getItem('dym-global') === null) localStorage.setItem('dym-global','1')")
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
            page.on("request", lambda request: reads.append(urlsplit(request.url).path))
            page.set_default_timeout(15000)
            await page.goto(f"http://{host}/#ai-video", wait_until="domcontentloaded")
            await page.get_by_role("button", name="关闭新手向导", exact=True).click()
            await page.get_by_role("tab", name="抖音", exact=True).click()
            await page.locator('.navitem[data-tab="ai-video"]').click()
            await expect(page.locator("#av-message")).to_contain_text("尚未关联 AI 视频客户")
            await expect(page.locator("#av-balance")).to_have_text("—")
            rig.video.link_license(rig.owner, rig.lid)
            rig.credit(rig.owner, 3, "browser-refresh-credit")
            await page.get_by_role("button", name="刷新当前页面", exact=True).click()
            await expect(page.locator("#av-balance")).to_have_text("3 积分")
            await expect(page.locator("#av-ledger-open")).to_be_enabled()
            rig.credit(rig.owner, 2, "browser-focus-credit")
            await page.evaluate("window.dispatchEvent(new Event('focus'))")
            await expect(page.locator("#av-balance")).to_have_text("5 积分")
            await page.reload()
            await expect(page.locator("#av-balance")).to_have_text("5 积分")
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
            reference = tmp_path / "large-reference.png"
            pixels = random.Random(19).randbytes(2048 * 2048 * 3)
            with Image.frombytes("RGB", (2048, 2048), pixels) as image:
                image.save(reference, "PNG")
            assert 10 * 1024 * 1024 < reference.stat().st_size < 25 * 1024 * 1024
            await page.locator("#av-image").set_input_files(reference)
            await expect(page.locator("#av-crop")).to_be_visible()
            assert await page.locator("#av-crop").evaluate("el => Math.abs(el.clientWidth/el.clientHeight-9/16) < .02")
            await page.locator("#av-description").fill("第一条")
            await page.locator("#av-optimize").click()
            await expect(page.locator("#av-prompt")).to_have_value(re.compile("第一条"))
            with monkeypatch.context() as proxy:
                attempts = reject_create_at_proxy(rig, proxy, b"<html>Request Entity Too Large</html>", "text/html")
                await page.locator("#av-generate").click()
                await expect(page.locator("#av-message")).to_contain_text("缩小或更换参考图", timeout=5000)
                await expect(page.locator("#av-description")).to_have_value("第一条")
                await expect(page.locator("#av-prompt")).to_have_value(re.compile("第一条"))
                await expect(page.locator("#av-crop")).to_be_visible()
                await asyncio.to_thread(managed.step)
                assert len(attempts) == 1
                assert (await snapshot(client))["frozen"] == 0
            await page.locator("#av-prompt").fill("最终的提示词")
            create_url = "**/api/ai-video/jobs"
            creates = rig.use_http_bridge(monkeypatch)

            async def different_conflict(route):
                await route.fulfill(status=409, json={"detail": "原提交仍在核对，请先查看生成记录"})

            await page.route(create_url, different_conflict, times=1)
            async with page.expect_response(lambda r: urlsplit(r.url).path == "/api/ai-video/jobs") as conflict:
                await page.locator("#av-generate").click()
            conflict_key = await (await conflict.value).request.header_value("idempotency-key")
            await expect(page.locator("#av-message")).to_contain_text("原提交仍在核对")

            async with page.expect_response(lambda r: urlsplit(r.url).path == "/api/ai-video/jobs") as denied:
                await page.locator("#av-generate").click()
            rejection = await denied.value
            assert rejection.status == 409 and rejection.headers["x-ai-video-error-code"] == "insufficient_points"
            rejected_key = await rejection.request.header_value("idempotency-key")
            assert rejected_key == conflict_key
            await expect(page.locator("#av-message")).to_have_text("AI 视频积分不足")
            await expect(page.locator("#av-description")).to_have_value("第一条")
            await expect(page.locator("#av-prompt")).to_have_value("最终的提示词")
            await expect(page.locator("#av-crop")).to_be_visible()
            assert not await page.evaluate("key => Object.values(sessionStorage).includes(key)", rejected_key)
            state = await snapshot(client)
            assert not state["jobs"] and state["frozen"] == 0
            rig.credit(rig.owner, 35, "browser-retry-top-up")
            await page.evaluate("window.dispatchEvent(new Event('focus'))")
            await expect(page.locator("#av-balance")).to_have_text("40 积分")
            assert len(creates) == 1

            # Let the desktop accept the new key, then lose its response to the browser.
            async def lose_response(route):
                await route.fetch()
                await route.abort("connectionreset")

            await page.route(create_url, lose_response, times=1)
            async with page.expect_event("requestfailed", lambda r: urlsplit(r.url).path == "/api/ai-video/jobs") as lost:
                await page.locator("#av-generate").click()
            retry_request = await lost.value
            retry_key = await retry_request.header_value("idempotency-key")
            assert retry_key != rejected_key
            assert retry_request.post_data_json == rejection.request.post_data_json
            assert await page.evaluate("key => Object.values(sessionStorage).includes(key)", retry_key)

            async with page.expect_response(lambda r: urlsplit(r.url).path == "/api/ai-video/jobs") as submitted:
                await page.locator("#av-generate").click()
            receipt = await submitted.value
            assert await receipt.request.header_value("idempotency-key") == retry_key
            result = await receipt.json()
            assert result["replayed"]
            task = result["id"]
            assert [key for key, _ in creates] == [rejected_key, retry_key]
            state = await snapshot(client)
            assert [job["id"] for job in state["jobs"]] == [task]
            assert (state["available"], state["frozen"]) == (28, 12)
            ledger = await get(client, "/ledger")
            assert [entry["task_id"] for entry in ledger if entry["kind"] == "freeze"] == [task]
            rig.poll()
            assert len(rig.sim.jobs) == 1
            await page.get_by_role("button", name="刷新当前页面", exact=True).click()
            await expect(page.locator("#av-download")).to_have_text("取回成片")
            allow_recheck = asyncio.Event()

            async def wait_for_recheck(route):
                await allow_recheck.wait()
                await route.continue_()

            await page.route(f"**/api/ai-video/jobs/{task}/recheck", wait_for_recheck, times=1)
            await page.locator("#av-download").click()
            try:
                await expect(page.locator("#av-download")).to_have_text("正在取回…")
                await expect(page.locator("#av-local-status")).to_contain_text("正在取回原任务成片")
            finally:
                allow_recheck.set()
            await expect(page.locator("#av-local-status")).to_have_text("已保存到本机", timeout=25000)
            await expect(page.locator("#av-download")).to_have_text("下载视频")
            await expect(page.locator("#av-preview-spec")).to_contain_text("10 秒")
            await expect(page.locator("#av-publish-open")).to_be_enabled()
            assert "/api/ai-video/status" in reads
            assert "/api/ai-video/records" not in reads
            await page.locator("#av-play").click()
            await expect(page.locator("#av-play")).to_have_attribute("aria-label", "暂停")
            await page.locator("#av-play").click()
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
            await expect(page.locator("#pub-filelist")).to_contain_text("内容由 AI 生成")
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
            with rig.store.connect() as db:
                db.executemany("""
                    INSERT INTO video_jobs (id, customer_id, request_key, input_hash, upstream_key, platform,
                        input, title, duration, resolution, ratio, points, status, created, updated)
                    VALUES (?, ?, ?, '', ?, 'douyin', '{"mode":"image_to_video"}',
                        '历史图生视频', 5, '1080P', '9:16', 7, 'failed', ?, ?)
                """, [(f"{i:032x}", rig.owner, str(i), str(i), rig.now - 100, rig.now - 100) for i in range(1, 22)])
            await page.get_by_role("tab", name="生成记录", exact=True).click()
            await expect(page.locator("#av-record-rows tr")).to_have_count(20)
            first = await page.locator("#av-record-rows [data-av-job]").evaluate_all("els => els.map(el => el.dataset.avJob)")
            await page.locator("#av-record-next").click()
            await expect(page.locator("#av-record-rows tr")).to_have_count(4)
            second = await page.locator("#av-record-rows [data-av-job]").evaluate_all("els => els.map(el => el.dataset.avJob)")
            assert len(set(first + second)) == 24
            await page.locator("#av-record-prev").click()
            await expect(page.locator("#av-record-rows tr")).to_have_count(20)
            assert await page.locator("#av-record-rows [data-av-job]").evaluate_all("els => els.map(el => el.dataset.avJob)") == first
            assert not errors, errors
            # Exercise the same handoff against the Bilibili form with local API stubs.
            sent = []
            source_reads = []

            async def mock_publish(route):
                if route.request.method != "POST":
                    return await route.continue_()
                sent.append(route.request.post_data_json)
                await route.fulfill(json={"id": 321})

            async def mock_source(route):
                source_reads.append(route.request.url)
                await route.fulfill(json={"path": str(canonical)})

            await page.route("**/api/publish", mock_publish)
            await page.route("**/publish-source?platform=bilibili", mock_source)
            await page.evaluate("""row => {
                switchPlatform("bilibili");
                switchTab("publish", true);
                useAiVideoForPublish(row, "bilibili");
            }""", {"id": task, "title": "模拟 B 站成片"}, isolated_context=False)
            await expect(page.locator("#pub-type")).to_have_value("video")
            await expect(page.locator("#pub-filelist")).to_contain_text("模拟 B 站成片")
            declaration = page.locator("#pub-bili-statement")
            await expect(declaration).to_have_value("1")
            await page.evaluate("""() => {
                const account = document.querySelector("#pub-acc");
                account.append(new Option("模拟 B 站账号", "123"));
                account.value = "123";
            }""")
            await page.locator("#pub-submit-btn").click()
            await expect(page.locator("#uimodal")).to_be_visible()
            assert not sent and not source_reads
            await page.locator("#ui-actions").get_by_role("button", name="取消").click()
            assert not sent and not source_reads
            await expect(declaration).to_have_value("1")
            await page.locator("#pub-submit-btn").click()
            async with page.expect_response(lambda r: r.url.endswith("/api/publish") and r.request.method == "POST"):
                await page.locator("#ui-ok").click()
            assert len(source_reads) == 1 and len(sent) == 1
            assert sent[0]["media_paths"] == [str(canonical)]
            assert sent[0]["bili_options"]["creation_statement_id"] == 1
            await browser.close()
    finally:
        server.should_exit = True
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(server_task, timeout=6)


@pytest.mark.asyncio
async def test_video_admin_license_refresh_and_topup(env, rig, tmp_path):
    import hashlib
    import json
    from datetime import datetime, timedelta, timezone

    from license_service.admin import create_admin_app

    password = "isolated-browser-test-password"
    salt = b"isolated-ui-salt"
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()
    (tmp_path / "admin-password.json").write_text(
        json.dumps({"salt": salt.hex(), "hash": digest}), encoding="utf-8",
    )
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(create_admin_app(rig.store, tmp_path, rig.video),
                                          lifespan="off", log_level="warning"))
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(12):
            while not server.started:
                await asyncio.sleep(.05)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                page.on("dialog", lambda dialog: dialog.accept())
                await page.goto(origin)
                assert (await page.request.get(origin + "/api/video/customers")).status == 401
                await page.get_by_label("管理员密码").fill(password)
                await page.get_by_role("button", name="登录").click()
                licenses = page.locator("#license-list")
                await expect(licenses.locator("tr")).to_have_count(2)
                customer_rows = page.locator("#video-customer-rows")
                existing = customer_rows.get_by_role("row").filter(has_text=rig.owner)
                await expect(existing.get_by_role("cell").nth(2)).to_have_text("200")
                await expect(existing.get_by_role("cell").nth(3)).to_have_text("0")

                expiry = datetime.fromtimestamp(rig.now, timezone(timedelta(hours=8))) + timedelta(days=1)
                await page.locator("#note").fill("本轮新建授权")
                await page.locator("#expires").fill(expiry.strftime("%Y-%m-%dT%H:%M"))
                async with page.expect_response(lambda r: r.url.endswith("/api/licenses") and
                                                r.request.method == "POST") as created:
                    await page.get_by_role("button", name="生成授权码").click()
                license_id = (await (await created.value).json())["license_id"]
                await expect(licenses.get_by_role("row").first).to_contain_text("本轮新建授权")
                await expect(licenses.get_by_role("row").first).to_contain_text(license_id)
                await expect(page.locator("#video-ledger tr")).to_have_count(0)

                await page.get_by_role("link", name="AI 视频积分", exact=True).click()
                await expect(page.locator("#video-admin")).to_be_visible()
                await page.get_by_label("新客户备注").fill("充值验收客户")
                await page.get_by_role("button", name="建立客户记录").click()
                await expect(page.locator("#video-balance")).to_contain_text("可用 0 积分")
                customer = customer_rows.get_by_role("row").filter(has_text="充值验收客户")
                await expect(customer.get_by_role("cell").nth(2)).to_have_text("0")
                await page.locator("#video-license").fill(license_id)
                await page.get_by_role("button", name="关联授权").click()
                await expect(page.locator("#video-licenses")).to_contain_text(license_id)
                await page.locator("#video-operator").fill("浏览器验收")
                await page.locator("#video-points").fill("30")
                await page.locator("#video-reason").fill("测试充值")
                await page.get_by_role("button", name="确认充值").click()
                await expect(page.locator("#video-balance")).to_contain_text("可用 30 积分")
                await expect(page.locator("#video-ledger tr")).to_have_count(1)
                await expect(customer.get_by_role("cell").nth(2)).to_have_text("30")
                await expect(licenses.locator("tr")).to_have_count(3)
                await page.reload()
                await expect(customer.get_by_role("cell").nth(2)).to_have_text("30")
                await customer.get_by_role("button", name="查看 / 充值").click()
                await expect(page.locator("#video-balance")).to_contain_text("可用 30 积分")
            finally:
                await browser.close()
    finally:
        server.should_exit = True
        await server_task
        listener.close()
