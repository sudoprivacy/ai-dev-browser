"""Real Chrome, including lost channels and two simultaneous owners."""

import asyncio
import os
import sys
import psutil
import pytest

from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.launch import LaunchOptions
from ai_dev_browser.remote.worker import Worker
from .test_worker_frames_live import exercise_worker_frames

pytest_plugins = ["tests.integration.test_extension_frames_live"]

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.name != "posix", reason="POSIX pipe"),
]


class PrivateWorker(Worker):
    def launch_options(self, action):
        return LaunchOptions(private_cdp=True, locale="en-US")


async def test_private_worker_has_no_debug_listener_or_cross_target_events(tmp_path):
    root = PrivateWorker(tmp_path / "root", "host", "agent")
    workers = [root, root.isolated(tmp_path / "other")]
    try:
        for i, worker in enumerate(workers):
            worker.bind({"orgId": "org", "userId": "owner", "sessionId": str(i)})
            await worker.start({"isHeadless": True, "transport": "cdp"}, "owner")
            process = psutil.Process(worker.browser["pid"])
            assert "--remote-debugging-pipe" in process.cmdline()
            if sys.platform == "darwin":
                assert "--use-mock-keychain" not in process.cmdline()
            assert not any(
                arg.startswith("--remote-debugging-port") for arg in process.cmdline()
            )
            assert not (worker.root / "chrome" / "DevToolsActivePort").exists()
            connections = (
                getattr(process, "net_connections", None) or process.connections
            )
            assert not any(
                c.status == psutil.CONN_LISTEN for c in connections(kind="tcp")
            )
            session = worker.session
            page = await session._connect_page()
            assert await page.js(f"window.testMarker={i}") == i
            browser = await session._connect_browser()
            assert (await browser.call("Browser.getVersion"))["product"]
            assert (await page.call("Page.captureScreenshot"))["data"]
            # The observer and the SDK Tab must be independent channels even
            # when they have the same target ID and both counters start at 1.
            tab = next(
                t for t in session.browser.tabs if t.target_id == session.target_id
            )
            assert await asyncio.gather(
                page.js("window.testMarker"), tab.evaluate("window.testMarker")
            ) == [i, i]
            initial = session.target_id
            target = (
                await browser.call("Target.createTarget", {"url": "about:blank"})
            )["targetId"]
            await session._refresh()
            await session._select(target)
            assert (
                await (await session._connect_page()).js("typeof window.testMarker")
                == "undefined"
            )
            await session._select(initial)
            assert await (await session._connect_page()).js("window.testMarker") == i
        # No discovery by port, reconnect, or replacement after a broken pipe.
        lost = root._pipe.process
        lost.kill()
        await asyncio.to_thread(lost.wait, timeout=8)
        await asyncio.wait_for(root.session._page.reader, 5)
        with pytest.raises(ControlError, match="browser_disconnected"):
            await root.session._connect_page()
        assert root._pipe.process is lost
        assert await workers[1].session._page.js("window.testMarker") == 1
    finally:
        await asyncio.gather(*(w.close() for w in workers))


async def test_isolated_context_uses_private_target_channels(tmp_path):
    worker = PrivateWorker(tmp_path / "profile", "host", "agent")
    try:
        worker.bind({"orgId": "org", "userId": "owner", "sessionId": "pipe"})
        await worker.start({"isHeadless": True, "transport": "cdp"}, "owner")
        browser = worker.session.browser
        original = next(
            t for t in browser.tabs if t.target_id == worker.session.target_id
        )
        assert await original.evaluate("window.marker='original'") == "original"
        async with browser.isolated_tab() as isolated:
            assert isolated.target_id != original.target_id
            assert await isolated.evaluate("typeof window.marker") == "undefined"
            assert await isolated.evaluate("window.marker='isolated'") == "isolated"
            await browser.update_targets()
            assert (
                next(t for t in browser.tabs if t.target_id == isolated.target_id)
                is isolated
            )
            assert await original.evaluate("window.marker") == "original"
        await browser.update_targets()
        assert isolated.target_id not in {t.target_id for t in browser.tabs}
        assert await original.evaluate("window.marker") == "original"
    finally:
        await worker.close()


