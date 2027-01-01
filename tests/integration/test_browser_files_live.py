"""Actual Chrome upload and download in one controlled persistent session."""

import asyncio
import base64
import hashlib
import json
import os
import sys
import uuid
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from ai_dev_browser.core.browser import browser_start, browser_stop
from ai_dev_browser.core.connection import (
    connect_browser,
    connect_extension,
    get_active_tab,
)
from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.files import BrowserFiles
from ai_dev_browser.remote.provision import (
    configure_managed_extension_file_access,
    prepare_managed_extension_profile,
)
from ai_dev_browser.remote.session import BrowserSession
from ai_dev_browser.remote.worker import Worker, application
from tests.integration.file_context_probe import file_headers, refuse_upload
from tests.integration.test_remote_view import wait_for
from tests.integration.test_worker_authorization_live import serve


FILE_PAGE_HTML = """<!doctype html><meta charset="utf-8"><title>Browser files</title>
    <style>body{margin:0}input,a{display:block;margin:24px;width:320px;height:48px}</style>
    <input id="upload" type="file"><a id="download" href="/download">Download the receipt</a>
    <script>document.cookie='file_login=present; Path=/; Max-Age=3600';
    upload.onclick=event=>fetch('/clicked',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({trusted:event.isTrusted})});
    upload.onchange=async event=>{const file=upload.files[0];
    await fetch('/receipt',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:file.name,text:await file.text(),trusted:event.isTrusted})});};</script>"""


