from unittest.mock import AsyncMock, Mock, call

import pytest
from patchright.async_api import TimeoutError as BrowserTimeoutError

from app.browser import douyin_dm_batch_sender as batch_sender, hub_actions


@pytest.mark.asyncio
@pytest.mark.parametrize("editor_appears", [True, False], ids=["delayed-editor", "search-only"])
async def test_douyin_browser_dm_waits_for_the_message_editor(monkeypatch, editor_appears):
    monkeypatch.setattr(hub_actions, "profile_name", AsyncMock(return_value="fixture"))
    monkeypatch.setattr(hub_actions, "check_recipient", AsyncMock(return_value="ready"))
    entry = Mock(wait_for=AsyncMock())
    editor = Mock()
    send_button = Mock(click=AsyncMock())
    message = "私信测试文案"
    click = AsyncMock()

    async def wait_for_editor(*, timeout):
        click.assert_awaited_once_with(entry, page=page, timeout=20000)
        assert timeout == 15000
        editor.fill.assert_not_called()
        if not editor_appears:
            raise BrowserTimeoutError("editor missing")
        return editor

    resolve = AsyncMock(side_effect=wait_for_editor)
    editor.inner_text = AsyncMock(return_value="")
    editor.fill = AsyncMock()
    submit = AsyncMock()
    page = Mock(
        url="https://www.douyin.com/user/fixture",
        goto=AsyncMock(),
        close=AsyncMock(),
        is_closed=Mock(return_value=False),
    )
    page.locator.side_effect = lambda selector: {
        hub_actions._DOUYIN_DM_EDITOR: Mock(element_handle=resolve),
        hub_actions._DOUYIN_DM_SEND: Mock(element_handle=AsyncMock(return_value=send_button)),
    }.get(selector, Mock(filter=Mock(return_value=entry)))
    response = Mock(status=200, body=AsyncMock(return_value=b'{"cmd":100,"status_code":0}'))
    request = Mock(response=AsyncMock(return_value=response))

    async def captured_request():
        page.close.assert_not_called()
        submit.assert_awaited_once()
        return request

    async def enter_request_wait():
        submit.assert_not_called()
        return Mock(value=captured_request())

    request_wait = Mock(__aenter__=AsyncMock(side_effect=enter_request_wait),
                        __aexit__=AsyncMock(return_value=False))
    page.expect_request.return_value = request_wait

    manager = Mock(open_headed=AsyncMock(return_value=Mock(new_page=AsyncMock(return_value=page))))
    human = Mock(click_locator=click, type_text=AsyncMock())
    monkeypatch.setattr(hub_actions, "DEFAULT_HUMAN_ENGINE", human)
    monkeypatch.setattr(hub_actions, "human_wait", AsyncMock())
    monkeypatch.setattr(hub_actions, "_notify_submit_hook", submit)

    ok, error = await hub_actions.send_dm(manager, object(), "douyin", target_sec_uid="fixture", text=message)

    manager.open_headed.assert_awaited_once()
    manager.douyin_dm_batch_page.assert_not_called()
    resolve.assert_awaited_once_with(timeout=15000)
    human.type_text.assert_not_called()
    page.get_by_text.assert_not_called()
    if editor_appears:
        assert ok and not error
        editor.fill.assert_awaited_once_with(message, timeout=8000)
        click.assert_awaited_once_with(entry, page=page, timeout=20000)
        assert send_button.click.await_args_list == [call(trial=True, timeout=10000), call(timeout=3000)]
        submit.assert_awaited_once()
        page.close.assert_awaited_once()
    else:
        assert not ok and "输入框超时" in error
        editor.fill.assert_not_called()
        click.assert_awaited_once()
        submit.assert_not_called()
        page.expect_request.assert_not_called()
        send_button.click.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["no-button", "no-request", "business-rejected", "no-response"])
