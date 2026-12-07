"""Real browser checks against an isolated authenticated admin server."""
import asyncio
from pathlib import Path
import socket

from patchright.async_api import async_playwright, expect
import pytest
import uvicorn

from license_service.admin import create_admin_app
from license_service.video_lock import creation_guard
from test_ai_video import env
from test_ai_video_managed import rig, create_job
from test_ai_video_auto_release import admin_client


@pytest.mark.asyncio
async def test_admin_v3(env, rig, tmp_path, monkeypatch):
    client, *_ = env
    task = (await create_job(client, 5)).json()['id']
    rig.sim.lost_once = True
    rig.poll(1)
    with rig.store.connect() as db:
        previous = dict(rig.video.job(db, rig.owner, task))
    rig.now += 901
    rig.video.process_next()
    rig.video.record_poll(previous, 'generating', upstream_id='late-browser-task')
    failed = (await create_job(client, 10, number=2)).json()['id']
    rig.sim.lost_once = True
    rig.poll(1)
    rig.now += 901
    settle = rig.video.settle
    monkeypatch.setattr(rig.video, 'settle', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('test failure')))
    rig.video.process_next()
    monkeypatch.setattr(rig.video, 'settle', settle)
    normal = (await create_job(client, 5, number=3)).json()['id']
    rig.poll(3)
    admin_client(rig, tmp_path)
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    origin = f'http://127.0.0.1:{listener.getsockname()[1]}'
    server = uvicorn.Server(uvicorn.Config(create_admin_app(rig.store, tmp_path, rig.video), lifespan='off', log_level='warning'))
    running = asyncio.create_task(server.serve(sockets=[listener]))
    output = Path('output/playwright/admin-v3')
    output.mkdir(parents=True, exist_ok=True)
    try:
        while not server.started:
            await asyncio.sleep(.05)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='chrome', headless=True)
            page = await browser.new_page(viewport={'width': 1536, 'height': 1100})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            await page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
            await page.goto(origin)
            await page.get_by_label('管理员密码').fill('isolated-password')
            await page.get_by_role('button', name='登录', exact=True).click()
            await expect(page.locator('#video-customer-rows tr')).to_have_count(2)
            await page.screenshot(path=str(output / '01-customer-balances.png'), full_page=True)
            customer = page.locator('#video-customer-rows tr').filter(has_text=rig.owner)
            await customer.get_by_role('button', name='2 条异常', exact=True).click()
            await expect(page.locator('#record-table tbody tr')).to_have_count(2)
            await expect(page.locator('#task-drawer')).to_be_hidden()
            await page.locator('[data-tab="balances"]').click()
            await customer.get_by_role('button', name='生成记录', exact=True).click()
            await expect(page.locator('#record-table tbody tr')).to_have_count(3)
            await page.locator('#clear-customer').click()
            await expect(page.locator('#record-heading')).to_have_text('生成记录 · 全部客户')
            await expect(page.locator('#record-scope')).to_have_text('查询范围：全部客户')
            await page.locator('#record-table tbody tr').filter(has_text=normal).get_by_role('button').click()
            await expect(page.locator('#reconcile-form')).to_be_hidden()
            drawer_box = await page.locator('#task-drawer').bounding_box()
            for column in (4, 5, 7):
                box = await page.locator(f'#record-table th:nth-child({column})').bounding_box()
                assert box['x'] + box['width'] <= drawer_box['x'], (column, box, drawer_box)
            narrow_width = (await page.locator('#video-admin').bounding_box())['width']
            await page.screenshot(path=str(output / '02a-normal-readonly.png'), full_page=True)
            await page.locator('#task-close').click()
            assert (await page.locator('#video-admin').bounding_box())['width'] > narrow_width
            await page.locator('#record-table tbody tr').filter(has_text=task).get_by_role('button').click()
            await expect(page.locator('#task-summary')).to_contain_text('已解冻')
            await expect(page.locator('#task-result')).to_have_value('')
            await expect(page.locator('#task-operator')).to_be_empty()
            await page.screenshot(path=str(output / '02-records-detail.png'), full_page=True)
            await page.locator('#task-result').select_option('investigating')
            await page.locator('#task-operator').fill('浏览器验收')
            await page.locator('#task-reason').fill('迟到回执核实中')
            async def lose_response(route):
                await route.fetch()
                await page.route('**/api/video/tasks/' + task,
                                 lambda r: r.fulfill(status=503, json={'detail': '模拟读取中断'}), times=1)
                await route.abort()
            await page.route('**/operations', lose_response, times=1)
            await page.locator('#task-followup').click()
            await expect(page.locator('#task-message')).to_contain_text('操作结果待确认')
            await expect(page.locator('#task-followup')).to_be_disabled()
            await page.screenshot(path=str(output / '03a-response-unknown.png'), full_page=True)
            await page.locator('#task-refresh').click()
            await expect(page.locator('#task-message')).to_contain_text('原操作已核实')
            await expect(page.locator('#task-reason')).to_have_value('迟到回执核实中')
            await page.screenshot(path=str(output / '03-followup.png'), full_page=True)
            await page.locator('#task-result').select_option('platform_cost')
            await page.locator('#task-finish').click()
            await expect(page.locator('#task-message')).to_contain_text('结案成功')
            await page.locator('#task-close').click()
            await page.locator('[data-tab="balances"]').click()
            await customer.get_by_role('button', name='1 条异常', exact=True).click()
            await expect(page.locator('#record-table tbody tr')).to_have_count(1)
            await expect(page.locator('#task-release')).to_be_visible()
            await page.locator('#task-result').select_option('released')
            await page.locator('#task-operator').fill('浏览器验收')
            await page.locator('#task-reason').fill('核对原冻结与无在途请求')
            with creation_guard(rig.store.path):
                await page.locator('#task-refresh').click()
                await expect(page.locator('#task-blocked')).to_contain_text('请求执行中')
                await expect(page.locator('#task-release')).to_be_hidden()
                await page.screenshot(path=str(output / '04a-condition-blocked.png'), full_page=True)
            await page.locator('#task-refresh').click()
            await expect(page.locator('#task-release')).to_be_visible()
            await expect(page.locator('#task-reason')).to_have_value('核对原冻结与无在途请求')
            await page.screenshot(path=str(output / '04-release-confirm.png'), full_page=True)
            await page.locator('#task-release').click()
            await expect(page.locator('#release-confirm')).to_be_visible()
            await page.screenshot(path=str(output / '04b-confirm-dialog.png'), full_page=True)
            submitting, proceed = asyncio.Event(), asyncio.Event()
            async def hold_submission(route):
                submitting.set()
                await proceed.wait()
                await route.continue_()
            await page.route('**/operations', hold_submission, times=1)
            try:
                await page.locator('#release-confirm-submit').click()
                await asyncio.wait_for(submitting.wait(), timeout=5)
                await expect(page.locator('#task-release')).to_be_disabled()
                await page.screenshot(path=str(output / '04c-submitting.png'), full_page=True)
            finally:
                proceed.set()
            await expect(page.locator('#task-message')).to_contain_text('解冻成功')
            await expect(page.locator('#task-release')).to_be_hidden()
            await page.screenshot(path=str(output / '05-release-success.png'), full_page=True)
            await page.locator('#task-close').click()
            await expect(page.locator('#record-message')).to_contain_text('当前没有待核对异常')
            await page.screenshot(path=str(output / '06-no-exceptions.png'), full_page=True)
            await page.locator('#record-review').select_option('processed')
            await page.locator('#record-filters button').first.click()
            await expect(page.locator('#record-table tbody tr')).to_have_count(2)
            await page.locator('[data-tab="balances"]').click()
            await customer.get_by_role('button', name='0 条异常', exact=True).click()
            await expect(page.locator('#record-review')).to_have_value('pending')
            await expect(page.locator('#record-message')).to_contain_text('当前没有待核对异常')
            await page.locator('[data-tab="records"]').click()
            await page.locator('#record-status').select_option('ready')
            await page.locator('#record-filters button').first.click()
            await expect(page.locator('#record-table tbody tr')).to_have_count(0)
            await page.locator('[data-tab="balances"]').click()
            await customer.get_by_role('button', name='生成记录', exact=True).click()
            await expect(page.locator('#record-status')).to_have_value('')
            await expect(page.locator('#record-table tbody tr')).to_have_count(3)
            await page.route('**/api/video/records?*',
                             lambda r: r.fulfill(status=503, json={'detail': '模拟加载失败'}), times=1)
            await page.locator('#record-filters button').first.click()
            await expect(page.locator('#record-message')).to_contain_text('读取失败')
            await page.screenshot(path=str(output / '07-load-failure.png'), full_page=True)
            assert not errors
            await browser.close()
    finally:
        server.should_exit = True
        await running
        listener.close()


