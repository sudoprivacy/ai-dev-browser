"""Real Chrome acceptance for scoped browser SDK operations."""

import asyncio
import json

import pytest
from aiohttp import web

from ai_dev_browser import cdp
from ai_dev_browser.core._tab import _resume_command
from ai_dev_browser.core._transport import CDPConnection, ProtocolException
from ai_dev_browser.core.browser import browser_start, browser_stop
from ai_dev_browser.core.connection import connect_browser
from ai_dev_browser.core.interaction import InputReadinessError, click_once, touch_once
from ai_dev_browser.core.interception import pause_request
from ai_dev_browser.core.navigation import page_goto, page_reload
from ai_dev_browser.core.network_state import offline
from ai_dev_browser.core.observation import (
    ObservationError,
    expect_navigation_response,
    expect_popup,
    expect_response,
)

from .test_remote_view import wait_for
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

    async def wait_for_viewer_cookie(tab, user):
        # Chrome can yield the new tab before its initial login has settled.
        # Read the exact context's cookie before issuing the next navigation.
        await wait_for(
            lambda: browser.connection.send(
                cdp.storage.get_cookies(browser_context_id=tab.browser_context_id)
            ),
            lambda cookies: any(
                c.name == "viewer" and c.value == user for c in cookies
            ),
        )

    app = web.Application()
    app.router.add_get("/", handle)
    runner, origin = await serve(app)
    try:
        async with browser.isolated_tab(origin + "/?user=first") as first:
            await wait_for_viewer_cookie(first, "first")
            await first.get(origin + "/")
            assert await first.evaluate("document.body.innerText") == "first"
            async with browser.isolated_tab(origin + "/?user=second") as second:
                assert first.target_id != second.target_id != original.target_id
                assert first.browser_context_id != second.browser_context_id
                assert first.browser_context_id not in contexts_before
                assert second.browser_context_id not in contexts_before
                await wait_for_viewer_cookie(second, "second")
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
            tag = request.headers.get("x-fixture", request.query.get("fixture", ""))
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


async def test_offline_network_and_navigator_agree_after_document_replacement(
    observed_site, tmp_path
):
    tab, origin, _, _, received, _ = observed_site
    file = tmp_path / "offline-guide.html"
    file.write_text("<title>Offline guide</title>", encoding="utf-8")

    async def probe(page, label):
        url = json.dumps(origin + "/data?fixture=" + label)
        script = f"""async () => {{
            const reached = await fetch({url}, {{
                cache: 'no-store', mode: 'no-cors',
            }}).then(() => true, () => false);
            return [navigator.onLine, reached];
        }}"""
        return await page.evaluate(f"({script})()", await_promise=True)

    await tab.get(file.as_uri())
    assert await probe(tab, "initial") == [True, True]
    await tab.get("about:blank")
    inline_url = json.dumps(origin + "/data?fixture=inline")
    file.write_text(
        "<title>Offline guide</title><script>"
        f"window.inlineNetworkReached = fetch({inline_url},"
        "{cache:'no-store',mode:'no-cors'}).then(()=>true,()=>false);</script>",
        encoding="utf-8",
    )
    original = await tab.send(cdp.page.get_frame_tree())
    reader = CDPConnection(tab._connection.websocket_url)

    async def read_native(expression):
        value, error = await reader.send(
            cdp.runtime.evaluate(expression, await_promise=True, return_by_value=True)
        )
        assert error is None
        return value.value

    async with tab.browser.isolated_tab(origin + "/") as sibling:
        async with offline(tab):
            await reader.connect()
            try:
                assert await read_native("navigator.onLine") is False
                await tab.get(file.as_uri())
                replacement = await tab.send(cdp.page.get_frame_tree())
                assert original.frame.loader_id != replacement.frame.loader_id
                await wait_for(
                    lambda: read_native("typeof window.inlineNetworkReached?.then"),
                    lambda value: value == "function",
                )
                assert await read_native("window.inlineNetworkReached") is False
                await wait_for(
                    lambda: read_native("navigator.onLine"),
                    lambda value: value is False,
                )
                assert await tab.evaluate("document.title") == "Offline guide"
                assert await probe(tab, "blocked") == [False, False]
                assert await probe(sibling, "sibling") == [True, True]
            finally:
                await reader.disconnect()
        assert await probe(tab, "restored") == [True, True]
    assert received == [("GET", "initial"), ("GET", "sibling"), ("GET", "restored")]