@pytest.mark.parametrize(
    "transport",
    [
        "cdp",
        pytest.param(
            "extension",
            marks=pytest.mark.skipif(
                not os.environ.get("AI_DEV_BROWSER_MANAGED_EXTENSION_PROFILE"),
                reason="Signed managed Chrome fixture required",
            ),
        ),
    ],
)
async def test_real_file_picker_and_download_keep_profile_and_control(
    tmp_path, transport
):
    payload = ("browser file receipt " + uuid.uuid4().hex).encode()
    filename = "report_" + uuid.uuid4().hex[:8] + ".txt"
    receipts = []
    downloads = []
    clicks = []
    protocol_events = []
    html = FILE_PAGE_HTML

    async def page(_request):
        return web.Response(text=html, content_type="text/html")

    async def receive(request):
        value = await request.json()
        value["cookie"] = request.cookies.get("file_login")
        receipts.append(value)
        return web.json_response({"received": True})

    async def clicked(request):
        clicks.append(await request.json())
        return web.json_response({"clicked": True})

    async def download(request):
        downloads.append(request.cookies.get("file_login"))
        return web.Response(
            body=payload,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            content_type="application/octet-stream",
        )

    site = web.Application()
    site.add_routes(
        [
            web.get("/", page),
            web.post("/receipt", receive),
            web.post("/clicked", clicked),
            web.get("/download", download),
        ]
    )
    runner = web.AppRunner(site)
    await runner.setup()
    server = web.TCPSite(runner, "127.0.0.1", 0)
    await server.start()
    url = f"http://127.0.0.1:{server._server.sockets[0].getsockname()[1]}/"
    files = BrowserFiles(tmp_path / "files")
    profile = (
        Path(os.environ["AI_DEV_BROWSER_MANAGED_EXTENSION_PROFILE"])
        if transport == "extension"
        else tmp_path / "chrome"
    )
    if transport == "extension":
        identity = json.loads(Path("/opt/browser/extension/identity.json").read_text())
        await prepare_managed_extension_profile(
            str(profile), extension_id=identity["id"], extra_args=["--no-sandbox"]
        )
        await configure_managed_extension_file_access(
            str(profile),
            extension_id=identity["id"],
            enabled=True,
            extra_args=["--no-sandbox"],
        )
    files.configure_managed_profile(profile)
    options = (
        {"transport": "extension", "user_data_dir": str(profile)}
        if transport == "extension"
        else {"profile": str(profile)}
    )
    launched = await asyncio.to_thread(
        browser_start,
        headless=True,
        stealth=False,
        silent_stderr=True,
        extra_args=["--no-sandbox"] if sys.platform == "linux" else [],
        **options,
    )
    assert "error" not in launched, launched
    client = None
    session = None
    try:
        if transport == "extension":
            with pytest.raises(ControlError, match="profile_process_still_running"):
                await configure_managed_extension_file_access(
                    str(profile),
                    extension_id=identity["id"],
                    enabled=True,
                    extra_args=["--no-sandbox"],
                )
        client = await (
            connect_extension(session_id=launched["session_id"])
            if transport == "extension"
            else connect_browser(session_id=launched["session_id"])
        )
        await get_active_tab(client)
        async with aiohttp.ClientSession() as http:
            session = BrowserSession(client, http, files=files)
            initial_target = session.target_id
            target_epoch = session.control.target_epoch
            assert initial_target == launched["automation_target_id"]
            # Cross-site navigations replace managed Chrome's debugger target.
            # Each navigation must finish on its new document before the very
            # first read, without replaying a navigation or a user operation.
            for destination in [url, url.replace("127.0.0.1", "localhost"), url] * 2:
                navigated = await session.action(
                    "ai", 0, target_epoch, {"kind": "navigate", "url": destination}
                )
                assert navigated == {
                    "navigationRequested": True,
                    "targetEpoch": target_epoch + 1,
                }
                target_epoch = navigated["targetEpoch"]
                assert await session._page.js("!!document.querySelector('#upload')")
            original_event = session._page.on_event

            def on_event(method, params):
                if method == "Page.fileChooserOpened":
                    protocol_events.append(params)
                original_event(method, params)

            session._page.on_event = on_event
            await session.attach("files-view")
            frame = await session.frame("files-view", 0, target_epoch)
            (tmp_path / "files-before-input.jpg").write_bytes(
                base64.b64decode(frame["data"])
            )
            held = await session.take("user", 0, target_epoch)
            epoch = held["controlEpoch"]
            await session.action(
                "user",
                epoch,
                target_epoch,
                {"kind": "input", "input": {"kind": "click", "x": 100, "y": 45}},
            )
            chooser = await wait_for(
                lambda: asyncio.sleep(0, result=session.file_chooser()), bool
            )
            upload = files.receive("user review 文件.txt", payload)
            selection = {
                "kind": "upload-files",
                "chooserId": chooser["id"],
                "fileIds": [upload["id"]],
            }
            with pytest.raises(ControlError, match="held_by_user"):
                await session.action("ai", epoch, target_epoch, selection)
            other = BrowserFiles(tmp_path / "other-owner")
            foreign = other.receive("user review 文件.txt", b"foreign")
            with pytest.raises(ControlError, match="not_found"):
                await session.action(
                    "user",
                    epoch,
                    target_epoch,
                    {**selection, "fileIds": [foreign["id"]]},
                )
            with pytest.raises(ControlError, match="chooser_changed"):
                await session.action(
                    "user",
                    epoch,
                    target_epoch,
                    {**selection, "chooserId": uuid.uuid4().hex},
                )
            assert not receipts
            await session.action("user", epoch, target_epoch, selection)
            await wait_for(lambda: asyncio.sleep(0, result=receipts), bool)
            assert receipts == [
                {
                    "name": "user review 文件.txt",
                    "text": payload.decode(),
                    "trusted": True,
                    "cookie": "present",
                }
            ]
            with pytest.raises(ControlError, match="chooser_changed"):
                await session.action("user", epoch, target_epoch, selection)
            await session.action(
                "user",
                epoch,
                target_epoch,
                {"kind": "input", "input": {"kind": "click", "x": 100, "y": 115}},
            )
            completed = await wait_for(
                lambda: asyncio.to_thread(files.collect_downloads), bool
            )
            assert len(completed) == 1
            item = completed[0]
            assert item["name"] == filename and item["bytes"] == len(payload)
            assert item["sha256"] == hashlib.sha256(payload).hexdigest()
            assert files.path(item["id"], kind="download").read_bytes() == payload
            assert downloads == ["present"]
            assert session.target_id == initial_target
            resumed, observation = await session.give_back("user", epoch, target_epoch)
            assert (
                resumed["state"] == "ai"
                and observation["activeTargetId"] == initial_target
            )
            evidence = {
                "transport": transport,
                "sameBrowserTarget": initial_target,
                "upload": upload,
                "download": item,
                "trustedChange": True,
                "cookiePreserved": True,
                "aiWriteBlockedWhileHuman": True,
                "foreignFileRejected": True,
                "chooserReplayRejected": True,
            }
            (tmp_path / "browser-files-evidence.json").write_text(
                json.dumps(evidence, indent=2), encoding="utf-8"
            )
            # Retained metadata survives a worker's reconstruction.
            restored = BrowserFiles(tmp_path / "files")
            assert restored.path(upload["id"], kind="upload").read_bytes() == payload
            assert restored.path(item["id"], kind="download").read_bytes() == payload
    except BaseException as error:
        (tmp_path / "files-failure-diagnostics.json").write_text(
            json.dumps(
                {
                    "clicks": clicks,
                    "chooserEvents": protocol_events,
                    "receipts": receipts,
                    "downloadRequests": downloads,
                    "protocolError": getattr(error, "details", None),
                }
            ),
            encoding="utf-8",
        )
        raise
    finally:
        if session:
            await session.close()
        if client:
            await client.close()
        await asyncio.to_thread(browser_stop, session_id=launched["session_id"])
        await runner.cleanup()