@pytest.mark.asyncio
async def test_delivery_drawer_layout_and_scope(env, rig, tmp_path):
    client, *_ = env
    task = (await create_job(client, 5)).json()['id']
    rig.poll(1)
    for key, (identifier, spec) in rig.sim.jobs.items():
        rig.sim.jobs[key] = (identifier, {**spec, 'duration': 10})
    rig.poll(1)
    with rig.store.connect() as db:
        db.execute('UPDATE video_customers SET note=? WHERE id=?', ('客户长备注' * 70, rig.owner))
        db.execute('UPDATE video_jobs SET error=?,upstream_id=? WHERE id=?',
                   ('LongErrorWithoutSpaces' * 60, 'long-upstream-' * 30, task))
        for n in range(22):
            row = dict(rig.video.job(db, rig.owner, task))
            row.update(id=f'{n:032x}', request_key=f'scope-{n}', upstream_key=f'scope-{n}',
                       upstream_id=None, exception_kind='', status='unavailable')
            db.execute('INSERT INTO video_jobs (' + ','.join(row) + ') VALUES (' + ','.join('?' * len(row)) + ')', tuple(row.values()))
    admin_client(rig, tmp_path)
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    origin = f'http://127.0.0.1:{listener.getsockname()[1]}'
    server = uvicorn.Server(uvicorn.Config(create_admin_app(rig.store, tmp_path, rig.video), lifespan='off', log_level='warning'))
    running = asyncio.create_task(server.serve(sockets=[listener]))
    output = Path('output/playwright/admin-v3-fixes')
    output.mkdir(parents=True, exist_ok=True)
    try:
        while not server.started:
            await asyncio.sleep(.05)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel='chrome', headless=True)
            page = await browser.new_page(viewport={'width': 1536, 'height': 1100})
            errors, queries = [], []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.on('request', lambda r: queries.append(r.url) if '/api/video/records?' in r.url else None)
            await page.route('**/*', lambda r: r.continue_() if r.request.url.startswith(origin) else r.abort())
            await page.goto(origin)
            await page.get_by_label('管理员密码').fill('isolated-password')
            await page.get_by_role('button', name='登录', exact=True).click()
            customer = page.locator('#video-customer-rows tr').filter(has_text=rig.owner)
            await customer.get_by_role('button', name='生成记录', exact=True).click()
            await page.locator('#record-next').click()
            await expect(page.locator('#record-page')).to_contain_text('第 2 页')
            await page.locator('#record-start').fill('2020-01-01')
            await page.locator('#clear-customer').click()
            await expect(page.locator('#record-heading')).to_have_text('生成记录 · 全部客户')
            await expect(page.locator('#record-page')).to_contain_text('第 1 页')
            await expect(page.locator('#record-start')).to_have_value('2020-01-01')
            from urllib.parse import parse_qs, urlsplit
            params = parse_qs(urlsplit(queries[-1]).query, keep_blank_values=True)
            assert params['customer'] == [''] and params['page'] == ['1'] and 'start' in params
            await page.locator('[data-tab="balances"]').click()
            await customer.get_by_role('button', name='1 条异常', exact=True).click()
            await expect(page.locator('#record-heading')).to_contain_text(rig.owner)
            await expect(page.locator('#task-return')).to_be_visible()
            await page.locator('#task-result').select_option('released')
            await expect(page.locator('#task-finish')).to_be_disabled()
            await page.locator('#task-operator').fill('浏览器验收')
            await page.locator('#task-reason').fill('核实原成片规格错误，确认不可恢复')
            metrics = []
            for width in (1536, 1280):
                await page.set_viewport_size({'width': width, 'height': 1100})
                drawer = await page.locator('#task-drawer').bounding_box()
                columns = []
                for column in (4, 5, 7):
                    box = await page.locator(f'#record-table th:nth-child({column})').bounding_box()
                    assert box['x'] + box['width'] <= drawer['x']
                    columns.append(box)
                metrics.append({'viewport': width, 'drawer': drawer, 'columns': columns})
                await page.locator('#task-drawer').evaluate('(e) => e.scrollTop = 0')
                await page.screenshot(path=str(output / f'desktop-{width}.png'), full_page=False)
            for width in (1536, 390):
                await page.set_viewport_size({'width': width, 'height': 1100 if width == 1536 else 844})
                await page.locator('#task-return').click()
                await expect(page.locator('#release-confirm-text')).to_contain_text('实际退回：7')
                box = await page.locator('#release-confirm').bounding_box()
                assert box['x'] >= 0 and box['x'] + box['width'] <= width
                assert await page.locator('#release-confirm-submit').is_visible()
                assert await page.locator('#task-drawer').evaluate('(e) => e.scrollWidth <= e.clientWidth')
                await page.screenshot(path=str(output / f'confirm-{width}.png'), full_page=False)
                await page.locator('#release-cancel').click()
            await page.locator('#task-close').click()
            await expect(page.locator('#task-drawer')).to_be_hidden()
            await expect(page.locator('#record-heading')).to_contain_text(rig.owner)
            await page.locator('#record-table tbody button').click()
            await page.locator('#task-result').select_option('released')
            await page.locator('#task-operator').fill('浏览器验收')
            await page.locator('#task-reason').fill('确认原成片不可恢复')
            await page.locator('#task-return').click()
            async def lose_financial_response(route):
                await route.fetch()
                await route.abort()
            await page.route('**/operations', lose_financial_response, times=1)
            await page.locator('#release-confirm-submit').click()
            await expect(page.locator('#task-message')).to_contain_text('原操作已核实')
            await expect(page.locator('#reconcile-form')).to_be_hidden()
            await expect(page.locator('#task-summary')).to_contain_text('已解冻')
            await page.screenshot(path=str(output / 'mobile-return-success.png'), full_page=False)
            await page.locator('#task-close').click()
            await page.set_viewport_size({'width': 1536, 'height': 1100})
            await page.screenshot(path=str(output / 'closed-restored.png'), full_page=False)
            import json
            (output / 'layout-metrics.json').write_text(json.dumps(metrics, indent=2))
            assert not errors
            with rig.store.connect() as db:
                assert db.execute("SELECT COUNT(*) FROM video_ledger WHERE task_id=? AND kind='release'", (task,)).fetchone()[0] == 1
            await browser.close()
    finally:
        server.should_exit = True
        await running
        listener.close()