async def test_cancelled_offline_scope_restores_browser_network(observed_site):
    tab, _, _, _, received, _ = observed_site
    ready = asyncio.Event()

    async def hold():
        async with offline(tab):
            assert await tab.evaluate("navigator.onLine") is False
            ready.set()
            await asyncio.Future()

    task = asyncio.create_task(hold())
    try:
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await tab.evaluate("navigator.onLine") is True
        assert (
            await tab.evaluate(
                "fetch('/data',{headers:{'x-fixture':'restored'}}).then(r=>r.text())",
                await_promise=True,
            )
            == "restored"
        )
        assert received == [("GET", "restored")]
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _install_input_fixture(tab):
    await tab.bring_to_front()
    await tab.evaluate(
        """(() => {
            document.body.innerHTML = `
              <style>
                #control,#neighbor { position:absolute; left:40px; top:40px;
                    width:140px; height:60px; touch-action:none; }
                #neighbor { left:300px; }
              </style>
              <button id="control" data-version="old">Send</button>
              <button id="neighbor">Other</button>`;
            window.clicks = [];
            window.touches = [];
            window.hoverCount = 0;
            document.addEventListener('mousedown', e => clicks.push(
                [e.target.id, e.target.dataset.version || '', e.isTrusted]), true);
            for (const type of ['touchstart','touchmove','touchend']) {
                document.addEventListener(type, e => {
                    const point = e.changedTouches[0];
                    touches.push([type, e.target.id, point.clientX, point.clientY, e.isTrusted]);
                }, true);
            }
        })()"""
    )
    target = await tab.query_selector("#control")
    assert target is not None
    return target


async def test_strict_selector_waits_for_replacement_then_presses_once(observed_site):
    tab, *_ = observed_site
    old = await _install_input_fixture(tab)
    await tab.evaluate(
        """(() => {
            const previous = document.querySelector('#control');
            previous.disabled = true;
            setTimeout(() => {
                const replacement = previous.cloneNode(true);
                replacement.dataset.version = 'new';
                replacement.disabled = false;
                previous.replaceWith(replacement);
            }, 250);
        })()"""
    )
    await click_once(tab, "#control")
    assert await tab.evaluate("window.clicks") == [["control", "new", True]]
    with pytest.raises(InputReadinessError) as detached:
        await click_once(tab, old, timeout=0.5)
    assert detached.value.reason == "detached"
    assert await tab.evaluate("window.clicks") == [["control", "new", True]]


async def test_strict_click_waits_for_slow_paints_after_hover(observed_site):
    tab, *_ = observed_site
    original = await _install_input_fixture(tab)
    # Delay delivery of real animation frames after the pointer arrives.
    # No input or browser actionability response is synthesized.
    await tab.evaluate(
        """(() => {
            const paint = window.requestAnimationFrame.bind(window);
            window.delayedPaints = 0;
            document.querySelector('#control').addEventListener('mouseenter', () => {
                hoverCount++;
                window.requestAnimationFrame = callback => {
                    const start = performance.now();
                    function delayed(timestamp) {
                        if (performance.now() - start < 150) return paint(delayed);
                        delayedPaints++;
                        callback(timestamp);
                    }
                    return paint(delayed);
                };
            });
        })()"""
    )
    await click_once(tab, original)
    assert await tab.evaluate("hoverCount") == 1
    assert await tab.evaluate("delayedPaints") >= 2
    assert await tab.evaluate("window.clicks") == [["control", "old", True]]


async def test_strict_click_withholds_input_without_a_paint(observed_site):
    tab, *_ = observed_site
    original = await _install_input_fixture(tab)
    await tab.evaluate("window.requestAnimationFrame = () => 0; true")
    with pytest.raises(InputReadinessError) as withheld:
        await asyncio.wait_for(click_once(tab, original, timeout=0.5), 5)
    assert withheld.value.reason in {"deadline", "not_painting", "target_not_painting"}
    assert await tab.evaluate("window.clicks") == []


