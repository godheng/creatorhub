"""Resolve the editor and its send button in one verified Douyin conversation."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlsplit

from patchright.async_api import ElementHandle, Error as BrowserError, Frame, JSHandle, Page

from app.browser.dm_common import _profile_matches


EDITOR_TIMEOUT_MS = 60_000
POLL_SECONDS = 2.0

# Never return text, HTML, class names, attribute values or URLs. The page
# supplies booleans and bounded counts only, including for unsupported layouts.
_PAGE_SHAPE = r"""(countsOnly) => {
    const shown = el => el.getClientRects().length > 0 &&
        getComputedStyle(el).visibility === 'visible' && !el.closest('[hidden],[inert],[aria-hidden=true]');
    const panels = '.StackLayoutpagespageRoot,[role=dialog],[data-peer-sec-uid],[data-e2e=chat-panel],[class*=chatPanel i],[class*=chatWindow i],[class*=messageChatBox i]';
    const nodes = [...document.querySelectorAll('[contenteditable],textarea,[role=textbox],input[type=text],input[type=search],.messageEditorinputArea')];
    const counts = {
        panel_count: [...document.querySelectorAll(panels)].filter(shown).length,
        visible_message_rows: nodes.filter(el => el.isContentEditable &&
            el.closest('.messageMsgInputinputRow') && shown(el)).length
    };
    if (countsOnly) return counts;
    const alerts = [...document.querySelectorAll('[role=alert],[role=status],[role=dialog] .messageMsgInputinputRow,[class*=toast i]')]
        .filter(el => shown(el) && !el.querySelector('[contenteditable=true],textarea'));
    const has = pattern => alerts.some(el => pattern.test(el.innerText || ''));
    return {
        ...counts,
        candidate_count: nodes.length,
        conversation_rows: [...document.querySelectorAll('[data-e2e="conversation-item"]')].filter(shown).length,
        visible_count: nodes.filter(shown).length,
        restricted: has(/无法发送消息|无法私信|不能发送私信|对方.*拒收|对方.*隐私|关注.*才能.*私信/),
        verification: has(/完成验证|安全验证|请先登录/),
        loading: !!document.querySelector('[aria-busy=true]'),
        candidates: nodes.sort((a,b) => Number(shown(b))-Number(shown(a))).slice(0,5).map(el => ({
            visible: shown(el), editable: el.isContentEditable,
            textarea: el.tagName === 'TEXTAREA', textbox: el.matches('[role=textbox]'),
            disabled: !!el.closest('[disabled],[readonly],[aria-disabled=true],[aria-readonly=true]'),
            search: !!el.closest('[role=search],[role=searchbox],input[type=search]'),
            panel: !!el.closest(panels), row: !!el.closest('.messageMsgInputinputRow'),
            slate: el.matches('[data-slate-editor=true]'), known_class: el.matches('.messageEditorinputArea'),
            known_placeholder: el.matches('[data-placeholder="发送消息"]')
        }))
    };
}"""


async def entry_snapshot(page):
    """Only capture structural counts on the main page before clicking."""
    try:
        shape = await asyncio.wait_for(page.evaluate(_PAGE_SHAPE, True), 0.4)
        return {"frame_count": len(page.frames), "panel_count": int(shape["panel_count"]),
                "visible_message_rows": int(shape["visible_message_rows"])}
    except (BrowserError, asyncio.TimeoutError, TypeError, KeyError, ValueError):
        return None


async def failure_shape(page, initial_pages):
    """Snapshot the original page only. Do not inspect or interact with other tabs."""
    frames = list(page.frames)
    trusted = [f for f in frames if f == page.main_frame or f.url.startswith(
        ("https://www.douyin.com/", "about:srcdoc", "about:blank"))]
    result = {"frame_count": len(frames), "skipped_frames": len(frames) - len(trusted),
              "new_tabs": sum(p not in initial_pages for p in page.context.pages),
              "frames": []}
    skipped = {"other_douyin": 0, "other_https": 0, "other_scheme": 0}
    for frame in frames:
        if frame in trusted:
            continue
        origin = urlsplit(frame.url)
        host = origin.hostname or ""
        if origin.scheme != "https":
            skipped["other_scheme"] += 1
        elif host == "douyin.com" or host.endswith(".douyin.com"):
            skipped["other_douyin"] += 1
        else:
            skipped["other_https"] += 1
    result["skipped_by_source"] = skipped
    for frame in trusted[:4]:
        item = {"main": frame == page.main_frame, "probe_ok": False}
        result["frames"].append(item)
        with suppress(BrowserError, asyncio.TimeoutError):
            shape = await asyncio.wait_for(frame.evaluate(_PAGE_SHAPE), 0.4)
            for key in ("panel_count", "candidate_count", "visible_count", "visible_message_rows", "conversation_rows"):
                item[key] = min(10000, max(0, int(shape[key])))
            for key in ("restricted", "verification", "loading"):
                item[key] = shape[key] is True
            fields = ("visible", "editable", "textarea", "textbox", "disabled", "search",
                      "panel", "row", "slate", "known_class", "known_placeholder")
            item["candidates"] = [{key: row.get(key) is True for key in fields}
                                  for row in shape["candidates"][:5]]
            item["probe_ok"] = True
    return result


EXACT_EDITOR = (
    '.messageEditorinputArea[data-slate-editor="true"]'
    '[contenteditable="true"]'
)
SEND_BUTTON = (
    ".messageMsgInputinputRow .messageMsgInputpopupInputAction "
    "svg.e2e-send-msg-btn.messageMsgInputpublishRedBtn"
)


async def capture_entry(entry, nickname: str) -> JSHandle:
    """Keep profile evidence in this document only, never in exported snapshots."""
    # A locator handle can live in a different execution context in Patchright.
    # Create and consume the evidence in the same frame.
    script = r"""({el, nickname}) => {
        const clean = s => s.trim().replace(/\s+/g, ' ');
        const title = document.title.match(/^(.+?)的抖音(?:\s*[-_｜|].*)?$/);
        const profile = clean(title?.[1] || '');
        const expected = clean(nickname || '');
        const roots = [...document.querySelectorAll('.StackLayoutpagespageRoot')];
        return {doc:document, roots, name:profile || expected,
            conflict:!!(profile && expected && profile !== expected),
            stale:!!el.closest('.StackLayoutpagespageRoot,[role=dialog]') ||
                [...document.querySelectorAll('.messageMsgInputinputRow, .StackLayoutStackChatHeaderinfoContainer')]
                    .some(n => n.getClientRects().length && getComputedStyle(n).visibility === 'visible')};
    }"""
    el = await entry.element_handle(timeout=5000)
    try:
        return await entry.page.main_frame.evaluate_handle(script, {"el": el, "nickname": nickname})
    finally:
        await el.dispose()


# Only return counts and fixed status codes to Python. Never use a profile link
# in the page body, message history, or contact list as evidence of the peer.
_PROBE = r"""({peer, exact, send, previous, button, entry}) => {
    const visible = el => el.isConnected && el.getClientRects().length > 0 &&
        el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0 &&
        getComputedStyle(el).visibility === 'visible' && !el.closest('[inert],[aria-hidden="true"]');
    const all = (root, css) => Array.from(root.querySelectorAll(css)).filter(visible);
    const info = {state:'no_panel', panels:0, editors:0, exact:0, visible:0};
    if (entry) {
        info.name_available = !!entry.name;
        info.name_conflict = !!entry.conflict;
    }
    const stop = state => ({info:{...info, state}});
    if (window.origin !== 'https://www.douyin.com') return stop('untrusted_frame');
    for (let win = window; win !== win.top; win = win.parent) {
        if (!win.frameElement || !visible(win.frameElement)) return stop('hidden_frame');
    }
    const panels = '[role="dialog"],[data-peer-sec-uid],[data-e2e="chat-panel"],' +
        '[class*="chatPanel" i],[class*="chatWindow" i],[class*="messageChatBox" i]';
    const headers = 'header,[role="banner"],[data-e2e="chat-header"],' +
        '[class*="chatHeader" i],[class*="messageHeader" i]';
    const rows = '.messageMsgInputinputRow';
    // StackLayout keeps the title and input in separate branches. The empty
    // placeholder and emoji suggestions change while typing.
    const rootSelector = '.StackLayoutpagespageRoot';
    const stacks = all(document, rootSelector);
    // Virtualized lists can retain offscreen nodes or reuse DOM order.
    const items = all(document, '[data-e2e="conversation-item"]').filter(item => {
        const r = item.getBoundingClientRect();
        const x = r.left + r.width / 2, y = r.top + r.height / 2;
        return item.contains(document.elementFromPoint(x, y));
    }).sort((a,b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
    info.list_rows = items.length;
    const inspectList = () => {
        if (!entry || entry.doc !== document || entry.stale || previous || entry.stack ||
            !entry.name || entry.conflict) return stop('list_unverified');
        entry.sawList = true;
        if (entry.openedRow) return stop('list_opening');
        const item = items[0];
        const titles = all(item, '.conversationConversationItemtitle');
        const name = titles.length === 1 ? titles[0].innerText.trim().replace(/\s+/g, ' ') : '';
        info.first_name_match = !!name && name === entry.name;
        if (!info.first_name_match) return stop('list_waiting');
        return {info:{...info,state:'list_opening'}, item};
    };
    // Reclassify every sample. A list can stay mounted behind an active chat.
    const chatHeadSelector = '.StackLayoutStackTitleBartitleBar .StackLayoutStackChatHeaderinfoContainer';
    const chatNodes = all(document, rows + ',' + chatHeadSelector + ',' + exact)
        .filter(el => !el.closest('[data-e2e="conversation-item"]'));
    const hasChat = chatNodes.length > 0;
    info.view = hasChat ? 'chat' : items.length ? 'list' : 'loading';
    if (!stacks.length && !hasChat && items.length) return inspectList();
    if (stacks.length && (!hasChat || chatNodes.some(el => stacks.includes(el.closest(rootSelector))))) {
        info.panels = stacks.length;
        // StackLayout also hosts non-chat pages. Count each editor once and
        // bind it to its nearest root, never to the first panel in DOM order.
        const owner = el => el.closest(rootSelector);
        const inside = (scope, css) => all(scope, css).filter(el => owner(el) === owner(scope));
        const chatHead = chatHeadSelector;
        const exactNodes = all(document, exact).filter(el => stacks.includes(owner(el)));
        const editors = exactNodes.filter(el => {
            const row = el.closest(rows);
            return row && owner(row) === owner(el) && visible(row) && el.isContentEditable &&
                !el.closest('[aria-disabled=true],[aria-readonly=true],[role=search],[role=searchbox]');
        });
        info.visible = all(document, '[contenteditable=true]').length;
        info.exact = exactNodes.length;
        info.editors = editors.length;
        const restricted = root => inside(root, '[role=alert],[role=status],.SystemNormalSystemtext')
            .some(el => /无法发送消息|无法私信|不能发送私信|对方.*拒收/.test(el.innerText));
        if (!editors.length) {
            if (stacks.some(restricted)) return stop('restricted');
            if (items.length && !hasChat) return inspectList();
            return stop(stacks.some(s => inside(s, chatHead + ',' + rows).length)
                ? 'no_editor' : 'shell_only');
        }
        if (editors.length > 1 || all(document, rows + ' [contenteditable=true]').length > 1)
            return stop('ambiguous');
        const editor = editors[0];
        const stack = owner(editor);
        if (restricted(stack)) return stop('restricted');
        if (!entry || entry.doc !== document) return stop('unknown_peer');
        if (entry.stale || entry.roots.includes(stack)) return stop('stale_panel');
        const heads = inside(stack, chatHead);
        if (heads.length !== 1) return stop('unknown_peer');
        const titles = inside(heads[0], '.StackLayoutStackChatHeadertitle');
        if (titles.length !== 1 || !entry.name) return stop('unknown_peer');
        const name = titles[0].innerText.trim().replace(/\s+/g, ' ');
        if (!name) return stop('unknown_peer');
        info.header_name_match = name === entry.name;
        const ids = [stack.dataset.peerSecUid, heads[0].dataset.secUid];
        for (const link of inside(heads[0], 'a[href]')) {
            const match = link.pathname.match(/^\/user\/([^/]+)\/?$/);
            if (link.origin === window.origin && match) ids.push(match[1]);
        }
        const conflict = ids.some(id => id && id !== peer);
        if (conflict) entry.requirePeerId = true;
        info.header_id_conflict = conflict || (!!entry.requirePeerId && !ids.includes(peer));
        if (entry.conflict || name !== entry.name || info.header_id_conflict) {
            if (!previous && !entry.stack) {
                entry.switching = true;
                entry.candidate = null;
            }
            return stop('wrong_peer');
        }
        if (entry.stack && (entry.stack !== stack || entry.head !== heads[0])) return stop('changed');
        if (previous && previous !== editor) return stop('changed');
        if (!previous && editor.innerText.replace(/[\u200b\ufeff]/g, '').trim())
            return stop('draft');
        // List history only labels the route. Validate the visible chat using
        // its bound profile, title and any explicit identifiers above.
        // A title may change before the editor is replaced. Only bind after
        // the same matching conversation survives a second poll.
        if (!previous && entry.switching && !entry.stack) {
            const prior = entry.candidate;
            if (!prior || prior.editor !== editor || prior.head !== heads[0] || prior.stack !== stack) {
                entry.candidate = {stack, head:heads[0], editor};
                return stop('switching_peer');
            }
        }
        entry.stack = stack;
        entry.head = heads[0];
        const buttons = inside(editor.closest(rows), send);
        if (button && (buttons.length !== 1 || buttons[0] !== button)) return stop('changed');
        info.state = 'ready';
        info.route = entry.openedRow ? 'list_first_name'
            : ids.includes(peer) ? 'header_id' : entry.sawList ? 'list_to_chat' : 'direct_title';
        return {info, editor, button:buttons.length === 1 ? buttons[0] : null};
    }
    if (entry?.stack) return stop('changed');
    // Count unsupported layouts too, but never select a page-wide editable.
    info.visible = all(document, '[contenteditable="true"]').length;
    info.exact = all(document, exact).length;
    const candidates = [];
    // A floating composer may have no recognised dialog. Only infer a local
    // boundary from a dedicated chat header and a single message input row.
    // Never borrow the profile header or a link from conversation history.
    const roots = new Set(all(document, panels));
    const chatHead = '[data-e2e="chat-header"],[class*="chatHeader" i],[class*="messageHeader" i]';
    for (const editor of all(document, exact)) {
        if (editor.closest(panels)) continue;
        const row = editor.closest(rows);
        if (!row || !visible(row)) continue;
        info.state = 'unbound_editor';
        let node = row.parentElement;
        for (; node; node = node.parentElement) {
            if (node.matches('main,body,html,[role=main],#root,#app') ||
                node.querySelector(panels) || all(node, rows).length !== 1) break;
            const heads = all(node, headers);
            if (!heads.length) continue;
            if (heads.length === 1 && heads[0].parentElement === node &&
                heads[0].matches(chatHead) && !heads[0].contains(row) &&
                all(node, '[contenteditable=true]').length === 1 && visible(node))
                roots.add(node);
            break;
        }
    }
    const owner = el => {
        for (let p = el; p; p = p.parentElement) if (roots.has(p) || p.matches(panels)) return p;
        return null;
    };
    for (const panel of roots) {
        const inside = css => all(panel, css).filter(el => owner(el) === panel);
        const editable = el => el.isContentEditable && !el.closest(
            '[aria-disabled="true"],[aria-readonly="true"],[role="search"],[role="searchbox"]');
        const preferred = inside(exact).filter(editable);
        const alternatives = inside('[contenteditable="true"]').filter(el =>
            editable(el) && !el.matches(exact) &&
            (el.matches('.messageEditorinputArea') || el.closest(rows)));
        const count = preferred.length + alternatives.length;
        const notices = inside('[role="alert"],[role="status"],.messageMsgInputinputRow');
        if (!count && !notices.length && !panel.matches('[data-peer-sec-uid]') &&
            !inside(headers).length) continue;
        info.panels++;
        info.editors += count;
        const ids = new Set();
        if (panel.dataset.peerSecUid) ids.add(panel.dataset.peerSecUid);
        for (const head of inside(headers)) {
            if (head.dataset.secUid) ids.add(head.dataset.secUid);
            for (const link of all(head, 'a[href]')) {
                if (link.origin !== window.origin) continue;
                const match = link.pathname.match(/^\/user\/([^/]+)\/?$/);
                if (match) ids.add(match[1]);
            }
        }
        if (!ids.size) { info.state = 'unknown_peer'; continue; }
        if (ids.size !== 1 || !ids.has(peer)) { info.state = 'wrong_peer'; continue; }
        if (notices.some(
            el => /无法发送消息|无法私信|不能发送私信|对方.*拒收/.test(el.innerText) &&
                  !el.querySelector('[contenteditable="true"]'))) return stop('restricted');
        if (!count) { info.state = 'no_editor'; continue; }
        if (count > 1) return stop('ambiguous');
        candidates.push({panel, editor:preferred[0] || alternatives[0]});
    }
    if (!candidates.length) return {info};
    if (candidates.length !== 1) return stop('ambiguous');
    const {panel, editor} = candidates[0];
    if (previous && previous !== editor) return stop('changed');
    const buttons = all(panel, send).filter(el => owner(el) === panel &&
        (!editor.closest(rows) || el.closest(rows) === editor.closest(rows)));
    if (button && (buttons.length !== 1 || buttons[0] !== button)) return stop('changed');
    info.state = 'ready';
    info.route = 'panel_id';
    return {info, editor, button:buttons.length === 1 ? buttons[0] : null};
}"""


_REASONS = {
    "no_panel": "未识别到私信窗口",
    "shell_only": "可能只打开了消息列表，未检测到目标会话标题或输入行",
    "list_waiting": "列表首位联系人昵称未匹配目标昵称",
    "list_unverified": "目标昵称或会话上下文无法确认",
    "list_opening": "已定位列表项，未检测到目标聊天窗口",
    "unbound_editor": "找到私信输入框，但无法确认所属会话",
    "stale_panel": "点击前已有会话或复用了旧窗口",
    "draft": "会话已有未发送的草稿，已保留",
    "unknown_peer": "无法确认私信窗口收件人",
    "wrong_peer": "私信窗口收件人与目标不一致",
    "switching_peer": "目标会话仍在切换，未能稳定确认收件人",
    "restricted": "页面提示无法发送私信",
    "ambiguous": "无法确认唯一私信输入框",
    "no_editor": "私信窗口内没有可用输入框",
    "changed": "私信会话或输入框已变化",
    "redirect": "已离开目标收件人主页",
    "frame_error": "私信页面加载或检查异常",
    "untrusted_frame": "无法核实聊天页面来源",
    "hidden_frame": "聊天页面不可见",
    "ready": "未完成会话唯一性检查",
}


async def _probe(frame, peer, previous=None, button=None, entry=None):
    return await frame.evaluate_handle(_PROBE, {
        "peer": peer, "exact": EXACT_EDITOR, "send": SEND_BUTTON,
        "previous": previous, "button": button, "entry": entry,
    })


@dataclass
class Composer:
    frame: Frame
    peer: str
    editor: ElementHandle
    entry: JSHandle | None = None

    async def check(self, button=None) -> str:
        if not _profile_matches(self.frame.page, self.peer):
            return "redirect"
        probe = await _probe(self.frame, self.peer, self.editor, button, self.entry)
        try:
            return await probe.evaluate("p => p.info.state")
        finally:
            await probe.dispose()

    async def send_button(self) -> tuple[ElementHandle | None, str]:
        # Only wait in the bound row. Recheck the conversation before returning
        # the button, and again after the trial click in the caller.
        deadline = monotonic() + 10
        while monotonic() < deadline:
            if not _profile_matches(self.frame.page, self.peer):
                return None, "redirect"
            probe = await _probe(self.frame, self.peer, self.editor, entry=self.entry)
            try:
                state = await probe.evaluate("p => p.info.state")
                if state != "ready":
                    return None, state
                if await probe.evaluate("p => !!p.button"):
                    return (await probe.get_property("button")).as_element(), "ready"
            finally:
                await probe.dispose()
            await asyncio.sleep(0.15)
        state = await self.check()
        return None, "no_unique_button" if state == "ready" else state


async def wait_for_composer(
    page: Page, peer: str, *, timeout_ms: int = EDITOR_TIMEOUT_MS, entry=None, on_progress=None,
) -> tuple[Composer | None, str]:
    start = monotonic()
    empty = {"state": "no_panel", "editors": 0, "panels": 0, "exact": 0, "visible": 0, "list_rows": 0}
    info = empty.copy()
    list_state = None
    peak_rows = 0
    first_list_ms = -1
    mismatch_checks = 0
    list_checks = 0

    def failure(reason, timed_out=False):
        prefix = "等待抖音私信会话就绪超时，" if timed_out else ""
        return None, (
            f"{prefix}{_REASONS[reason]}，未发送。opened_entry=True "
            f"list_rows={info['list_rows']} "
            f"peak_rows={peak_rows} first_list_ms={first_list_ms} last_list={list_state or 'none'} "
            f"mismatch_checks={mismatch_checks} list_checks={list_checks} state={reason} panels={info['panels']} editors={info['editors']} "
            f"visible={info['visible']} exact={info['exact']} frames={len(page.frames)} "
            f"elapsed_ms={int((monotonic() - start) * 1000)}"
        )

    async def poll():
        nonlocal info, list_state, peak_rows, first_list_ms, mismatch_checks
        nonlocal list_checks
        while True:
            if not _profile_matches(page, peer):
                return failure("redirect")
            matches = []
            current = empty.copy()
            # Inspect trusted child frames before the main frame can act on a list.
            for frame in sorted(page.frames, key=lambda f: f == page.main_frame):
                if frame != page.main_frame and not frame.url.startswith(
                        ("https://www.douyin.com/", "about:srcdoc", "about:blank")):
                    continue
                try:
                    context = entry if frame == page.main_frame else None
                    probe = await _probe(frame, peer, entry=context)
                    try:
                        snapshot = await probe.evaluate("p => p.info")
                        if snapshot["state"].startswith("list_") and (context is None or matches):
                            continue
                        current["list_rows"] += snapshot.get("list_rows", 0)
                        if current["list_rows"]:
                            peak_rows = max(peak_rows, current["list_rows"])
                            if first_list_ms < 0:
                                first_list_ms = int((monotonic() - start) * 1000)
                        for key in ("panels", "editors", "visible", "exact"):
                            current[key] += snapshot[key]
                        if snapshot["panels"] or frame == page.main_frame:
                            current["state"] = snapshot["state"]
                        info = current.copy()
                        if snapshot["state"].startswith("list_"):
                            list_checks += 1
                        # Retry only during initial discovery. A conflict in the
                        # captured profile itself cannot resolve by waiting.
                        switching = snapshot["state"] == "wrong_peer" and not snapshot.get("name_conflict")
                        if switching:
                            mismatch_checks += 1
                            info["state"] = "wrong_peer"
                        if on_progress and (frame == page.main_frame or snapshot["state"] == "ready"):
                            on_progress("switching_peer" if switching else snapshot["state"],
                                        {**snapshot, "peak_rows": peak_rows, "mismatch_checks": mismatch_checks,
                                         "first_list_ms": first_list_ms, "list_checks": list_checks})
                        if switching or snapshot["state"] == "switching_peer":
                            break
                        if snapshot["state"].startswith("list_"):
                            list_state = snapshot["state"]
                            if context is not None and not matches and await probe.evaluate("p => !!p.item"):
                                item = (await probe.get_property("item")).as_element()
                                try:
                                    if not _profile_matches(page, peer):
                                        return failure("redirect")
                                    await context.evaluate("e => {e.openedRow = true}")
                                    await item.click(timeout=3000)
                                except BrowserError:
                                    return failure("list_opening")
                                finally:
                                    await item.dispose()
                            break
                        if snapshot["state"] in ("restricted", "stale_panel", "draft", "wrong_peer", "changed"):
                            return failure(snapshot["state"])
                        if snapshot["state"] == "ambiguous":
                            # During a transition both views can briefly be visible.
                            # Never accept another frame while this one is unresolved.
                            info["state"] = "ambiguous"
                            break
                        if snapshot["state"] == "ready":
                            editor = (await probe.get_property("editor")).as_element()
                            matches.append(Composer(frame, peer, editor, context))
                    finally:
                        await probe.dispose()
                except BrowserError:
                    if page.is_closed():
                        return failure("frame_error")
                    info["state"] = "frame_error"
                    break
            else:
                if len(matches) > 1:
                    info["state"] = "ambiguous"
                elif matches:
                    return matches[0], ""
            for match in matches:
                with suppress(BrowserError):
                    await match.editor.dispose()
            await asyncio.sleep(POLL_SECONDS)

    try:
        return await asyncio.wait_for(poll(), timeout_ms / 1000)
    except asyncio.TimeoutError:
        return failure(info["state"], timed_out=True)
