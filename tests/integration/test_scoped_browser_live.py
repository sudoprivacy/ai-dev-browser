"""Real Chrome acceptance for scoped browser SDK operations."""

import asyncio

import pytest
from aiohttp import web

from ai_dev_browser import cdp
from ai_dev_browser.core._tab import _resume_command
from ai_dev_browser.core._transport import CDPConnection, ProtocolException
from ai_dev_browser.core.browser import browser_start, browser_stop
from ai_dev_browser.core.connection import connect_browser
from ai_dev_browser.core.interception import pause_request
from ai_dev_browser.core.navigation import page_goto, page_reload
from ai_dev_browser.core.observation import (
    ObservationError,
    expect_navigation_response,
    expect_popup,
    expect_response,
)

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


@pytest.fixture
async def observed_site(scoped_browser):
    started, finish = asyncio.Event(), asyncio.Event()
    received = []
    document_codes = []
    app = web.Application()

    async def handle(request):
        if request.path == "/data":
            tag = request.headers.get("x-fixture", "")
            received.append((request.method, tag))
            if tag == "old":
                started.set()
                await finish.wait()
            if tag == "original":
                return web.Response(body=b"\x00original\xff")
            return web.Response(text=tag)
        if request.path == "/redirect":
            raise web.HTTPFound("/popup")
        if request.path == "/document":
            code = 200 if not document_codes else 403
            document_codes.append(code)
            return web.Response(
                text="<title>Same page</title>", status=code, content_type="text/html"
            )
        return web.Response(text="<title>Fixture</title>", content_type="text/html")

    app.router.add_route("*", "/{path:.*}", handle)
    runner, origin = await serve(app)
    try:
        tab = scoped_browser.main_tab
        assert tab is not None
        await tab.get(origin + "/")
        yield tab, origin, started, finish, received, document_codes
    finally:
        finish.set()
        await runner.cleanup()


async def test_expect_response_uses_only_the_original_request_bytes(observed_site):
    tab, origin, started, finish, received, _ = observed_site
    await tab.evaluate("void fetch('/data', {headers: {'x-fixture':'old'}})")
    await asyncio.wait_for(started.wait(), 5)

    async def action():
        finish.set()
        await tab.evaluate(
            """void Promise.all([
                fetch('/data', {method:'POST', headers:{'x-fixture':'other-method'}}),
                fetch('/data', {headers:{'x-fixture':'other-get'}}),
                fetch('/data', {headers:{'x-fixture':'original'}})
            ])"""
        )

    response = await expect_response(
        tab,
        action,
        url=origin + "/data",
        include_body=True,
        predicate=lambda request: any(
            key.lower() == "x-fixture" and value == "original"
            for key, value in request.headers.items()
        ),
    )
    assert response.status == 200 and response.body == b"\x00original\xff"
    assert sorted(received) == [
        ("GET", "old"),
        ("GET", "original"),
        ("GET", "other-get"),
        ("POST", "other-method"),
    ]
    assert origin not in repr(response) and "original" not in repr(response)


async def test_expect_response_refuses_ambiguity_and_reports_real_http_failure(
    observed_site,
):
    tab, origin, started, finish, received, _ = observed_site

    async def duplicate():
        await tab.evaluate(
            """Promise.all([
                fetch('/data', {method:'POST', body:'first'}),
                fetch('/data', {method:'POST', body:'second'}),
            ]).then(() => true)""",
            await_promise=True,
        )

    with pytest.raises(ObservationError) as ambiguous:
        await expect_response(tab, duplicate, method="POST", url=origin + "/data")
    assert ambiguous.value.code == "ambiguous_response"
    assert received == [("POST", ""), ("POST", "")]

    async def abort():
        await tab.evaluate(
            """(() => {
              window.controller = new AbortController();
              fetch('/data', {headers: {'x-fixture':'old'}, signal: controller.signal})
                .catch(() => {});
            })()"""
        )
        await asyncio.wait_for(started.wait(), 5)
        await tab.evaluate("controller.abort()")

    with pytest.raises(ObservationError) as failed:
        await expect_response(tab, abort, url=origin + "/data")
    assert failed.value.code == "loading_failed"
    finish.set()


async def test_navigation_receipt_tracks_redirect_http_status_and_same_document(
    observed_site,
):
    tab, origin, _, _, _, document_codes = observed_site
    redirected = await expect_navigation_response(
        tab, lambda: page_goto(tab, origin + "/redirect")
    )
    assert (redirected.status, redirected.url, redirected.redirect_count) == (
        200,
        origin + "/popup",
        1,
    )
    first = await expect_navigation_response(
        tab, lambda: page_goto(tab, origin + "/document")
    )
    reload_status = []

    async def reload():
        reload_status.append(await page_reload(tab))

    second = await expect_navigation_response(tab, reload)
    assert (first.status, second.status) == (200, 403)
    assert reload_status == [True] and document_codes == [200, 403]
    receipt = await expect_navigation_response(
        tab, lambda: tab.evaluate("location.hash='section'")
    )
    assert receipt is None
    assert document_codes == [200, 403]


