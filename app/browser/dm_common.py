"""Shared submission gate, Douyin profile entry and receipt checks."""
from __future__ import annotations

import inspect
import re
from typing import Any
from urllib.parse import urlsplit

from patchright.async_api import Page

from app.browser.douyin_im_pb import parse_send_response


DOUYIN_PROFILE_URL = "https://www.douyin.com/user/{sec}"
_FOLLOW_BTN_ANCHOR = '[data-e2e="user-info-follow-btn"]'
_DOUYIN_DM_ENTRY_TEXT = re.compile(r"^\s*(私信|发消息|发私信)\s*$")


def _douyin_profile_dm_entry(page):
    # The global inbox has the same label. Only use the profile action group,
    # including when the follow button already reads 已关注 or 互相关注.
    return page.locator(
        f'button{_FOLLOW_BTN_ANCHOR}:visible ~ button:not(nav *, [role=navigation] *)'
    ).filter(has_text=_DOUYIN_DM_ENTRY_TEXT, visible=True)


def _profile_matches(page: Page, peer: str) -> bool:
    url = urlsplit(page.url)
    return (url.scheme == "https" and url.netloc == "www.douyin.com"
            and url.path.rstrip("/") == f"/user/{peer}")


async def _notify_submit_hook(on_submit: Any) -> None:
    from app.licensing import require_active
    require_active()
    if on_submit is None:
        return
    res = on_submit()
    if inspect.isawaitable(res):
        await res


_SEND_URL = "https://imapi.douyin.com/v1/message/send"


def _is_douyin_dm_send_request(request: Any) -> bool:
    return request.method == "POST" and request.url.partition("?")[0] == _SEND_URL


async def _douyin_dm_accepted(request: Any) -> bool:
    response = await request.response()
    if response is None or response.status != 200:
        return False
    result = parse_send_response(await response.body())
    return result["ok"] and result["cmd"] == 100
