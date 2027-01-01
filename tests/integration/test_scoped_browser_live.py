"""Real Chrome acceptance for scoped browser SDK operations."""

import asyncio

import pytest
from aiohttp import web

from ai_dev_browser import cdp
from ai_dev_browser.core._tab import _resume_command
from ai_dev_browser.core._transport import CDPConnection
from ai_dev_browser.core.browser import browser_start, browser_stop
from ai_dev_browser.core.connection import connect_browser

from .test_worker_authorization_live import serve


@pytest.fixture
async def scoped_browser():
    session = await asyncio.to_thread(
        browser_start, headless=True, temp=True, reuse="none"
    )
    assert "error" not in session, session
    try:
        async with await connect_browser(port=session["port"]) as browser:
            yield browser
    finally:
        await asyncio.to_thread(browser_stop, session_id=session["session_id"])


async def test_isolated_tab_keeps_sibling_and_original_tabs(scoped_browser):
    browser = scoped_browser
    original = browser.main_tab
    assert original is not None
    contexts_before, _ = await browser.connection.send(
        cdp.target.get_browser_contexts()
    )

    async def handle(request):
        user = request.query.get("user")
        response = web.Response(text=request.cookies.get("viewer", "signed out"))
        if user:
            response.set_cookie("viewer", user)
        return response

    app = web.Application()
    app.router.add_get("/", handle)
    runner, origin = await serve(app)
    try:
        async with browser.isolated_tab(origin + "/?user=first") as first:
            await first.get(origin + "/")
            assert await first.evaluate("document.body.innerText") == "first"
            async with browser.isolated_tab(origin + "/?user=second") as second:
                assert first.target_id != second.target_id != original.target_id
                assert first.browser_context_id != second.browser_context_id
                assert first.browser_context_id not in contexts_before
                assert second.browser_context_id not in contexts_before
                await second.get(origin + "/")
                assert await second.evaluate("document.body.innerText") == "second"
                await first.get(origin + "/")
                assert await first.evaluate("document.body.innerText") == "first"
            current, _ = await browser.connection.send(
                cdp.target.get_browser_contexts()
            )
            assert second.browser_context_id not in current
            assert first.browser_context_id in current
            assert await first.evaluate("document.body.innerText") == "first"
        await browser.update_targets()
        assert original in browser.tabs
        assert all(
            t.target_id not in {first.target_id, second.target_id} for t in browser.tabs
        )
        current, _ = await browser.connection.send(cdp.target.get_browser_contexts())
        assert set(current) == set(contexts_before)
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    "method", ["Target.createBrowserContext", "Target.createTarget"]
)
async def test_cancelled_isolated_tab_disposes_real_partial_context(
    scoped_browser, monkeypatch, method
):
    browser = scoped_browser
    contexts_before, _ = await browser.connection.send(
        cdp.target.get_browser_contexts()
    )
    tabs_before = {tab.target_id for tab in browser.tabs}
    sent, allow_receipt = asyncio.Event(), asyncio.Event()
    send = CDPConnection.send

    async def delayed(self, command, *args, **kwargs):
        original = next(command)
        result = await send(self, _resume_command(original, command), *args, **kwargs)
        if self is not browser.connection and original["method"] == method:
            sent.set()
            await allow_receipt.wait()
        return result

    monkeypatch.setattr(CDPConnection, "send", delayed)

    async def allocate():
        async with browser.isolated_tab():
            pytest.fail("cancelled creation yielded a page")

    task = asyncio.create_task(allocate())
    try:
        await asyncio.wait_for(sent.wait(), 10)
        task.cancel()
        during, _ = await browser.connection.send(cdp.target.get_browser_contexts())
        assert len(set(during) - set(contexts_before)) == 1
        allow_receipt.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        after, _ = await browser.connection.send(cdp.target.get_browser_contexts())
        assert set(after) == set(contexts_before)
        await browser.update_targets()
        assert {tab.target_id for tab in browser.tabs} == tabs_before
    finally:
        allow_receipt.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