async def test_private_worker_rejects_alternate_debugging_and_extension(tmp_path):
    worker = PrivateWorker(
        tmp_path, "host", "agent", chrome_args=["--remote-debugging-port=0"]
    )
    try:
        worker.bind({"orgId": "org", "userId": "owner", "sessionId": "one"})
        with pytest.raises(ControlError, match="private_browser_launch_required"):
            await worker.start({"isHeadless": True, "transport": "extension"}, "owner")
        with pytest.raises(ControlError, match="browser_start_failed"):
            await worker.start({"isHeadless": True, "transport": "cdp"}, "owner")
        assert not worker.browser and not worker.pending_launch
    finally:
        await worker.close()


async def test_private_worker_child_frame_control(tmp_path, frame_site):
    await exercise_worker_frames(tmp_path, frame_site, "cdp", PrivateWorker)


@pytest.mark.parametrize("kind", ["select-tab", "new-tab"])
async def test_revoked_focus_keeps_the_original_tab_for_takeover(
    tmp_path, kind, monkeypatch
):
    worker = PrivateWorker(tmp_path, "host", "agent")
    try:
        worker.bind({"orgId": "org", "userId": "owner", "sessionId": "focus"})
        await worker.start({"isHeadless": True, "transport": "cdp"}, "ai")
        session = worker.session
        original = session.target_id
        page = await session._connect_page()
        await page.call("Page.bringToFront")
        browser = await session._connect_browser()
        action = {"kind": kind}
        if kind == "select-tab":
            created = await browser.call(
                "Target.createTarget", {"url": "about:blank", "background": True}
            )
            action["targetId"] = created["targetId"]
        assert await page.js("document.visibilityState") == "visible"
        control = session.control
        version = control.epoch, control.target_epoch
        open_channel = session._open_channel
        revoked = False

        async def revoke_during_attach(connection):
            nonlocal revoked
            channel = await open_channel(connection)
            revoked = True
            return channel

        async def check():
            if revoked:
                raise PermissionError

        with monkeypatch.context() as patch:
            patch.setattr(session, "_open_channel", revoke_during_attach)
            with pytest.raises(ControlError, match="browser_authorization_denied"):
                await session.action("ai", *version, action, before_effect=check)
        assert revoked
        assert session.target_id == original
        assert session._page is page
        assert await page.js("document.visibilityState") == "visible"
        # Creating a background tab is already committed. No retry or close.
        await session.take("human", *version)
        state = await session.state()
        assert state["activeTargetId"] == original
        (other,) = (t["id"] for t in state["tabs"] if t["id"] != original)
        await session.action(
            "human",
            control.epoch,
            control.target_epoch,
            {"kind": "select-tab", "targetId": other},
        )
        assert session.target_id == other
        assert (
            await (await session._connect_page()).js("document.visibilityState")
            == "visible"
        )
    finally:
        await worker.close()


async def test_private_startup_timeout_then_reopen_same_profile(monkeypatch, tmp_path):
    from ai_dev_browser.core.config import STARTUP_TIMEOUT_ENV
    from ai_dev_browser.remote import chromium_pipe

    calls = []
    original = chromium_pipe.CDP.call
    stalled = asyncio.Event()
    failed_child = None

    async def observe(self, method, *args, **kwargs):
        nonlocal failed_child
        if method in ("Target.attachToBrowserTarget", "Target.createTarget"):
            calls.append((method, kwargs.get("timeout", "default")))
        if method == "Target.attachToBrowserTarget" and not stalled.is_set():
            failed_child = self.ws.process
            stalled.set()
            await asyncio.Event().wait()
        return await original(self, method, *args, **kwargs)

    worker = PrivateWorker(tmp_path, "host", "agent")
    worker.bind({"orgId": "org", "userId": "owner", "sessionId": "cold"})
    action = {"isHeadless": True, "transport": "cdp"}
    monkeypatch.setattr(chromium_pipe.CDP, "call", observe)
    try:
        with monkeypatch.context() as cold:
            cold.setenv(STARTUP_TIMEOUT_ENV, "0.1")
            with pytest.raises(ControlError, match="browser_start_failed") as error:
                await asyncio.wait_for(worker.start(action, "owner"), timeout=12)
        assert isinstance(error.value.__cause__, asyncio.TimeoutError)
        assert stalled.is_set() and failed_child.returncode is not None
        assert worker._pipe is None

        calls.clear()
        await worker.start(action, "owner")
        client = worker._pipe.client
        await client.connection.disconnect()
        await client.connection.connect()
        await client.update_targets()
        assert client._automation_target_id in {str(t.target_id) for t in client.tabs}
        assert calls == [
            ("Target.attachToBrowserTarget", None),
            ("Target.createTarget", None),
            ("Target.attachToBrowserTarget", "default"),
        ]
    finally:
        await worker.close()