async def test_douyin_browser_dm_keeps_page_open_without_send_receipt(monkeypatch, result):
    editor = Mock(wait_for=AsyncMock(), fill=AsyncMock(), press=AsyncMock())
    button = Mock(click=AsyncMock(
        side_effect=BrowserTimeoutError("button missing") if result == "no-button" else None,
    ))
    page = Mock(url="https://www.douyin.com/user/fixture", goto=AsyncMock(),
                close=AsyncMock(), is_closed=Mock(return_value=False))
    monkeypatch.setattr(hub_actions, "profile_name", AsyncMock(return_value="fixture"))
    monkeypatch.setattr(hub_actions, "check_recipient", AsyncMock(return_value="ready"))
    editor.inner_text = AsyncMock(return_value="")
    page.locator.side_effect = lambda selector: {
        hub_actions._DOUYIN_DM_EDITOR: Mock(element_handle=AsyncMock(return_value=editor)),
        hub_actions._DOUYIN_DM_SEND: Mock(element_handle=AsyncMock(return_value=button)),
    }.get(selector, Mock())
    monkeypatch.setattr(hub_actions.DEFAULT_HUMAN_ENGINE, "click_locator", AsyncMock())
    submit = AsyncMock()
    response = Mock(status=200, body=AsyncMock(return_value=b'{"cmd":100,"status_code":1}'))
    request = Mock(response=AsyncMock(return_value=None if result == "no-response" else response))

    async def captured_request():
        page.close.assert_not_called()
        assert button.click.await_args_list == [call(trial=True, timeout=10000), call(timeout=3000)]
        if result == "no-request":
            raise BrowserTimeoutError("no request")
        return request

    async def enter_request_wait():
        return Mock(value=captured_request())

    page.expect_request.return_value = Mock(
        __aenter__=AsyncMock(side_effect=enter_request_wait), __aexit__=AsyncMock(return_value=False),
    )
    manager = Mock(open_headed=AsyncMock(return_value=Mock(new_page=AsyncMock(return_value=page))))
    monkeypatch.setattr(hub_actions, "human_wait", AsyncMock())
    monkeypatch.setattr(hub_actions, "_notify_submit_hook", submit)

    ok, error = await hub_actions.send_dm(manager, object(), "douyin", target_sec_uid="fixture", text="测试")

    assert not ok
    if result == "no-button":
        assert "未点击发送" in error
        button.click.assert_awaited_once_with(trial=True, timeout=10000)
        page.expect_request.assert_not_called()
        submit.assert_not_called()
    else:
        assert error.startswith("write_uncertain:")
        submit.assert_awaited_once()
    editor.press.assert_not_called()
    page.close.assert_not_called()


def test_douyin_dm_request_matches_only_send_post():
    url = "https://imapi.douyin.com/v1/message/send"
    assert hub_actions._is_douyin_dm_send_request(Mock(method="POST", url=url + "?test=1"))
    assert not hub_actions._is_douyin_dm_send_request(Mock(method="GET", url=url))
    assert not hub_actions._is_douyin_dm_send_request(Mock(method="POST", url=url + "_other"))


@pytest.mark.asyncio
@pytest.mark.parametrize("editor_appears", [True, False], ids=["delayed-editor", "search-only"])
async def test_douyin_batch_dm_waits_for_the_message_editor(monkeypatch, editor_appears):
    monkeypatch.setattr(batch_sender, "capture_entry", AsyncMock())
    entry = Mock(wait_for=AsyncMock())
    editor = Mock()
    send_button = Mock(click=AsyncMock())
    message = "私信测试文案"
    click = AsyncMock()
    entry.click = click

    async def wait_for_editor(current_page, peer, *, entry):
        click.assert_awaited_once_with(timeout=20000)
        assert current_page == page and peer == "fixture"
        editor.fill.assert_not_called()
        if not editor_appears:
            return None, "等待抖音私信输入框超时，未发送"
        return Mock(editor=editor, check=AsyncMock(return_value="ready"),
                    send_button=AsyncMock(return_value=(send_button, "ready"))), ""

    resolve = AsyncMock(side_effect=wait_for_editor)
    monkeypatch.setattr(batch_sender, "wait_for_composer", resolve)
    editor.fill = AsyncMock()
    submit = AsyncMock()
    page = Mock(
        url="https://www.douyin.com/user/fixture",
        goto=AsyncMock(),
        close=AsyncMock(),
        is_closed=Mock(return_value=False),
    )
    page.locator.return_value.filter.return_value = entry
    response = Mock(status=200, body=AsyncMock(return_value=b'{"cmd":100,"status_code":0}'))
    request = Mock(response=AsyncMock(return_value=response))

    async def captured_request():
        page.close.assert_not_called()
        submit.assert_awaited_once()
        return request

    async def enter_request_wait():
        submit.assert_not_called()
        return Mock(value=captured_request())

    request_wait = Mock(__aenter__=AsyncMock(side_effect=enter_request_wait),
                        __aexit__=AsyncMock(return_value=False))
    page.expect_request.return_value = request_wait

    manager = Mock(douyin_dm_batch_page=AsyncMock(return_value=page))
    human = Mock(click_locator=click, type_text=AsyncMock())
    monkeypatch.setattr(hub_actions, "DEFAULT_HUMAN_ENGINE", human)
    monkeypatch.setattr(batch_sender, "human_wait", AsyncMock())
    monkeypatch.setattr(batch_sender, "_notify_submit_hook", submit)

    ok, error = await batch_sender.send_douyin_batch_dm(manager, object(), "douyin", batch_id=1, target_sec_uid="fixture", text=message)

    resolve.assert_awaited_once()
    human.type_text.assert_not_called()
    page.get_by_text.assert_not_called()
    if editor_appears:
        assert ok and not error
        editor.fill.assert_awaited_once_with(message, timeout=8000)
        click.assert_awaited_once_with(timeout=20000)
        assert send_button.click.await_args_list == [call(trial=True, timeout=10000), call(timeout=3000)]
        submit.assert_awaited_once()
        page.close.assert_not_called()
    else:
        assert not ok and "输入框超时" in error
        editor.fill.assert_not_called()
        click.assert_awaited_once()
        submit.assert_not_called()
        page.expect_request.assert_not_called()
        send_button.click.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["no-button", "no-request", "business-rejected", "no-response"])
