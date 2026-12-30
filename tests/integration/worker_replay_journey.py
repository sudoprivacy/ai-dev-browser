"""Actual Chrome/Worker replay; original admission, current grants and writer are fixtures."""

import asyncio
import base64
import copy
import json
import os

from ai_dev_browser.record.replay import CheckedReplay
from ai_dev_browser.remote.worker_replay import HostCheckedReplay


class WorkerReplayJourney:
    def __init__(self, worker, directory, binding, controller, website):
        self.worker, self.directory = worker, directory
        self.binding, self.controller, self.website = binding, controller, website
        self.operation_id = "original-worker-replay"
        self.session = self.runner = None
        self.submissions = self.writes = 0
        self.accepted, self.release = asyncio.Event(), asyncio.Event()
        self.held = False
        self.report_path = directory / "original-replay-report.json"
        self.observation = None

    async def resolve(self, request, session, binding, controller, action):
        assert binding == self.binding and controller == self.controller
        if action["operationId"] != self.operation_id or self.runner is None:
            raise PermissionError("fixture original operation was not admitted")
        assert session is self.session
        if self.worker.session is None:
            return HostCheckedReplay(None, None, self.status, self.report)
        return HostCheckedReplay(self.runner, self.run, self.status, self.report)

    async def current_step(self):
        assert self.worker.binding == self.binding
        assert self.worker.session is self.session
        assert self.worker.control.controller == self.controller

    async def authorize_step(self, recording, step, target, frame):
        assert recording == "original-recording" and target == self.session.target_id
        if frame is not None:
            assert frame["origin"] == self.website
        if step["kind"] == "verify" and frame is not None and not self.held:
            self.held = True
            page = await self.session._connect_page()
            actual = await page.js(
                "({value:document.querySelector('#query').value,"
                "events:window.workerReplayEvents.slice()})"
            )
            assert actual["value"] == "original replayed value"
            assert actual["events"] and all(actual["events"])
            self.effect_events = actual["events"]
            self.accepted.set()
            await self.release.wait()
        return self.current_step

    async def run(self, *, current):
        self.submissions += 1
        try:
            await self.runner.run(
                self.document,
                {"query": "original replayed value"},
                before_run=current,
                before_result=current,
            )
        finally:
            original = self.runner.status()

            def persist():
                with self.report_path.open("xb") as file:
                    file.write(json.dumps(original, sort_keys=True).encode())
                    file.flush()
                    os.fsync(file.fileno())

            await asyncio.to_thread(persist)
            self.writes += 1
        return await self.report(current=current)

    async def status(self, *, current):
        await current()
        return {
            **self.runner.status(),
            "storageStatus": "saved" if self.writes == 1 else "pending",
        }

    async def report(self, *, current):
        await current()
        original = json.loads(self.report_path.read_bytes())
        await current()
        return {**original, "storageStatus": "saved"}

    async def post(self, http, origin, kind="replay-run", *, status=200):
        action = {"kind": kind, "operationId": self.operation_id}
        if kind == "replay-run":
            action.update(
                controlEpoch=self.worker.control.epoch,
                targetEpoch=self.worker.control.target_epoch,
            )
        async with http.post(
            origin + "/replay",
            json={
                "binding": self.binding,
                "controller": self.controller,
                "action": action,
            },
        ) as response:
            value = await response.json()
            assert response.status == status, value
            return value

    async def switch(self, http, origin, kind, *, status=200, **fields):
        action = {
            "kind": kind,
            "controlEpoch": self.worker.control.epoch,
            "targetEpoch": self.worker.control.target_epoch,
            **fields,
        }
        async with http.post(
            origin + "/invoke",
            json={
                "binding": self.binding,
                "controller": self.controller,
                "action": action,
            },
        ) as response:
            value = await response.json()
            self.switches.append(
                {"kind": kind, "status": response.status, "error": value.get("error")}
            )
            assert response.status == status, value
            if status == 409:
                assert value == {"error": "browser_replay_in_progress"}
            return value

    async def exercise(self, http, origin):
        self.session = self.worker.session
        self.switches = []
        await self.switch(http, origin, "attach", viewerId="replay-original-view")
        self.switches = []
        snapshot = self.worker.control.snapshot()
        browser = self.worker.browser
        personal = copy.deepcopy(self.worker.personal_reference)
        dispatched = {kind: asyncio.Event() for kind in ("attach", "detach")}
        original_invoke = self.worker._invoke

        async def observe_invoke(controller, action, **kwargs):
            if action.get("viewerId") in {"replay-second-view", "replay-original-view"}:
                if action["kind"] in dispatched:
                    dispatched[action["kind"]].set()
            return await original_invoke(controller, action, **kwargs)

        self.worker._invoke = observe_invoke
        page = await self.session._connect_page()
        await page.js(
            "window.workerReplayEvents=[];document.querySelector('#query')"
            ".addEventListener('input',e=>window.workerReplayEvents.push(e.isTrusted))"
        )
        self.document = {
            "schemaVersion": "1.0",
            "recordingId": "original-recording",
            "inputs": [{"name": "query", "required": True}],
            "steps": [
                {
                    "id": "original-fill",
                    "kind": "fill",
                    "value": "{{query}}",
                    "target": {
                        "targetId": "original-recorded-target",
                        "id": "query",
                        "role": "textbox",
                    },
                }
            ],
            "verification": [
                {
                    "type": "input_value_equals",
                    "selector": "#query",
                    "value": "{{query}}",
                }
            ],
        }
        self.runner = CheckedReplay(
            self.session,
            self.operation_id,
            actor=self.controller,
            control_epoch=self.worker.control.epoch,
            target_epoch=self.worker.control.target_epoch,
            target_bindings={"original-recorded-target": self.session.target_id},
            authorize_step=self.authorize_step,
        )
        replay = asyncio.create_task(self.post(http, origin))
        view_requests = []
        try:
            await asyncio.wait_for(self.accepted.wait(), 5)
            assert self.worker.replays.active() and self.submissions == 1
            assert not self.report_path.exists()
            for kind, viewer in (
                ("attach", "replay-second-view"),
                ("detach", "replay-original-view"),
            ):
                view_requests.append(
                    asyncio.create_task(
                        self.switch(http, origin, kind, viewerId=viewer)
                    )
                )
                await asyncio.wait_for(dispatched[kind].wait(), 3)
                run = next(iter(self.worker.replays.runs.values()))
                assert not run.stop_requested, (
                    "viewer cancelled accepted original replay"
                )
            for kind in (
                "connect-existing-extension",
                "disconnect-existing-extension",
                "close-managed-for-switch",
            ):
                await asyncio.wait_for(
                    self.switch(
                        http,
                        origin,
                        kind,
                        status=409,
                        **(
                            (personal or {"sessionId": "unused", "profileId": "unused"})
                            if kind != "close-managed-for-switch"
                            else {}
                        ),
                    ),
                    3,
                )
                assert self.worker.replays.active() and not run.stop_requested
                assert (
                    self.worker.session is self.session
                    and self.worker.browser is browser
                )
                assert self.worker.control.snapshot() == snapshot
                assert self.worker.personal_reference == personal
                assert self.submissions == 1 and self.writes == 0
        finally:
            (self.directory / "worker-replay-live-switch-attempt.json").write_text(
                json.dumps(
                    {
                        "operationId": self.operation_id,
                        "switches": self.switches,
                        "runner": self.runner.status(),
                        "submissions": self.submissions,
                        "actualReportWrites": self.writes,
                        "acceptedNativeInputEvents": getattr(self, "effect_events", []),
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            self.release.set()
            results = await asyncio.wait_for(
                asyncio.gather(replay, *view_requests, return_exceptions=True), 10
            )
            self.worker._invoke = original_invoke
        assert not any(isinstance(value, BaseException) for value in results), results
        self.result = results[0]
        assert self.result["operationId"] == self.operation_id
        assert (
            self.result["status"] == "passed"
            and self.result["storageStatus"] == "saved"
        )
        assert self.submissions == self.writes == 1
        assert self.worker.control.snapshot() == snapshot
        assert self.worker.session is self.session and self.worker.browser is browser
        assert self.worker.personal_reference == personal
        assert self.controller + ":replay-second-view" in self.session._viewers
        assert self.controller + ":replay-original-view" not in self.session._viewers
        screenshot = await page.call("Page.captureScreenshot", {"format": "png"})
        (self.directory / "original-replay-after-view-switch.png").write_bytes(
            base64.b64decode(screenshot["data"])
        )
        duplicate = await self.post(http, origin, status=409)
        assert duplicate == {"error": "browser_replay_already_submitted"}
        assert await self.post(http, origin, "replay-report") == self.result
        assert await page.js("window.workerReplayEvents") == self.effect_events
        assert self.submissions == self.writes == 1
        self.observation = {
            "operationId": self.operation_id,
            "status": self.result["status"],
            "originalOperationSubmissions": self.submissions,
            "actualReportWrites": self.writes,
            "actualTrustedInputEvents": len(self.effect_events),
            "originalDuplicateRefusedWithoutInputReplay": True,
            "storedReadAfterStop": False,
            "actualChromeWorkerTcpAndOriginalCheckedReplay": True,
            "hostAdmissionGrantAndReportStoreAreFixtures": True,
            "viewSwitches": self.switches,
            "viewAndPersonalSwitchesKeepOriginalSessionEpochsAndReplay": True,
        }

    async def after_stop(self, http, origin):
        assert self.worker.session is None
        assert await self.post(http, origin, "replay-report") == self.result
        assert self.submissions == self.writes == 1
        self.observation["storedReadAfterStop"] = True
        (self.directory / "worker-replay-switch-observation.json").write_text(
            json.dumps(self.observation, indent=2) + "\n", encoding="utf-8"
        )
