"""Read-only checks for a direct profile chat. No navigation or polling."""
from app.browser.dm_common import _profile_matches


async def profile_name(page):
    # An existing conversation cannot establish that the entry opened this chat.
    return await page.evaluate(r"""() => {
        if ([...document.querySelectorAll('.messageMsgInputinputRow, .StackLayoutStackChatHeaderinfoContainer')]
            .some(n => n.getClientRects().length && getComputedStyle(n).visibility === 'visible'))
            return null;
        const title = document.title.match(/^(.+?)的抖音(?:\s*[-_｜|].*)?$/);
        return (title?.[1] || '').trim().replace(/\s+/g, ' ');
    }""")


async def check_recipient(page, peer, name, editor, button=None):
    """Check only the selected editor's local recipient before fill and submit."""
    if not peer or not _profile_matches(page, peer):
        return "redirect"
    return await page.main_frame.evaluate(r"""({editor, button, peer, name}) => {
        const visible = n => n.isConnected && n.getClientRects().length &&
            getComputedStyle(n).visibility === 'visible' && !n.closest('[inert],[aria-hidden=true]');
        if (!visible(editor) || !editor.isContentEditable ||
            editor.closest('[aria-disabled=true],[aria-readonly=true],[role=search],[role=searchbox]'))
            return 'changed';
        const row = editor.closest('.messageMsgInputinputRow');
        if (!row || (button && (!visible(button) || !row.contains(button)))) return 'changed';
        const panels = ('.StackLayoutpagespageRoot,[role=dialog],[data-peer-sec-uid],' +
            '[data-e2e=chat-panel],[class*="chatPanel" i],[class*="chatWindow" i],[class*="messageChatBox" i]');
        const panel = editor.closest(panels);
        if (!panel || row.closest(panels) !== panel) return 'unknown_peer';
        const local = n => visible(n) && n.closest(panels) === panel;
        if (button && !local(button)) return 'changed';
        const all = css => [...panel.querySelectorAll(css)].filter(local);
        if (all('[contenteditable=true]').length !== 1) return 'ambiguous';
        const stack = panel.matches('.StackLayoutpagespageRoot');
        const heads = all(stack ? '.StackLayoutStackTitleBartitleBar .StackLayoutStackChatHeaderinfoContainer' :
            ':scope > header,:scope > [role=banner],:scope > [data-e2e=chat-header],' +
            ':scope > [class*="chatHeader" i],:scope > [class*="messageHeader" i]');
        const ids = [panel.dataset.peerSecUid];
        for (const head of heads) {
            ids.push(head.dataset.secUid);
            for (const link of [...head.querySelectorAll('a[href]')].filter(local)) {
                const match = link.pathname.match(/^\/user\/([^/]+)\/?$/);
                if (link.origin === location.origin && match) ids.push(match[1]);
            }
        }
        if (ids.some(id => id && id !== peer)) return 'wrong_peer';
        if (stack) {
            const titles = all('.StackLayoutStackChatHeadertitle');
            if (heads.length !== 1 || titles.length !== 1 || !heads[0].contains(titles[0]))
                return 'unknown_peer';
            if (name && titles[0].innerText.trim().replace(/\s+/g,' ') !== name) return 'wrong_peer';
            if (name) return 'ready';
        }
        return ids.includes(peer) ? 'ready' : 'unknown_peer';
    }""", dict(editor=editor, button=button, peer=peer, name=name))
