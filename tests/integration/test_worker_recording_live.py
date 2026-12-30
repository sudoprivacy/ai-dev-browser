"""Real original Worker HTTP/session/Chrome; host authority/writer are fixtures."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import aiohttp
from aiohttp import web
import pytest
import psutil

from ai_dev_browser.core import _session, js_evaluate
from ai_dev_browser.remote.worker import Worker, application
from tests.integration.personal_recording_disconnect import (
    disconnect_snapshot,
    record_disconnect_observation,
    require_checkpointed_input,
    require_recording_disconnect_refused,
)
from tests.integration.worker_recording_diagnostics import transport_diagnostics
from tests.integration.worker_replay_journey import WorkerReplayJourney
from tests.integration.managed_switch_observation import (
    record_switch,
    require_switch_refused,
)


async def serve(app):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


async def worker_recording_journey(
    tmp_path, monkeypatch, *, extension=False, stop_active=False
):
    async def form(request):
        return web.Response(
            text='<!doctype html><meta charset="utf-8"><title>Original recorder</title><label>Query<input id="query" name="query" style="width:200px;height:36px"></label>',
            content_type="text/html",
        )

    site = web.Application()
    site.router.add_get("/form", form)
    site_runner, website = await serve(site)
    parent = os.environ.get("AI_DEV_BROWSER_CAPTURE_PRIVATE_ROOT")
    if parent:
        Path(parent).mkdir(parents=True, exist_ok=True)
    source_entered, source_release = asyncio.Event(), asyncio.Event()
    sink_entered, sink_release = asyncio.Event(), asyncio.Event()
    uncertain_entered, uncertain_release = asyncio.Event(), asyncio.Event()
    calls = []
    event_calls = {}
    frame_count = 0
    binding = {
        "orgId": "fixture-org",
        "userId": "fixture-human",
        "sessionId": "original-browser-only",
    }
    controller = "user-fixture"
    checks = []
    with tempfile.TemporaryDirectory(
        prefix="adb-worker-record-private-", dir=parent
    ) as private:
        private = Path(private)
        monkeypatch.setattr(_session, "_DIR", private / "native-sessions")
        worker = Worker(
            private / "profile",
            "host-fixture",
            "agent-fixture",
            display_mode="native",
            chrome_path=os.environ.get("AI_DEV_BROWSER_CHROME"),
            chrome_args=["--no-sandbox"] if sys.platform == "linux" else [],
            require_host_authorization=True,
            existing_extension_root=private / "personal-leases" if extension else None,
        )

        async def authority(request, original_binding, actor, action):
            nonlocal frame_count
            assert original_binding == binding and actor == controller
            if action["kind"] == "record-frame":
                assert (
                    action["targetId"]
                    and action["frameId"]
                    and action["contextUniqueId"]
                )
                assert action["origin"] in {website, "", "://"}
                frame_count += 1
                if frame_count == 3:
                    source_entered.set()
                    await source_release.wait()

            async def current():
                if worker.binding is None:
                    assert worker.session is None and worker.browser is None
                else:
                    assert worker.binding == binding

            return current

        async def sink(request, original_binding, actor, payload):
            assert original_binding == binding and actor == controller
            assert payload["recordingId"] in {
                "original-recording",
                "uncertain-recording",
            }
            calls.append(payload["recordingId"])
            if payload["recordingId"] == "original-recording":
                sink_entered.set()
                await sink_release.wait()
            elif not extension:
                uncertain_entered.set()
                await uncertain_release.wait()

            def write():
                path = private / (payload["recordingId"] + ".json")
                with path.open("xb") as output:
                    output.write(
                        json.dumps(
                            payload,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        ).encode()
                    )
                    output.flush()
                    os.fsync(output.fileno())

            await asyncio.to_thread(write)
            if payload["recordingId"] == "uncertain-recording":
                raise ConnectionError(
                    "fixture persistence reply lost after actual fsync"
                )

        async def reconcile(request, original_binding, actor, payload, digest):
            assert original_binding == binding and actor == controller
            data = await asyncio.to_thread(
                (private / (payload["recordingId"] + ".json")).read_bytes
            )
            assert hashlib.sha256(data).hexdigest() == digest
            assert json.loads(data) == payload

        async def checkpoint(request, original_binding, actor, identity, event):
            assert original_binding == binding and actor == controller
            assert identity in {"original-recording", "uncertain-recording"}
            events = event_calls.setdefault(identity, [])
            assert event["seq"] == len(events) + 1

            def append():
                with (private / (identity + ".events.jsonl")).open("ab") as output:
                    output.write(
                        (json.dumps(event, ensure_ascii=False) + "\n").encode()
                    )
                    output.flush()
                    os.fsync(output.fileno())

            await asyncio.to_thread(append)
            events.append(event)

        replay_journey = WorkerReplayJourney(
            worker, tmp_path, binding, controller, website
        )
        sdk_app = application(
            worker,
            host_authorization=authority,
            recording_sink=sink,
            recording_reconcile=reconcile,
            recording_event_sink=checkpoint,
            replay_operations=replay_journey.resolve,
        )
        sdk_app.middlewares.append(
            transport_diagnostics(worker, tmp_path / "worker-transport-failure.json")
        )
        sdk_runner, origin = await serve(sdk_app)
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer host-fixture"},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as http:

            async def invoke(action, status=200):
                action = {
                    **(
                        {
                            "controlEpoch": worker.control.epoch,
                            "targetEpoch": worker.control.target_epoch,
                        }
                        if action["kind"]
                        not in {
                            "start",
                            "state",
                            "inspect-existing-extension",
                            "connect-existing-extension",
                        }
                        else {}
                    ),
                    **action,
                }
                disconnect_before = (
                    disconnect_snapshot(worker)
                    if extension and action["kind"] == "disconnect-existing-extension"
                    else None
                )
                async with http.post(
                    origin + "/invoke",
                    json={
                        "binding": binding,
                        "controller": controller,
                        "action": action,
                    },
                ) as response:
                    data = await response.json()
                    if disconnect_before is not None:
                        record_disconnect_observation(
                            tmp_path,
                            private,
                            worker,
                            disconnect_before,
                            response.status,
                            calls,
                        )
                    assert response.status == status, data.get("error")
                    return data

            async def input_value(value):
                page = await worker.session._connect_page()
                point = await page.js(
                    '(()=>{const r=document.querySelector("#query").getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()'
                )
                await invoke({"kind": "input", "input": {"kind": "click", **point}})
                await invoke(
                    {"kind": "input", "input": {"kind": "text", "text": value}}
                )

            try:
                if extension:
                    selected = (await invoke({"kind": "inspect-existing-extension"}))[
                        "existingExtension"
                    ]
                    await invoke({"kind": "connect-existing-extension", **selected})
                    assert worker.session.files is None
                    state = (await invoke({"kind": "state"}))["session"]
                    assert state["capabilities"]["fileTransfer"] is False
                else:
                    initial = await invoke(
                        {"kind": "start", "isHeadless": True, "transport": "cdp"}
                    )
                original_browser = worker.browser
                async with http.get(origin + "/binding") as response:
                    discovery = await response.json()
                    assert response.status == 200 and discovery["binding"] == binding
                    assert discovery["browserRunning"] is True
                    assert discovery["hostProtocols"]["recordingCapture"] is True
                values = (
                    ["same recorded value"] * 2
                    if extension
                    else ["first original tab", "second original tab"]
                )
                await invoke({"kind": "navigate", "url": website + "/form"})
                personal_cookie = hashlib.sha256(str(private).encode()).hexdigest()[:16]
                if extension:
                    page = await worker.session._connect_page()
                    seeded = await page.js(
                        f"document.cookie='personal_recording_cookie={personal_cookie}; Path=/';document.cookie"
                    )
                    assert "personal_recording_cookie=" + personal_cookie in seeded
                first_target = worker.session.target_id
                await invoke(
                    {"kind": "record-start", "recordingId": "original-recording"}
                )
                await input_value(values[0])
                if stop_active:
                    assert not extension
                    await require_checkpointed_input(
                        private / "original-recording.events.jsonl", values[0]
                    )
                    before_stop = disconnect_snapshot(worker)
                    sink_release.set()
                    await invoke({"kind": "stop"})
                    terminal = json.loads(
                        (private / "original-recording.json").read_bytes()
                    )
                    assert terminal["recordingId"] == "original-recording"
                    assert (
                        terminal["status"] == "failed"
                        and terminal["error"] == "browser_recording_interrupted"
                    )
                    assert terminal["draft"] is None and terminal["snapshot"] is None
                    assert calls == ["original-recording"]
                    assert worker.session is None and worker.browser is None
                    (tmp_path / "explicit-stop-active-recording.json").write_text(
                        json.dumps(
                            {
                                "before": before_stop,
                                "terminal": terminal,
                                "writerCalls": calls,
                                "nativeClosed": True,
                                "ordinaryStopIntentPreserved": True,
                                "actualWorkerHttpAndChrome": True,
                                "hostAuthorityAndWriterAreFixtures": True,
                            },
                            indent=2,
                        )
                        + "\n"
                    )
                    return
                if not extension:
                    await require_checkpointed_input(
                        private / "original-recording.events.jsonl", values[0]
                    )
                    await require_switch_refused(
                        invoke, worker, tmp_path, calls, "browser_recording_pending"
                    )
                    assert (
                        initial["session"]["capabilities"]["managedCloseForSwitch"]
                        is True
                    )
                await invoke({"kind": "new-tab"})
                second_target = worker.session.target_id
                assert first_target != second_target
                await invoke({"kind": "navigate", "url": website + "/form"})
                await asyncio.wait_for(source_entered.wait(), 10)
                pending = asyncio.create_task(input_value(values[1]))
                await asyncio.sleep(0.05)
                assert not pending.done()
                source_release.set()
                await pending
                if extension:
                    await require_checkpointed_input(
                        private / "original-recording.events.jsonl", values[1]
                    )
                    # Let the original writer expose the old implicit interruption
                    # in a red run; a correct refusal must never enter that writer.
                    sink_release.set()
                    try:
                        await require_recording_disconnect_refused(
                            invoke, worker, "browser_recording_pending"
                        )
                        assert calls == [] and not sink_entered.is_set()
                    finally:
                        sink_release.clear()
                checks.extend(
                    [
                        "existing Worker starts original SDK Chrome without another recording browser",
                        "same recording follows actual selected tab and native document",
                        "SDK input waits for new document recording admission",
                    ]
                )
                stopped = asyncio.create_task(
                    invoke(
                        {
                            "kind": "record-stop",
                            "recordingId": "original-recording",
                            "name": "Original chosen workflow",
                        }
                    )
                )
                await asyncio.wait_for(sink_entered.wait(), 10)
                assert (
                    not stopped.done()
                    and not (private / "original-recording.json").exists()
                )
                checkpointed = [
                    json.loads(line)
                    for line in (private / "original-recording.events.jsonl")
                    .read_text(encoding="utf-8")
                    .splitlines()
                ]
                assert checkpointed == event_calls["original-recording"]
                assert any(event.get("value") == values[1] for event in checkpointed)
                sink_release.set()
                reply = await stopped
                assert reply["recording"]["storageStatus"] == "saved"
                saved = json.loads((private / "original-recording.json").read_bytes())
                assert "name: original-chosen-workflow" in saved["draft"]["skillDraft"]
                events = saved["snapshot"]["events"]
                assert events == checkpointed
                assert any(
                    e.get("value") == values[0] and e["targetId"] == first_target
                    for e in events
                )
                assert any(
                    e.get("value") == values[1] and e["targetId"] == second_target
                    for e in events
                )
                assert len(saved["sources"]) >= 3 and saved["draft"]
                steps = saved["draft"]["steps"]["steps"]
                tabs = [step for step in steps if step["kind"] == "new_tab"]
                assert len(tabs) == 1 and tabs[0]["target"]["targetId"] == second_target
                assert [
                    step["target"]["targetId"]
                    for step in steps
                    if step["kind"] == "fill"
                ] == [first_target, second_target]
                checks.append(
                    "last values on both targets durably stored before Stop result"
                )
                await invoke(
                    {
                        "kind": "record-stop",
                        "recordingId": "original-recording",
                        "generateSteps": False,
                        "name": "Must not replace original",
                    }
                )
                assert (
                    calls == ["original-recording"]
                    and worker.browser is original_browser
                )
                assert (
                    worker.control.controller == controller
                    and worker.control.state == "human"
                )
                checks.append(
                    "repeated Stop reads original result, browser and human lease retained"
                )
                await invoke(
                    {"kind": "record-start", "recordingId": "uncertain-recording"}
                )
                await input_value("uncertain final value")
                observed_value = await worker.session._page.js(
                    "document.querySelector('#query').value"
                )
                assert "uncertain final value" in observed_value
                unknown_request = asyncio.create_task(
                    invoke(
                        {
                            "kind": "record-stop",
                            "recordingId": "uncertain-recording",
                            "generateSteps": False,
                        },
                        status=409,
                    )
                )
                switch_pending = None
                if not extension:
                    await asyncio.wait_for(uncertain_entered.wait(), 10)
                    pending_snapshot = disconnect_snapshot(worker)
                    assert pending_snapshot["phase"] == "pending-save"
                    close_entered = asyncio.Event()
                    original_lifecycle = worker.lifecycle_action

                    async def observed_lifecycle(actor, action, **options):
                        if action["kind"] == "close-managed-for-switch":
                            close_entered.set()
                        return await original_lifecycle(actor, action, **options)

                    worker.lifecycle_action = observed_lifecycle
                    switch_pending = asyncio.create_task(
                        invoke({"kind": "close-managed-for-switch"}, status=409)
                    )
                    await asyncio.wait_for(close_entered.wait(), 3)
                    assert not switch_pending.done()
                    assert disconnect_snapshot(worker) == pending_snapshot
                    uncertain_release.set()
                unknown = await unknown_request
                if switch_pending is not None:
                    guarded = await asyncio.wait_for(switch_pending, 3)
                    worker.lifecycle_action = original_lifecycle
                    assert guarded == {"error": "browser_recording_write_unconfirmed"}
                    assert worker.control.snapshot() == pending_snapshot["control"]
                    assert (
                        worker.browser is original_browser
                        and worker.session is not None
                    )
                    record_switch(
                        tmp_path,
                        worker,
                        pending_snapshot,
                        guarded,
                        calls,
                        waitedForOriginalSave=True,
                        noCloseWhilePending=True,
                    )
                assert unknown["error"] == "browser_recording_write_unconfirmed"
                assert (private / "uncertain-recording.json").exists()
                if extension:
                    await require_recording_disconnect_refused(
                        invoke, worker, "browser_recording_write_unconfirmed"
                    )
                    assert calls == ["original-recording", "uncertain-recording"]
                else:
                    await require_switch_refused(
                        invoke,
                        worker,
                        tmp_path,
                        calls,
                        "browser_recording_write_unconfirmed",
                    )
                recovered = await invoke(
                    {"kind": "record-stop", "recordingId": "uncertain-recording"}
                )
                assert recovered["recording"]["storageStatus"] == "saved"
                assert recovered["recording"]["hasDraft"] is False
                capture_only = json.loads(
                    (private / "uncertain-recording.json").read_bytes()
                )
                assert capture_only["draft"] is None
                assert (
                    capture_only["draftError"]
                    == "browser_recording_draft_not_requested"
                )
                assert any(
                    event.get("value") == observed_value
                    for event in capture_only["snapshot"]["events"]
                )
                assert calls == ["original-recording", "uncertain-recording"]
                checks.append(
                    "actual committed-then-lost save reconciled by read/digest without second persistence"
                )
                assert (
                    worker.browser is original_browser
                    and worker.session.target_id == second_target
                )
                if extension:
                    assert worker.session.files is None
                await replay_journey.exercise(http, origin)
                if extension:
                    await invoke({"kind": "disconnect-existing-extension"})
                else:
                    saved_snapshot = disconnect_snapshot(worker)
                    closed = await invoke({"kind": "close-managed-for-switch"})
                    assert closed["session"]["state"] == "stopped"
                    assert (
                        closed["session"]["capabilities"]["managedCloseForSwitch"]
                        is True
                    )
                    record_switch(
                        tmp_path,
                        worker,
                        saved_snapshot,
                        closed,
                        calls,
                        safelyClosedSavedRecording=True,
                    )
                assert worker.session is None and worker.browser is None
                await replay_journey.after_stop(http, origin)
                checks.append(
                    "original managed lifecycle closes only after retained terminal outcome"
                )
                safe = {
                    "checks": checks,
                    "storedRecordings": 2,
                    "persistenceCalls": len(calls),
                    "firstTerminalSha256": hashlib.sha256(
                        (private / "original-recording.json").read_bytes()
                    ).hexdigest(),
                    "actualWorkerHttpChromeAndFsync": True,
                    "transport": "extension" if extension else "cdp",
                    "equalValuesAcrossDistinctNativeTargets": extension,
                    "personalFileTransferUnavailable": extension,
                    "personalCookie": personal_cookie if extension else None,
                    "activeAndUnknownRecordingDisconnectRefused": extension,
                    "syntheticHostGrantAndWriterCallbacks": True,
                    "mossworkStoreCanonicalProviderNativeJoinsOrProduction": False,
                }
                (tmp_path / "worker-recording-observation.json").write_text(
                    json.dumps(safe, indent=2) + "\n", encoding="utf-8"
                )
            finally:
                source_release.set()
                sink_release.set()
                uncertain_release.set()
                await sdk_runner.cleanup()
                await site_runner.cleanup()


async def test_existing_worker_records_tab_switch_and_durable_terminal_once(
    tmp_path, monkeypatch
):
    await worker_recording_journey(tmp_path, monkeypatch)


async def test_explicit_worker_stop_still_interrupts_original_active_recording(
    tmp_path, monkeypatch
):
    await worker_recording_journey(tmp_path, monkeypatch, stop_active=True)


async def extension_recording_child(tmp_path):
    with pytest.MonkeyPatch.context() as patch:
        await worker_recording_journey(tmp_path, patch, extension=True)


async def test_existing_extension_worker_records_distinct_tabs_and_durable_terminal_once(
    live_extension, tmp_path
):
    env = {
        **os.environ,
        "AI_DEV_BROWSER_EXTENSION_BRIDGE_PORT": str(live_extension.port),
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio,sys;from pathlib import Path;"
        "from tests.integration.test_worker_recording_live import extension_recording_child;"
        "asyncio.run(extension_recording_child(Path(sys.argv[1])))",
        str(tmp_path),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 90)
        (tmp_path / "recording-worker-child.log").write_bytes(output)
        assert process.returncode == 0, output.decode("utf-8", errors="replace")
        evidence = json.loads(
            (tmp_path / "worker-recording-observation.json").read_text(encoding="utf-8")
        )
        assert (
            evidence["transport"] == "extension" and evidence["persistenceCalls"] == 2
        )
        assert evidence["equalValuesAcrossDistinctNativeTargets"]
        assert evidence["personalFileTransferUnavailable"]
        assert evidence["activeAndUnknownRecordingDisconnectRefused"]
        assert psutil.pid_exists(live_extension.chrome_pid)
        retained = await live_extension.call(js_evaluate, expression="document.cookie")
        assert (
            "personal_recording_cookie=" + evidence["personalCookie"]
            in retained["result"]
        )
    finally:
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), 10)
