"""Actual Worker TCP and Chrome; the original journal/custody grants are fixtures."""

import asyncio
import json
import os
import sys

import aiohttp
from aiohttp import web

from ai_dev_browser.core import _session
from ai_dev_browser.remote.worker import Worker, application
from ai_dev_browser.remote.worker_input import HostInputHooks
from tests.integration.test_worker_authorization_live import serve


async def worker_input_journey(directory):
    binding = {"orgId": "fixture", "userId": "original", "sessionId": "input-owner"}
    controller, viewer = "user-original", "original-viewer"
    held, allowed = False, True
    released = asyncio.Event()
    keys, journal, trace = [], [], []

    async def form(request):
        return web.Response(
            text="""<!doctype html><meta charset="utf-8"><title>Original input owner</title>
<input id="field" style="position:absolute;left:12px;top:12px;width:300px;height:50px">
<script>for(const type of ['keydown','keyup']) addEventListener(type,e=>fetch('/key',{
method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
type:e.type,key:e.key,trusted:e.isTrusted})}));</script>""",
            content_type="text/html",
        )

    async def key(request):
        value = await request.json()
        keys.append(value)
        if value["type"] == "keyup":
            released.set()
        return web.json_response({"ok": True})

    website = web.Application()
    website.router.add_get("/", form)
    website.router.add_post("/key", key)
    site_runner, site = await serve(website)

    def append(value):
        with (directory / "original-input-journal.jsonl").open("ab") as file:
            file.write((json.dumps(value) + "\n").encode())
            file.flush()
            os.fsync(file.fileno())
        journal.append(value)

    def owns(original, actor, owned):
        assert original == binding and actor == controller
        assert owned == controller + ":" + viewer

    async def dispatch(original, actor, owned, event, commands):
        nonlocal held
        owns(original, actor, owned)
        assert event == {"kind": "press-shift"} and not held
        append({"phase": "held", "code": "ShiftLeft"})
        held = True
        await commands.call(
            "Input.dispatchKeyEvent",
            {
                "type": "rawKeyDown",
                "key": "Shift",
                "code": "ShiftLeft",
                "windowsVirtualKeyCode": 16,
                "modifiers": 8,
            },
        )

    async def release(original, actor, owned, commands):
        nonlocal held
        owns(original, actor, owned)
        assert held
        await commands.call(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": "Shift",
                "code": "ShiftLeft",
                "windowsVirtualKeyCode": 16,
                "modifiers": 0,
            },
        )
        held = False
        append({"phase": "released", "code": "ShiftLeft"})

    def has_held(original, actor, owned):
        owns(original, actor, owned)
        return held

    async def custody(original, actor, owned):
        owns(original, actor, owned)

    worker = Worker(
        directory / "worker",
        "host-fixture",
        "ai-fixture",
        display_mode="native",
        chrome_path=os.environ["AI_DEV_BROWSER_CHROME"],
        chrome_args=["--no-sandbox"] if sys.platform == "linux" else [],
        require_host_authorization=True,
        host_input_hooks=HostInputHooks(dispatch, release, has_held, custody),
    )

    async def authorization(request, original, actor, action):
        assert original == binding and actor == controller

        async def current():
            if not allowed:
                raise PermissionError("fixture original read/input grant withdrawn")

        return current

    sdk_runner, origin = await serve(
        application(worker, host_authorization=authorization)
    )
    try:
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer host-fixture"}
        ) as http:

            async def post(path, body, status=200, *, headers=None):
                async with http.post(
                    origin + path, json=body, headers=headers
                ) as response:
                    value = await response.json()
                    trace.append({"path": path, "status": response.status})
                    assert response.status == status, value
                    return value

            async def invoke(action, status=200):
                return await post(
                    "/invoke",
                    {"binding": binding, "controller": controller, "action": action},
                    status,
                )

            await invoke({"kind": "start", "isHeadless": True, "transport": "cdp"})
            native = worker.browser["session_id"]
            await invoke(
                {
                    "kind": "navigate",
                    "url": site + "/",
                    "controlEpoch": worker.control.epoch,
                    "targetEpoch": worker.control.target_epoch,
                }
            )
            await invoke({"kind": "attach", "viewerId": viewer})
            epochs = {
                "controlEpoch": worker.control.epoch,
                "targetEpoch": worker.control.target_epoch,
            }
            await invoke(
                {
                    "kind": "input",
                    "input": {"kind": "click", "x": 30, "y": 30},
                    **epochs,
                }
            )
            press = {
                "kind": "host-input",
                "viewerId": viewer,
                "event": {"kind": "press-shift"},
                **epochs,
            }
            await invoke(press)
            assert held and len(worker.host_input.leases) == 1
            assert journal == [{"phase": "held", "code": "ShiftLeft"}]
            snapshot = worker.control.snapshot()
            allowed = False
            assert await invoke(press, 409) == {"error": "browser_authorization_denied"}
            assert await invoke({"kind": "state"}, 409) == {
                "error": "browser_authorization_denied"
            }
            body = {"binding": binding, "controller": controller, "viewerId": viewer}
            async with http.post(
                origin + "/input/cleanup",
                json=body,
                headers={"Authorization": "Bearer ai-fixture"},
            ) as response:
                assert response.status == 403
            assert held and not released.is_set()
            assert await post("/input/cleanup", body) == {"released": True}
            await asyncio.wait_for(released.wait(), 5)
            assert keys == [
                {"type": "keydown", "key": "Shift", "trusted": True},
                {"type": "keyup", "key": "Shift", "trusted": True},
            ]
            assert not held and not worker.host_input.leases
            assert worker.control.snapshot() == snapshot
            assert _session.same_process(_session.read(native))
            assert await post("/input/cleanup", body, 409) == {
                "error": "browser_input_context_changed"
            }
            assert len(keys) == len(journal) == 2
            allowed = True
            await invoke({"kind": "detach", "viewerId": viewer})
            assert len(keys) == len(journal) == 2
            (directory / "worker-input-tcp-observation.json").write_text(
                json.dumps(
                    {
                        "keys": keys,
                        "journal": journal,
                        "trace": trace,
                        "originalEpochsAndNativeProcessRetained": True,
                        "noReadGrantDuringReleaseOnlyCleanup": True,
                        "hostGrantJournalAndCustodyAreFixtures": True,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
    finally:
        allowed = True
        await sdk_runner.cleanup()
        await site_runner.cleanup()