async def test_private_worker_staging_native_selection_and_retained_download_after_close(
    tmp_path,
):
    """One real managed Worker, native selection, download, close and retained read."""
    payload = ("original private Worker file " + uuid.uuid4().hex).encode()
    filename = "receipt_" + uuid.uuid4().hex[:8] + ".txt"
    upload_name = "worker review 文件.txt"
    receipts, downloads, clicks = [], [], []

    async def page(_request):
        return web.Response(text=FILE_PAGE_HTML, content_type="text/html")

    async def receive(request):
        receipt = await request.json()
        receipt["cookie"] = request.cookies.get("file_login")
        receipts.append(receipt)
        return web.json_response({"received": True})

    async def clicked(request):
        clicks.append(await request.json())
        return web.json_response({"clicked": True})

    async def download(request):
        downloads.append(request.cookies.get("file_login"))
        return web.Response(
            body=payload,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    website = web.Application()
    website.add_routes(
        [
            web.get("/", page),
            web.post("/receipt", receive),
            web.post("/clicked", clicked),
            web.get("/download", download),
        ]
    )
    website_runner, url = await serve(website)
    root = tmp_path / "worker"
    worker = Worker(
        root,
        "host-file-fixture",
        "agent-file-fixture",
        display_mode="native",
        chrome_path=os.environ.get("AI_DEV_BROWSER_CHROME"),
        chrome_args=["--no-sandbox"] if sys.platform == "linux" else [],
        require_host_authorization=True,
    )
    binding = {
        "orgId": "file-fixture",
        "userId": "original-user",
        "sessionId": "original-files",
    }
    controller = "user-file-fixture"
    calls = []
    body_waiting, send_rest = asyncio.Event(), asyncio.Event()
    pending_upload = None

    async def authorization(request, original_binding, original_controller, action):
        assert original_binding == binding and original_controller == controller
        calls.append(action["kind"])
        checks = 0

        async def current():
            nonlocal checks
            checks += 1
            if action.get("name") == "interrupted.txt" and checks == 2:
                body_waiting.set()

        return current

    runner, origin = await serve(application(worker, host_authorization=authorization))
    try:
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer host-file-fixture"}
        ) as http:

            def epochs():
                return {
                    "controlEpoch": worker.control.epoch,
                    "targetEpoch": worker.control.target_epoch,
                }

            async def host(action):
                async with http.post(
                    origin + "/invoke",
                    json={
                        "binding": binding,
                        "controller": controller,
                        "action": action,
                    },
                ) as response:
                    result = await response.json()
                    assert response.status == 200, result
                    return result

            started = await host(
                {"kind": "start", "isHeadless": True, "transport": "cdp", **epochs()}
            )
            native_id = started["session"]["browserSessionId"]
            original_session, original_store = worker.session, worker.files
            assert original_session.files is original_store
            await host({"kind": "navigate", "url": url + "/", **epochs()})
            driver = await worker.session._connect_page()  # Read-only oracle.
            await host(
                {
                    "kind": "input",
                    "input": {"kind": "click", "x": 100, "y": 45},
                    **epochs(),
                }
            )
            chooser = await wait_for(
                lambda: asyncio.sleep(0, result=worker.session.file_chooser()), bool
            )
            state = (await host({"kind": "state"}))["session"]
            async with http.post(
                origin + "/files/receive",
                data=payload,
                headers=file_headers(binding, controller, state, name=upload_name),
            ) as response:
                uploaded = await response.json()
                assert response.status == 200, uploaded
            upload = uploaded["file"]
            assert (
                original_store.path(upload["id"], kind="upload").read_bytes() == payload
            )
            await host(
                {
                    "kind": "upload-files",
                    "chooserId": chooser["id"],
                    "fileIds": [upload["id"]],
                    **epochs(),
                }
            )
            await wait_for(lambda: asyncio.sleep(0, result=receipts), bool)
            assert receipts == [
                {
                    "name": upload_name,
                    "text": payload.decode(),
                    "trusted": True,
                    "cookie": "present",
                }
            ]
            assert clicks == [{"trusted": True}]
            await host(
                {
                    "kind": "input",
                    "input": {"kind": "click", "x": 100, "y": 115},
                    **epochs(),
                }
            )
            completed = await wait_for(
                lambda: asyncio.to_thread(original_store.collect_downloads), bool
            )
            assert len(completed) == 1 and downloads == ["present"]
            item = completed[0]
            assert item["name"] == filename and item["bytes"] == len(payload)
            assert item["sha256"] == hashlib.sha256(payload).hexdigest()
            assert worker.session is original_session and worker.files is original_store
            assert worker.browser["session_id"] == native_id
            image = await driver.call("Page.captureScreenshot", {"format": "png"})
            (tmp_path / "worker-files-after-native-selection.png").write_bytes(
                base64.b64decode(image["data"])
            )

            async def delayed_body():
                yield b"original partial upload"
                await send_rest.wait()
                yield b"remaining bytes"

            upload_paths = set(original_store.uploads.rglob("*"))
            previous_state = (await host({"kind": "state"}))["session"]
            pending_upload = asyncio.create_task(
                http.post(
                    origin + "/files/receive",
                    data=delayed_body(),
                    headers=file_headers(
                        binding, controller, previous_state, name="interrupted.txt"
                    ),
                )
            )
            await asyncio.wait_for(body_waiting.wait(), 5)
            stopped = await host({"kind": "stop", **epochs()})
            assert stopped["session"]["state"] == "stopped"
            assert worker.session is None and worker.browser is None
            refusal = await refuse_upload(
                http,
                origin,
                "host-file-fixture",
                binding,
                controller,
                stopped,
                root,
                "closed",
            )
            async with http.post(
                origin + "/files/read",
                headers=file_headers(
                    binding, controller, stopped["session"], file_id=item["id"]
                ),
            ) as response:
                assert response.status == 200 and await response.read() == payload
            assert (
                original_store.path(item["id"], kind="download").read_bytes() == payload
            )
            reopened = await host(
                {"kind": "start", "isHeadless": True, "transport": "cdp", **epochs()}
            )
            assert reopened["session"]["browserSessionId"] != native_id
            assert worker.session is not original_session
            send_rest.set()
            async with await asyncio.wait_for(pending_upload, 5) as response:
                assert response.status == 409
                assert await response.json() == {"error": "stale_browser_operation"}
            assert set(original_store.uploads.rglob("*")) == upload_paths
            assert calls.count("receive-file") == 3
            (tmp_path / "worker-file-context-evidence.json").write_text(
                json.dumps(
                    {
                        "nativeSessionId": native_id,
                        "managedUpload": upload,
                        "nativeDownload": item,
                        "trustedReceipt": receipts,
                        "sameOriginalSessionAndStore": True,
                        "closedUploadRefusal": refusal,
                        "retainedReadAfterNativeClose": True,
                        "interruptedUploadRefusedAfterReopen": True,
                        "replacementNativeSessionId": reopened["session"][
                            "browserSessionId"
                        ],
                        "hostAuthorizationCalls": calls,
                        "actualChromeWorkerAndTcp": True,
                        "hostPrincipalsAreFixtures": True,
                    },
                    indent=2,
                )
            )
    finally:
        send_rest.set()
        if pending_upload is not None and not pending_upload.done():
            pending_upload.cancel()
            await asyncio.gather(pending_upload, return_exceptions=True)
        await runner.cleanup()
        await website_runner.cleanup()