@pytest.mark.parametrize(
    "during_pause", ["stable", "replace", "blur", "hidden", "no-frame"]
)
async def test_strict_click_waits_for_real_frames_on_the_hovered_node(
    observed_site, during_pause
):
    tab, *_ = observed_site
    await _install_input_fixture(tab)
    await tab.evaluate(
        f"""(() => {{
            const control = document.querySelector('#control');
            const pause = {json.dumps(during_pause)};
            window.moves = 0;
            document.addEventListener('mousemove', () => moves++, true);
            window.paints = 0;
            window.presses = [];
            document.addEventListener('mousedown', () => presses.push(paints), true);
            control.addEventListener('mouseenter', () => {{
                hoverCount++;
                const frame = window.requestAnimationFrame.bind(window);
                // Delay delivery until a real frame after the compositor pause.
                window.requestAnimationFrame = cb => setTimeout(() => {{
                    if (pause === 'no-frame') return;
                    if (pause === 'blur') window.dispatchEvent(new Event('blur'));
                    if (pause === 'hidden') document.dispatchEvent(new Event('visibilitychange'));
                    if (pause === 'replace') {{
                        const other = control.cloneNode(true);
                        other.dataset.version = 'new';
                        control.replaceWith(other);
                    }}
                    frame(t => {{ paints++; cb(t); }});
                }}, 160);
                window.cancelAnimationFrame = clearTimeout;
            }}, {{once:true}});
        }})()"""
    )
    if during_pause == "stable":
        await click_once(tab, "#control", timeout=3)
        assert await tab.evaluate("window.clicks") == [["control", "old", True]]
        assert await tab.evaluate("window.presses") == [2]
    else:
        with pytest.raises(InputReadinessError) as refused:
            await click_once(tab, "#control", timeout=1)
        if during_pause == "no-frame":
            assert refused.value.reason in {
                "deadline",
                "target_not_painting",
                "not_painting",
            }
        else:
            assert (
                refused.value.reason
                == {
                    "replace": "detached",
                    "blur": "unfocused",
                    "hidden": "hidden",
                }[during_pause]
            )
        assert await tab.evaluate("window.clicks") == []
    assert await tab.evaluate("[moves, hoverCount]") == [1, 1]


@pytest.mark.parametrize("mutation", ["replace", "move", "cover", "clip"])
async def test_strict_click_refuses_changes_before_press(observed_site, mutation):
    tab, *_ = observed_site
    original = await _install_input_fixture(tab)
    source = {
        "replace": """const clone = el.cloneNode(true);
            clone.dataset.version = 'new'; el.replaceWith(clone);""",
        "move": """el.style.left = '300px'; neighbor.style.left = '40px';""",
        "cover": """neighbor.style.left = '40px'; neighbor.style.zIndex = '2';""",
        "clip": """const clip = document.createElement('div');
            clip.style = 'overflow:hidden;position:absolute;left:40px;top:40px;width:12px;height:12px';
            document.body.append(clip); clip.append(el);""",
    }[mutation]
    await tab.evaluate(
        f"""(() => {{
            const el = document.querySelector('#control');
            el.addEventListener('mouseenter', () => {{ hoverCount++; {source} }}, {{once:true}});
        }})()"""
    )
    with pytest.raises(InputReadinessError) as withheld:
        await click_once(tab, original, timeout=2)
    assert withheld.value.reason in {
        "detached",
        "target_moved_after_hover",
        "covered_or_not_hit_target",
        "clipped",
    }
    assert await tab.evaluate("hoverCount") == 1
    assert await tab.evaluate("window.clicks") == []


async def test_strict_touch_waits_for_exact_mapped_point_and_keeps_one_origin(
    observed_site,
):
    tab, *_ = observed_site
    original = await _install_input_fixture(tab)
    await tab.send(cdp.emulation.set_touch_emulation_enabled(True, max_touch_points=1))
    await tab.evaluate(
        """(() => {
            const cover = document.createElement('div');
            cover.id = 'cover';
            cover.style = 'position:absolute;z-index:10;left:40px;top:40px;width:40px;height:60px';
            document.body.append(cover);
        })()"""
    )
    with pytest.raises(InputReadinessError):
        await touch_once(tab, original, (52, 52), timeout=0.3)
    assert await tab.evaluate("touches") == []
    await tab.evaluate(
        "setTimeout(() => document.querySelector('#cover').remove(), 150)"
    )
    await touch_once(tab, original, (52, 52), moves=[(58, 57), (63, 63)])
    touches = await tab.evaluate("touches")
    assert touches[0] == ["touchstart", "control", 52, 52, True]
    assert touches[-1] == ["touchend", "control", 63, 63, True]
    assert [event[0] for event in touches].count("touchstart") == 1
    assert [event[0] for event in touches].count("touchend") == 1
    assert all(event[1] == "control" and event[-1] for event in touches)


async def test_cancelled_strict_click_keeps_one_press_and_release(
    observed_site, monkeypatch
):
    tab, *_ = observed_site
    original = await _install_input_fixture(tab)
    await tab.evaluate(
        "document.addEventListener('mouseup', e => window.released = e.isTrusted)"
    )
    send = tab.send
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(command, *args, **kwargs):
        first = next(command)
        result = await send(_resume_command(first, command), *args, **kwargs)
        if (first.get("params") or {}).get("type") == "mousePressed":
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(tab, "send", delayed)
    task = asyncio.create_task(click_once(tab, original))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        assert await tab.evaluate("window.clicks") == [["control", "old", True]]
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await tab.evaluate("window.released") is True
        assert await tab.evaluate("window.clicks") == [["control", "old", True]]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