async def test_popup_preserves_noopener_and_ignores_existing_same_url(observed_site):
    tab, origin, _, _, _, _ = observed_site
    existing = await tab.browser.get(origin + "/popup")
    assert existing.target_id != tab.target_id

    async def open_one():
        await tab.evaluate("void window.open('/redirect', '_blank', 'noopener')")

    opened = await expect_popup(tab, open_one, url=origin + "/popup")
    assert opened.target_id not in {existing.target_id, tab.target_id}
    assert await opened.evaluate("window.opener === null")

    created = []

    async def open_two():
        for _ in range(2):
            created.append(
                await tab.browser.connection.send(
                    cdp.target.create_target(origin + "/popup")
                )
            )

    with pytest.raises(ObservationError) as ambiguous:
        await expect_popup(tab, open_two, url=origin + "/popup")
    assert ambiguous.value.code == "ambiguous_popup"
    assert len(set(created)) == 2


@pytest.mark.parametrize("termination", ["cancel", "timeout"])
async def test_response_observation_cleans_up_after_incomplete_action(
    observed_site, termination
):
    tab, origin, started, finish, received, _ = observed_site
    before = {
        kind: list(handlers) for kind, handlers in tab._connection.handlers.items()
    }

    async def hold():
        await tab.evaluate("void fetch('/data', {headers:{'x-fixture':'old'}})")
        await asyncio.wait_for(started.wait(), 5)

    task = asyncio.create_task(
        expect_response(tab, hold, url=origin + "/data", timeout=2)
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        if termination == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(ObservationError) as expired:
                await task
            assert expired.value.code == "timeout"
        finish.set()
        assert tab._connection.handlers == before

        async def new_request():
            await tab.evaluate("void fetch('/data', {headers:{'x-fixture':'new'}})")

        response = await expect_response(
            tab, new_request, url=origin + "/data", include_body=True
        )
        assert response.body == b"new"
        assert received == [("GET", "old"), ("GET", "new")]
    finally:
        finish.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("stage", ["request", "response"])
async def test_pause_passes_other_traffic_and_resumes_original_once(
    observed_site, stage
):
    tab, origin, _, _, received, _ = observed_site
    async with pause_request(
        tab, url=origin + "/data", method="POST", stage=stage
    ) as scope:
        await tab.evaluate(
            """void (window.original = fetch('/data', {
                 method: 'POST', headers: {'x-fixture':'original'}
               }).then(r => r.arrayBuffer()).then(buf => Array.from(new Uint8Array(buf)))
                 .then(bytes => window.originalBytes = bytes))"""
        )
        request = await scope.wait()
        assert request.network_id
        assert request.response_status == (200 if stage == "response" else None)
        assert (
            await tab.evaluate(
                "fetch('/data',{headers:{'x-fixture':'unrelated'}}).then(r=>r.text())",
                await_promise=True,
            )
            == "unrelated"
        )
        assert (
            ("POST", "original") in received
            if stage == "response"
            else ("POST", "original") not in received
        )
        assert await tab.evaluate("window.originalBytes === undefined")
        await request.resume()
        with pytest.raises(ObservationError) as already:
            await request.resume()
        assert already.value.code == "request_already_resumed"
        assert await tab.evaluate("window.original", await_promise=True) == list(
            b"\x00original\xff"
        )
    assert sorted(received) == [("GET", "unrelated"), ("POST", "original")]


async def test_cancelled_interception_releases_pending_original(observed_site):
    tab, origin, _, _, received, _ = observed_site
    paused = asyncio.Event()

    async def hold():
        async with pause_request(tab, url=origin + "/data") as scope:
            await tab.evaluate(
                "void (window.result = fetch('/data',{headers:{'x-fixture':'released'}}).then(r=>r.text()))"
            )
            await scope.wait()
            paused.set()
            await asyncio.Future()

    task = asyncio.create_task(hold())
    try:
        await asyncio.wait_for(paused.wait(), 5)
        assert received == []
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await tab.evaluate("window.result", await_promise=True) == "released"
        assert received == [("GET", "released")]
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_interception_cleanup_when_its_real_target_is_destroyed(observed_site):
    original, origin, _, _, received, _ = observed_site
    tab = await original.browser.get(origin + "/")
    async with pause_request(tab, url=origin + "/data") as scope:
        await tab.evaluate("void fetch('/data',{headers:{'x-fixture':'abandoned'}})")
        await scope.wait()
        assert received == []
        assert await original.browser.connection.send(
            cdp.target.close_target(tab.target_id)
        )
    await original.browser.update_targets()
    assert tab not in original.browser.tabs
    assert original in original.browser.tabs
    assert await original.evaluate("document.title") == "Fixture"


async def test_interception_does_not_hide_cleanup_failure_for_live_target(
    observed_site, monkeypatch
):
    tab, origin, _, _, _, _ = observed_site
    send = CDPConnection.send

    async def fail_disable(self, command, *args, **kwargs):
        original = next(command)
        if original["method"] == "Fetch.disable":
            raise ProtocolException("fixture failed to disable interception")
        return await send(self, _resume_command(original, command), *args, **kwargs)

    monkeypatch.setattr(CDPConnection, "send", fail_disable)
    with pytest.raises(ObservationError) as cleanup:
        async with pause_request(tab, url=origin + "/data"):
            assert await tab.evaluate("document.title") == "Fixture"
    assert cleanup.value.code == "interception_cleanup_failed"
    assert await tab.evaluate("document.title") == "Fixture"