async def test_douyin_batch_dm_keeps_page_open_without_send_receipt(monkeypatch, result):
    editor = Mock(wait_for=AsyncMock(), fill=AsyncMock(), press=AsyncMock())
    button = Mock(click=AsyncMock(
        side_effect=BrowserTimeoutError("button missing") if result == "no-button" else None,
    ))
    page = Mock(url="https://www.douyin.com/user/fixture", goto=AsyncMock(),
                close=AsyncMock(), is_closed=Mock(return_value=False))
    monkeypatch.setattr(batch_sender, "capture_entry", AsyncMock())
    page.locator.return_value.filter.return_value = Mock(wait_for=AsyncMock(), click=AsyncMock())
    composer = Mock(editor=editor, check=AsyncMock(return_value="ready"),
                    send_button=AsyncMock(return_value=(button, "ready")))
    monkeypatch.setattr(batch_sender, "wait_for_composer", AsyncMock(return_value=(composer, "")))
    monkeypatch.setattr(hub_actions.DEFAULT_HUMAN_ENGINE, "click_locator", AsyncMock())
    submit = AsyncMock()
    response = Mock(status=200, body=AsyncMock(return_value=b'{"cmd":100,"status_code":1}'))
    request = Mock(response=AsyncMock(return_value=None if result == "no-response" else response))

    async def captured_request():
        page.close.assert_not_called()
        assert button.click.await_args_list == [call(trial=True, timeout=10000), call(timeout=3000)]
        if result == "no-request":
            raise BrowserTimeoutError("no request")
        return request

    async def enter_request_wait():
        return Mock(value=captured_request())

    page.expect_request.return_value = Mock(
        __aenter__=AsyncMock(side_effect=enter_request_wait), __aexit__=AsyncMock(return_value=False),
    )
    manager = Mock(douyin_dm_batch_page=AsyncMock(return_value=page))
    monkeypatch.setattr(batch_sender, "human_wait", AsyncMock())
    monkeypatch.setattr(batch_sender, "_notify_submit_hook", submit)

    ok, error = await batch_sender.send_douyin_batch_dm(manager, object(), "douyin", batch_id=1, target_sec_uid="fixture", text="测试")

    assert not ok
    if result == "no-button":
        assert "未点击发送" in error
        button.click.assert_awaited_once_with(trial=True, timeout=10000)
        page.expect_request.assert_not_called()
        submit.assert_not_called()
    else:
        assert error.startswith("write_uncertain:")
        submit.assert_awaited_once()
    editor.press.assert_not_called()
    page.close.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["single-draft", "single-expired", "batch-expired"])
async def test_stop_before_real_click(monkeypatch, case):
    from app import licensing

    batch = case == "batch-expired"
    module = batch_sender if batch else hub_actions
    editor = Mock(inner_text=AsyncMock(return_value="draft" if case == "single-draft" else ""),
                  fill=AsyncMock())
    button = Mock(click=AsyncMock())
    entry = Mock(wait_for=AsyncMock(), click=AsyncMock())
    composer = Mock(editor=editor, check=AsyncMock(return_value="ready"),
                    send_button=AsyncMock(return_value=(button, "ready")))
    page = Mock(url="https://www.douyin.com/user/fixture", goto=AsyncMock(),
                is_closed=Mock(return_value=False), close=AsyncMock())
    page.locator.side_effect = lambda selector: {
        hub_actions._DOUYIN_DM_EDITOR: Mock(element_handle=AsyncMock(return_value=editor)),
        hub_actions._DOUYIN_DM_SEND: Mock(element_handle=AsyncMock(return_value=button)),
    }.get(selector, Mock(filter=Mock(return_value=entry)))
    page.expect_request.return_value = Mock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False))
    manager = Mock(open_headed=AsyncMock(return_value=Mock(new_page=AsyncMock(return_value=page))),
                   douyin_dm_batch_page=AsyncMock(return_value=page))
    monkeypatch.setattr(batch_sender, "capture_entry", AsyncMock())
    monkeypatch.setattr(module, "human_wait", AsyncMock())
    monkeypatch.setattr(hub_actions.DEFAULT_HUMAN_ENGINE, "click_locator", AsyncMock())
    monkeypatch.setattr(hub_actions, "profile_name", AsyncMock(return_value="fixture"))
    monkeypatch.setattr(hub_actions, "check_recipient", composer.check)
    monkeypatch.setattr(batch_sender, "wait_for_composer", AsyncMock(return_value=(composer, "")))
    expired = Mock(side_effect=licensing.LicenseRequired("expired"))
    monkeypatch.setattr(licensing, "require_active", expired)
    submit = Mock()
    sender = batch_sender.send_douyin_batch_dm if batch else hub_actions.send_dm
    ok, error = await sender(manager, object(), "douyin", target_sec_uid="fixture",
                             text="fixture", on_submit=submit, **({"batch_id": 1} if batch else {}))
    assert not ok
    submit.assert_not_called()
    if case == "single-draft":
        assert "state=draft" in error
        editor.fill.assert_not_called()
        button.click.assert_not_called()
        expired.assert_not_called()
    else:
        assert "expired" in error
        expired.assert_called_once()
        button.click.assert_awaited_once_with(trial=True, timeout=10000)
