"""Exercise real DOM handling in isolated, offline Chrome. Never dispatch a send."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import html
import json

from patchright.async_api import async_playwright, Error as BrowserError
import pytest
import pytest_asyncio

from app.browser import douyin_dm_editor as dm, douyin_dm_batch_sender as batch_sender, hub_actions


PEER = "fixture_only"
URL = f"https://www.douyin.com/user/{PEER}"
EDITOR = ('<div class="messageEditorinputArea" data-slate-editor="true" '
          'contenteditable="true" data-placeholder="发送消息"></div>')
BUTTON = ('<div class="messageMsgInputpopupInputAction">'
          '<svg class="e2e-send-msg-btn messageMsgInputpublishRedBtn" width="35" height="35">'
          '<rect width="35" height="35"/></svg></div>')
STYLE = '<style>[contenteditable]{border:1px solid grey;min-height:24px}</style>'
HEADER = f'<header><a href="/user/{PEER}">测试账号</a></header>'
PROFILE = (Path(__file__).parent / "fixtures/douyin_profile_actions.html").read_text("utf-8-sig")
INBOX = '<nav><button onclick="document.body.dataset.inbox=1">私信</button></nav>'


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["关注", "已关注", "互相关注"])
async def test_profile_entry_excludes_navigation_and_hidden_copy(offline_page, label):
    page = offline_page
    await page.set_content(INBOX + '<div hidden>' + PROFILE + '</div>' +
                           '<main>' + PROFILE.replace("关注", label) + '</main>')
    entry = batch_sender._batch_profile_dm_entry(page)
    assert await entry.count() == 1
    assert await entry.evaluate("b => !!b.closest('main') && b.innerText === '私信'")
    await entry.click(timeout=1500)
    assert not await page.locator("body").get_attribute("data-inbox")


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["reverse", "normal", "only_dm", "nested", "disabled_copy"])
async def test_batch_profile_actions_without_follow_dependency(offline_page, layout):
    page = offline_page
    dm_button = '<button class="semi-button semi-button-secondary"><span class="semi-button-content">私信</span></button>'
    follow = '<button data-e2e="user-info-follow-btn">关注</button>'
    reverse = dm_button + follow
    normal = follow + dm_button
    actions = {
        "reverse": '<div>' + reverse + '</div><div hidden>' + normal + '</div>',
        "normal": '<div hidden>' + reverse + '</div><div>' + normal + '</div>',
        "only_dm": '<button>私信</button>',
        "nested": '<div><div>' + dm_button + '</div></div>',
        "disabled_copy": '<button disabled>私信</button><button aria-disabled="true">私信</button>' + dm_button,
    }[layout]
    await page.set_content('<nav>' + dm_button + '</nav><aside>' + dm_button + '</aside>' +
                           '<div id="profile"><div data-e2e="user-info"></div><div>' +
                           actions + '<button>私信设置</button></div></div>')
    entry = batch_sender._batch_profile_dm_entry(page)
    assert await entry.count() == 1
    assert await entry.evaluate("b => !!b.closest('#profile') && b.innerText === '私信'")
    await entry.click(timeout=1500)
    if layout == "reverse":
        assert await hub_actions._douyin_profile_dm_entry(page).count() == 0


@pytest.mark.asyncio
async def test_batch_standalone_dm_without_profile_marker(offline_page):
    button = '<button class="semi-button"><span class="semi-button-content">私信</span></button>'
    await offline_page.set_content('<nav>' + button + '</nav><main>' + button + '</main>')
    entry = batch_sender._batch_profile_dm_entry(offline_page)
    assert await entry.count() == 1 and await entry.evaluate("b => !!b.closest('main')")


@pytest.mark.asyncio
async def test_profile_entry_never_falls_back_to_global_text(offline_page):
    page = offline_page
    entry = batch_sender._batch_profile_dm_entry(page)
    await page.set_content(INBOX + '<button>私信</button><nav>' + PROFILE + '</nav>')
    assert await entry.count() == 0
    await page.set_content(INBOX + PROFILE * 2)
    assert await entry.count() == 2
    with pytest.raises(BrowserError, match="strict mode violation"):
        await entry.wait_for(state="visible", timeout=1500)


@pytest.mark.asyncio
async def test_profile_entry_waits_for_late_profile_actions(offline_page):
    page = offline_page
    await page.set_content(INBOX)
    await page.evaluate("s => setTimeout(() => document.body.insertAdjacentHTML('beforeend',s),150)", PROFILE)
    await batch_sender._batch_profile_dm_entry(page).click(timeout=2000)
    assert not await page.locator("body").get_attribute("data-inbox")


@pytest.mark.asyncio
async def test_profile_click_while_deferred_script_blocks_domcontentloaded(offline_page, monkeypatch):
    page = offline_page
    blocked = asyncio.Event()
    release = asyncio.Event()

    async def local(route):
        if route.request.url == URL:
            await route.fulfill(content_type="text/html;charset=utf-8", body=INBOX + PROFILE + """
                <script>document.querySelector('[data-e2e=user-info-follow-btn] + button')
                    .onclick = () => document.body.dataset.opened = 'yes'</script>
                <script defer src="/slow.js"></script>""")
        elif route.request.url.endswith("/slow.js"):
            blocked.set()
            await release.wait()
            await route.fulfill(content_type="application/javascript", body="void 0")
        else:
            await route.abort()

    async def stop_after_entry(current, peer, **kwargs):
        assert blocked.is_set() and not release.is_set()
        assert await current.evaluate("document.readyState") == "interactive"
        assert await current.locator("body").get_attribute("data-opened") == "yes"
        assert not await current.locator("body").get_attribute("data-inbox")
        return None, "offline-stop"

    await page.route("**/*", local)
    manager = SimpleNamespace(douyin_dm_batch_page=AsyncMock(return_value=page))
    monkeypatch.setattr(batch_sender, "wait_for_composer", stop_after_entry)
    submit = AsyncMock()
    try:
        result = await asyncio.wait_for(batch_sender.send_douyin_batch_dm(manager, object(), "douyin",
            target_sec_uid=PEER, text="offline", batch_id=1, on_submit=submit), 10)
        assert result == (False, "offline-stop")
        submit.assert_not_called()
    finally:
        release.set()
        await page.wait_for_load_state("domcontentloaded", timeout=5000)


@pytest.mark.asyncio
async def test_failure_shape_in_offline_chrome(offline_page):
    page = offline_page
    secret = "PRIVATE_BODY_829"
    body = panel('<textarea readonly>PRIVATE_BODY_829</textarea><div role="alert">无法私信</div>')
    await page.set_content(STYLE + '<input type="search" value="PRIVATE_BODY_829">' +
                           '<iframe srcdoc="' + html.escape(body) + '"></iframe>')
    initial = tuple(page.context.pages)
    extra = await page.context.new_page()
    try:
        shape = await dm.failure_shape(page, initial)
        assert shape["new_tabs"] == 1 and shape["frame_count"] == 2
        assert shape["frames"][0]["candidates"][0]["search"]
        inner = shape["frames"][1]
        assert inner["restricted"] and inner["panel_count"] == 1
        assert inner["candidates"][0]["disabled"] and inner["candidates"][0]["textarea"]
        assert all(s not in json.dumps(shape, ensure_ascii=False) for s in
                   (secret, PEER, "测试账号", "无法私信", "https://"))
    finally:
        await extra.close()


@pytest.mark.asyncio
async def test_batch_restriction_captures_without_submission(offline_page, monkeypatch):
    page = offline_page
    await page.set_content(INBOX + PROFILE + panel('<div role="alert">当前无法发送消息</div>'))
    manager = SimpleNamespace(douyin_dm_batch_page=AsyncMock(return_value=page))
    monkeypatch.setattr(page, "goto", AsyncMock())
    monkeypatch.setattr(batch_sender, "human_wait", AsyncMock())
    submit = AsyncMock()
    captured = []
    ok, error = await batch_sender.send_douyin_batch_dm(manager, object(), "douyin", target_sec_uid=PEER,
        text="PRIVATE", batch_id=1, on_submit=submit,
        on_page_failure=lambda stage, shape: captured.append((stage, shape)))
    assert not ok and "state=restricted" in error
    assert captured[0][0] == "editor_lookup" and captured[0][1]["frames"][0]["restricted"]
    assert captured[0][1]["before_entry"]["visible_message_rows"] == 0
    assert sum(captured[0][1]["skipped_by_source"].values()) == 0
    submit.assert_not_called()


def panel(editor=EDITOR, header=HEADER):
    return (f'<section role="dialog">{header}<div class="messageMsgInputinputRow">'
            f'{editor}{BUTTON}</div></section>')


def floating(header=HEADER.replace('<header>', '<header data-e2e="chat-header">')):
    return panel(header=header).replace(' role="dialog"', '')


def stack(phase="empty"):
    # Structural allowlist from the two supplied DOM samples. No profile data.
    return (Path(__file__).parent / "fixtures" / f"douyin_stack_{phase}.html").read_text("utf-8")


SHELL = '<div class="StackLayoutpagespageRoot"><input type="text"></div>'


def conversation_item(name, uid=""):
    # Both supplied samples have no peer ID. Only synthetic variants add it.
    attr = f' data-peer-sec-uid="{uid}"' if uid else ""
    return (f'<div class="conversationConversationItemwrapper" data-e2e="conversation-item"{attr}>'
            '<div class="conversationConversationItemrowArea1"><div class="commonIMAvataravatarContainer"></div></div>'
            '<div class="conversationConversationItemrowArea2"><div class="conversationConversationItemtitleWrapper">'
            f'<div class="conversationConversationItemtitle">{name}</div></div>'
            f'<pre class="ConversationItemHinttextBox"><a href="/user/{PEER}">PRIVATE_PREVIEW</a></pre></div></div>')


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["late", "retained", "same_root", "list_only", "wrong", "loading", "hidden", "child"])
async def test_chat_priority_without_reopening(offline_page, mode, monkeypatch):
    if mode != "late":
        monkeypatch.setattr(dm, "POLL_SECONDS", 0.25)
    page = offline_page
    await page.set_content(STYLE + INBOX + PROFILE)
    entry = batch_sender._batch_profile_dm_entry(page)
    ctx = await dm.capture_entry(entry, "测试账号")
    trace = []
    try:
        chat = stack()
        if mode == "wrong":
            chat = chat.replace("测试账号", "其他账号")
        if mode == "hidden":
            chat = "<div hidden>" + chat + "</div>"
        if mode == "child":
            chat = '<iframe srcdoc="' + html.escape(STYLE + panel()) + '"></iframe>'
        await page.evaluate("""([mode, old, target, chat]) => {
            const state = document.body.dataset;
            state.opens = state.closes = state.picks = '0';
            document.querySelector('[data-e2e=user-info-follow-btn] + button').onclick = () => {
                state.opens = String(+state.opens + 1);
                const list = document.createElement('div');
                list.className = 'StackLayoutpagespageRoot';
                list.innerHTML = '<button class="StackLayoutStackTitleBarcloseImPage">关闭</button>' + old;
                document.body.append(list);
                list.querySelector('button').onclick = () => { state.closes='1'; list.remove(); };
                list.onclick = () => { state.picks='1'; };
                const delay = mode === 'late' ? 10000 : 150;
                setTimeout(() => list.insertAdjacentHTML('afterbegin', target), delay);
                if (mode === 'list_only') return;
                setTimeout(() => {
                    if (mode === 'late') list.outerHTML = chat;
                    else if (mode === 'same_root') {
                        const el = document.createElement('div');
                        el.innerHTML = chat;
                        list.innerHTML = el.firstElementChild.innerHTML;
                    } else {
                        document.body.insertAdjacentHTML('beforeend', chat);
                        if (mode === 'loading') {
                            const row = document.querySelector('.messageMsgInputinputRow');
                            row.hidden = true;
                            setTimeout(() => row.hidden=false, 600);
                        }
                    }
                }, delay + 650);
            };
        }""", [mode, conversation_item("旧联系人"), conversation_item("其他联系人"), chat])
        await entry.click()
        limit = {"late": 15500, "list_only": 4100}.get(mode, 2700)
        composer, error = await dm.wait_for_composer(
            page, PEER, entry=ctx, timeout_ms=limit,
            on_progress=lambda step, data: trace.append((step, data)))
        state = await page.evaluate("() => ({...document.body.dataset})")
        assert state["opens"] == "1" and state["closes"] == state["picks"] == "0"
        assert any(step == "list_waiting" for step, _ in trace), trace
        assert trace[-1][1]["list_checks"] > 0
        if mode in ("list_only", "hidden", "wrong"):
            assert not composer and "超时" in error, error
            assert ("state=wrong_peer" if mode == "wrong" else "state=list_waiting") in error
        else:
            assert composer and await composer.check() == "ready", error
            assert trace[-1][1]["route"] == ("panel_id" if mode == "child" else "list_to_chat")
            assert not (await composer.editor.inner_text()).strip()
            if mode == "loading":
                assert any(step == "no_editor" for step, _ in trace)
    finally:
        await ctx.dispose()


@pytest.mark.asyncio
async def test_delayed_conversation_list(offline_page, monkeypatch):
    page = offline_page
    for mode in ("second", "no_id", "duplicate", "missing", "stuck", "linked", "wrong_header", "visual"):
        await page.set_content(STYLE + '<button>私信</button>')
        ctx = await dm.capture_entry(page.locator("button"), "测试账号")
        try:
            other = conversation_item("其他账号", "other")
            target = conversation_item("测试账号", PEER if mode in ("linked", "second") else "")
            if mode == "missing":
                target = ""
            if mode == "duplicate":
                target += conversation_item("测试账号")
            chat = stack().replace("测试账号", "其他人") if mode == "wrong_header" else stack()
            await page.evaluate("""([other,target,chat,mode]) => {
                const list = document.createElement('div');
                list.className='StackLayoutpagespageRoot';
                document.body.append(list);
                list.innerHTML = other;
                list.onclick = event => {
                    const selected = event.target.closest('[data-e2e]');
                    document.body.dataset.clicks = String(Number(document.body.dataset.clicks || 0)+1);
                    document.body.dataset.selected = selected === list.firstElementChild ? "first" : "second";
                    if (mode !== "stuck") list.outerHTML = chat;
                };
                setTimeout(() => {
                    list.insertAdjacentHTML(["second","visual"].includes(mode) ? 'beforeend' : 'afterbegin',target);
                    if (mode === 'visual') {
                        list.style.cssText='display:flex;flex-direction:column-reverse';
                    }
                }, 120);
            }""", [other, target, chat, mode])
            trace = {}
            ticks = []
            def progress(step, fields):
                trace.update(fields)
                ticks.append(asyncio.get_running_loop().time())
            if mode == "second":
                assert dm.POLL_SECONDS == 2.0
            else:
                monkeypatch.setattr(dm, "POLL_SECONDS", 0.25)
            composer, error = await dm.wait_for_composer(page, PEER, entry=ctx,
                timeout_ms=4900 if mode=="second" else 1550, on_progress=progress)
            assert "id_matches" not in trace and "PRIVATE_PREVIEW" not in error
            if mode in ("second", "missing"):
                assert not composer and "state=list_waiting" in error and not trace["first_name_match"]
                assert not await page.locator("body").get_attribute("data-clicks")
                if mode == "second":
                    assert len(ticks) == 3 and all(b-a >= 1.95 for a,b in zip(ticks,ticks[1:]))
                continue
            assert trace["first_name_match"]
            assert await page.locator("body").get_attribute("data-clicks") == "1"
            assert await page.locator("body").get_attribute("data-selected") == ("second" if mode=="visual" else "first")
            if mode in ("wrong_header", "stuck"):
                assert not composer and ("state=wrong_peer" if mode=="wrong_header" else "state=list_opening") in error
            else:
                assert composer and await composer.check() == "ready", error
                assert trace["route"] == "list_first_name"
        finally:
            await ctx.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["first", "last", "nested", "existing", "delayed", "transition"])
async def test_stack_ignores_non_chat_roots(offline_page, mode, monkeypatch):
    monkeypatch.setattr(dm, "POLL_SECONDS", 0.25)
    page = offline_page
    await page.set_content(STYLE + '<button>私信</button>' + (SHELL if mode == "existing" else ""))
    ctx = await dm.capture_entry(page.locator("button"), "测试账号")
    try:
        body = {"first": SHELL + stack(), "last": stack() + SHELL,
                "nested": SHELL.replace("</div>", stack() + "</div>"),
                "existing": stack(), "delayed": SHELL, "transition": stack() * 2}[mode]
        await page.evaluate("s => document.body.insertAdjacentHTML('beforeend', s)", body)
        if mode in ("transition", "delayed"):
            await page.evaluate("""([mode, chat]) => setTimeout(() => {
                if (mode === 'transition') document.querySelector('.StackLayoutpagespageRoot').remove();
                else document.body.insertAdjacentHTML('beforeend', chat);
            }, 250)""", [mode, stack()])
        composer, error = await dm.wait_for_composer(page, PEER, entry=ctx, timeout_ms=2000)
        assert composer and await composer.check() == "ready", error
        await page.evaluate("s => document.body.insertAdjacentHTML('beforeend', s)", stack())
        assert await composer.check() == "ambiguous"
    finally:
        await ctx.dispose()


@pytest.mark.asyncio
async def test_stack_distinguishes_loading_and_missing_peer(offline_page):
    page = offline_page
    for body, state in [(SHELL, "shell_only"),
                        (stack().replace('contenteditable="true"', 'contenteditable="false"'), "no_editor"),
                        (SHELL + stack().replace('测试账号', ''), "unknown_peer"),
                        (SHELL + stack().replace('测试账号', '其他账号'), "wrong_peer"),
                        (SHELL.replace('<input type="text">', '<div role="alert">无法私信</div>'), "restricted"),
                        (stack() * 2, "ambiguous")]:
        await page.set_content(STYLE + '<button>私信</button>')
        ctx = await dm.capture_entry(page.locator("button"), "测试账号")
        try:
            await page.evaluate("s => document.body.insertAdjacentHTML('beforeend', s)", body)
            c, error = await dm.wait_for_composer(page, PEER, entry=ctx, timeout_ms=650)
            assert not c and f"state={state}" in error, error
            if state == "ambiguous":
                assert "超时" in error and "editors=2" in error
        finally:
            await ctx.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["same_no_id", "different_no_id", "different_with_id", "disappear"])
async def test_list_match_ignores_images(offline_page, mode, monkeypatch):
    monkeypatch.setattr(dm, "POLL_SECONDS", 0.25)
    page = offline_page

    async def image(route):
        await route.fulfill(content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"/>')

    await page.route("**/fixture-avatar-*", image)
    avatar = '<img src="/fixture-avatar-1">'
    await page.set_content(STYLE + '<title>测试账号的抖音</title><button>私信</button>' +
                           '<div data-e2e="user-avatar">' + avatar + '</div>')
    ctx = await dm.capture_entry(page.locator("button"), "测试账号")
    try:
        row_avatar = avatar.replace("-1", "-2") if mode.startswith("different") else avatar
        row = conversation_item("测试账号", PEER if mode == "different_with_id" else "").replace('avatarContainer"></div>', 'avatarContainer">' + row_avatar + '</div>')
        head_avatar = avatar.replace("-1", "-3")
        chat = stack().replace('ChatHeaderuser">', 'ChatHeaderuser"><div class="commonIMAvataravatarContainer">' + head_avatar + '</div>')
        await page.evaluate("""([old, row, chat, vanish]) => {
            const list = document.createElement('div');
            list.className = 'StackLayoutpagespageRoot';
            document.body.append(list);
            list.innerHTML = old;
            list.onclick = event => {
                document.body.dataset.selected = event.target.closest('[data-e2e]').querySelector('.conversationConversationItemtitle').textContent;
                list.outerHTML = chat;
            };
            setTimeout(() => {
                if (vanish) list.remove();
                else list.insertAdjacentHTML('afterbegin',row);
            }, 250);
        }""", [conversation_item("其他账号"), row, chat, mode == "disappear"])
        trace = {}
        composer, error = await dm.wait_for_composer(page, PEER, entry=ctx, timeout_ms=2400,
            on_progress=lambda step, fields: trace.update(fields))
        assert not any("avatar" in key for key in trace)
        assert await page.locator("aside").count() == 0
        selected = await page.locator("body").get_attribute("data-selected")
        if mode != "disappear":
            assert composer and await composer.check() == "ready", error
            assert trace["route"] == "list_first_name" and selected == "测试账号"
        else:
            assert not composer and not selected
            assert "peak_rows=1" in error, error
    finally:
        await ctx.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["delayed", "persistent", "id_disappears", "id_recovers"])
async def test_initial_peer_switch(offline_page, mode, monkeypatch):
    monkeypatch.setattr(dm, "POLL_SECONDS", 0.25)
    page = offline_page
    await page.set_content(STYLE + '<button>私信</button>')
    ctx = await dm.capture_entry(page.locator("button"), "测试账号")
    trace = []
    try:
        await page.evaluate("""([chat, mode, peer]) => {
            document.body.insertAdjacentHTML('beforeend', chat);
            const root = document.querySelector('.StackLayoutpagespageRoot');
            const title = root.querySelector('.StackLayoutStackChatHeadertitle');
            title.textContent = '旧会话';
            if (mode.startsWith('id_')) root.dataset.peerSecUid = 'other';
            if (mode !== 'persistent') setTimeout(() => {
                title.textContent = '测试账号';
                if (mode === 'id_recovers') root.dataset.peerSecUid = peer;
                else delete root.dataset.peerSecUid;
            }, 450);
        }""", [stack(), mode, PEER])
        composer, error = await dm.wait_for_composer(
            page, PEER, entry=ctx, timeout_ms=2300,
            on_progress=lambda stage, data: trace.append((stage, data)))
        assert trace[0][0] == "switching_peer"
        assert trace[-1][1]["mismatch_checks"] >= 1
        assert not (await page.locator("[contenteditable]").inner_text()).strip()
        if mode in ("persistent", "id_disappears"):
            assert composer is None and "超时" in error and "state=wrong_peer" in error
        else:
            assert composer and await composer.check() == "ready", error
            assert trace[-1][0] == "ready"
            assert trace[-2][1]["state"] == "switching_peer"
            await composer.editor.fill("离线验证")
            await page.locator(".StackLayoutStackChatHeadertitle").evaluate("el=>el.innerText='其他账号'")
            assert await asyncio.wait_for(composer.send_button(), 2) == (None, "wrong_peer")
    finally:
        await ctx.dispose()


@pytest.mark.asyncio
async def test_stack_entry_and_changes(offline_page):
    page = offline_page
    for mode, expected in [("empty", "ready"), ("filled", "draft"), ("stale", "stale_panel"),
                           ("duplicate", "ambiguous"), ("wrong", "wrong_peer"),
                           ("conflict", "wrong_peer"), ("missing", "unknown_peer")]:
        title = "" if mode == "missing" else "<title>测试账号的抖音</title>"
        await page.set_content(STYLE + title + '<button>私信</button>' +
                               (stack() if mode == "stale" else ""))
        entry = page.get_by_text("私信", exact=True)
        ctx = await dm.capture_entry(entry, "其他账号" if mode == "conflict" else "")
        body = stack("filled" if mode == "filled" else "empty")
        if mode == "wrong":
            body = body.replace("测试账号", "其他账号")
        if mode != "stale":
            await page.evaluate("s => document.body.insertAdjacentHTML('beforeend',s)",
                                body * (2 if mode == "duplicate" else 1))
        c, error = await dm.wait_for_composer(page, PEER, entry=ctx, timeout_ms=800)
        if expected != "ready":
            assert not c and f"state={expected}" in error, error
        else:
            assert c and await c.check() == "ready", error
            if mode == "empty":
                await c.editor.fill("离线验证")
                await c.editor.evaluate("el => el.removeAttribute('data-placeholder')")
                await page.locator(".e2e-send-msg-btn").evaluate(
                    "el => el.classList.add('messageMsgInputpublishRedBtn')")
            button, state = await c.send_button()
            assert button and state == "ready" and await c.check(button) == "ready"
            await page.locator(".StackLayoutStackChatHeadertitle").evaluate(
                "el => el.textContent = '其他账号'")
            assert await c.check(button) == "wrong_peer"
        await ctx.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", [False, True])
@pytest.mark.parametrize("batch", [True, False])
async def test_stack_stops_at_submit_boundary(offline_page, monkeypatch, switch, batch):
    page = offline_page
    title = "" if batch else "<title>测试账号的抖音</title>"
    await page.set_content(STYLE + INBOX + PROFILE + title)
    await page.evaluate("""([html, change]) => {
        document.querySelector('[data-e2e=user-info-follow-btn] + button').onclick = () => {
            document.body.insertAdjacentHTML('beforeend', html);
            document.querySelector('[contenteditable]').oninput = e => {
                e.target.removeAttribute('data-placeholder');
                document.querySelector('.e2e-send-msg-btn').classList.add('messageMsgInputpublishRedBtn');
                if (change) document.querySelector('.StackLayoutStackChatHeadertitle').textContent='其他账号';
            };
        };
    }""", [SHELL + stack(), switch])
    manager = Mock(douyin_dm_batch_page=AsyncMock(return_value=page),
                   open_headed=AsyncMock(return_value=Mock(new_page=AsyncMock(return_value=page))))
    monkeypatch.setattr(page, "goto", AsyncMock())
    monkeypatch.setattr(batch_sender if batch else hub_actions, "human_wait", AsyncMock())
    boundary = Mock(side_effect=RuntimeError("offline-stop"))
    monkeypatch.setattr(page, "expect_request", boundary)
    submit = AsyncMock()
    sender = batch_sender.send_douyin_batch_dm if batch else hub_actions.send_dm
    ok, error = await sender(manager, object(), "douyin", target_sec_uid=PEER,
        text="离线验证", on_submit=submit,
        **({"batch_id": 1, "target_nickname": "测试账号"} if batch else {}))
    if batch:
        manager.open_headed.assert_not_called()
    else:
        manager.douyin_dm_batch_page.assert_not_called()
        page.goto.assert_awaited_once_with(URL, wait_until="domcontentloaded", timeout=30000)
    assert not ok and not submit.await_count
    assert boundary.call_count == (0 if switch else 1), error
    assert ("wrong_peer" if switch else "offline-stop") in error


@pytest.mark.asyncio
async def test_floating_composer_rechecks_peer_and_row(offline_page):
    page = offline_page
    await page.set_content(STYLE + floating())
    shape = (await dm.failure_shape(page, tuple(page.context.pages)))["frames"][0]
    assert shape["panel_count"] == 0 and shape["candidates"][0]["row"]
    composer, error = await dm.wait_for_composer(page, PEER, timeout_ms=1600)
    assert composer, error
    await composer.editor.fill("离线验证")
    button, state = await composer.send_button()
    assert state == "ready" and await composer.check(button) == "ready"
    await page.locator("header a").evaluate("a => a.href = '/user/other'")
    assert await composer.check(button) == "wrong_peer"


@pytest_asyncio.fixture
async def offline_page():
    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.launch(channel="chrome", headless=True, args=[
                "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
            ])
        except BrowserError as exc:
            if "not found" in str(exc).lower():
                pytest.skip("Local Chrome is required for the offline DOM tests")
            raise
        try:
            context = await browser.new_context(offline=True, service_workers="block")
            page = await context.new_page()
            requests = []

            async def local_only(route):
                request = route.request
                requests.append(request.method)
                if request.url == URL and request.method == "GET" and request.is_navigation_request():
                    await route.fulfill(body=STYLE + '<main></main>', content_type="text/html;charset=utf-8")
                else:
                    await route.abort()

            await context.route("**/*", local_only)
            await page.goto(URL)
            yield page
            assert requests == ["GET"]
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_editor_selection_and_peer_binding(offline_page):
    page = offline_page
    assert dm.EDITOR_TIMEOUT_MS == 60_000
    outside = '<div role="search" contenteditable="true">search</div>'
    for variant in (EDITOR, EDITOR.replace("发送消息", "输入消息"),
                    '<div data-slate-editor="true" contenteditable="true"></div>'):
        await page.set_content(STYLE + outside + panel(variant))
        composer, error = await dm.wait_for_composer(page, PEER, timeout_ms=1600)
        assert composer, error
        assert await composer.check() == "ready"
        await composer.editor.fill("离线验证")
        assert await page.locator('[role="search"]').inner_text() == "search"
        button, state = await composer.send_button()
        assert state == "ready" and button and await composer.check(button) == "ready"
        await page.locator("header a").evaluate("a => a.href = '/user/other'")
        assert await composer.check(button) == "wrong_peer"
    await page.set_content('<iframe srcdoc="' + html.escape(STYLE + panel()) + '"></iframe>')
    composer, error = await dm.wait_for_composer(page, PEER, timeout_ms=1600)
    assert composer and composer.frame != page.main_frame, error
    assert await composer.check() == "ready"
    await composer.editor.fill("离线验证")
    assert await composer.editor.inner_text() == "离线验证"


@pytest.mark.asyncio
async def test_unsafe_or_missing_conversations_stay_empty(offline_page):
    page = offline_page
    for body, state in [
        (EDITOR, "no_panel"),
        (floating(HEADER), "unbound_editor"),
        (HEADER + floating(""), "unbound_editor"),
        (floating().replace(PEER, "other"), "wrong_peer"),
        (floating('<header data-e2e="chat-header">匿名</header>'), "unknown_peer"),
        (floating() + floating(), "ambiguous"),
        (panel(header="<header>测试账号</header>"), "unknown_peer"),
        (panel(header=HEADER.replace(PEER, "other")), "wrong_peer"),
        (panel(header=HEADER.replace("href=\"/", "href=\"https://example.invalid/")), "unknown_peer"),
        (panel(header=HEADER + HEADER.replace(PEER, "other")), "wrong_peer"),
        (panel(header=f'<main><a href="/user/{PEER}">历史消息</a></main>'), "unknown_peer"),
        (panel(EDITOR + EDITOR.replace("发送消息", "输入消息")), "ambiguous"),
        (panel(EDITOR.replace('contenteditable="true"', 'contenteditable="false"')), "no_editor"),
        (panel('<div role="alert">当前无法发送消息</div>'), "restricted"),
        (panel(EDITOR.replace("<div", "<div hidden")), "no_editor"),
        (panel() + panel(), "ambiguous"),
    ]:
        await page.set_content(STYLE + body)
        composer, error = await dm.wait_for_composer(page, PEER, timeout_ms=500)
        assert composer is None and f"state={state}" in error, error
        assert "elapsed_ms=" in error and "editors=" in error
        assert PEER not in error and "测试账号" not in error
        assert "离线验证" not in await page.locator("body").inner_text()


@pytest.mark.asyncio
async def test_delayed_button_and_timeout(offline_page, monkeypatch):
    page = offline_page
    await page.set_content(STYLE + panel().replace(BUTTON, ""))
    assert await dm.entry_snapshot(page) == {
        "frame_count": 1, "panel_count": 1, "visible_message_rows": 1,
    }
    composer, error = await dm.wait_for_composer(page, PEER, timeout_ms=1600)
    assert composer, error
    with monkeypatch.context() as clock:
        clock.setattr(dm, "monotonic", Mock(side_effect=[0, 0, 11]))
        assert await composer.send_button() == (None, "no_unique_button")
    await composer.editor.evaluate(
        "(el, html) => setTimeout(() => el.insertAdjacentHTML('afterend', html), 250)", BUTTON)
    button, state = await composer.send_button()
    assert state == "ready" and button and await composer.check(button) == "ready"


@pytest.mark.asyncio
async def test_button_cannot_move_to_another_conversation(offline_page):
    page = offline_page
    other = panel(header=HEADER.replace(PEER, "other"))
    await page.set_content(STYLE + other + panel())
    composer, error = await dm.wait_for_composer(page, PEER, timeout_ms=1600)
    assert composer, error
    await composer.editor.fill("离线验证")
    assert await page.locator("section").first.locator("[contenteditable]").inner_text() == ""
    button, state = await composer.send_button()
    assert state == "ready" and await composer.check(button) == "ready"
    await button.evaluate("node => node.replaceWith(node.cloneNode(true))")
    assert await composer.check(button) == "changed"
    await page.evaluate("() => history.replaceState(null, '', '/user/other')")
    assert await composer.check() == "redirect"


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_peer", [False, True])
async def test_batch_stops_before_dispatch(offline_page, monkeypatch, switch_peer):
    page = offline_page
    changed = EDITOR.replace('发送消息', '输入消息')
    if switch_peer:
        changed = changed.replace('<div ', """<div oninput="document.querySelector('header a').href='/user/other'" """)
    await page.set_content(STYLE + INBOX + PROFILE +
                           panel(changed).replace("<section ", "<section hidden "))
    await page.evaluate("""() => {
        document.querySelector('[data-e2e=user-info-follow-btn] + button').onclick =
            () => setTimeout(() => document.querySelector('section').hidden=false, 100);
    }""")
    manager = SimpleNamespace(douyin_dm_batch_page=AsyncMock(return_value=page))
    # Navigation was fulfilled locally before installing the fixture. Interrupt
    # before the submit hook, even if the browser were unexpectedly online.
    monkeypatch.setattr(page, "goto", AsyncMock())
    monkeypatch.setattr(batch_sender, "human_wait", AsyncMock())
    boundary = Mock(side_effect=RuntimeError("offline-stop"))
    monkeypatch.setattr(page, "expect_request", boundary)
    submit = AsyncMock()
    ok, error = await batch_sender.send_douyin_batch_dm(manager, object(), "douyin", target_sec_uid=PEER,
                                  text="离线验证", batch_id=1, on_submit=submit)
    assert not ok and not submit.await_count
    assert await page.locator("[contenteditable]").inner_text() == "离线验证"
    assert boundary.call_count == (0 if switch_peer else 1), error
    assert ("会话变化" if switch_peer else "offline-stop") in error


@pytest.mark.asyncio
async def test_single_recipient_requires_local_evidence(offline_page):
    page = offline_page
    for header, expected in [
        (HEADER, "ready"),
        (HEADER.replace(PEER, "other"), "wrong_peer"),
        (f'<section role="dialog">{HEADER}</section>', "unknown_peer"),
        (f'<main>{HEADER}</main>', "unknown_peer"),
        (f'<header><section role="dialog">{HEADER}</section></header>', "unknown_peer"),
    ]:
        await page.set_content(STYLE + panel(header=header))
        editor = await page.locator(hub_actions._DOUYIN_DM_EDITOR).element_handle()
        assert await hub_actions.check_recipient(page, PEER, "", editor) == expected
        assert await editor.inner_text() == ""
    assert await hub_actions.profile_name(page) is None
    await page.set_content(STYLE + stack())
    editor = await page.locator(hub_actions._DOUYIN_DM_EDITOR).element_handle()
    assert await hub_actions.check_recipient(page, PEER, "", editor) == "unknown_peer"
    await page.locator(".StackLayoutpagespageRoot").evaluate(
        "(el, peer) => el.dataset.peerSecUid = peer", PEER)
    assert await hub_actions.check_recipient(page, PEER, "", editor) == "ready"
    assert await hub_actions.check_recipient(page, PEER, "其他账号", editor) == "wrong_peer"
