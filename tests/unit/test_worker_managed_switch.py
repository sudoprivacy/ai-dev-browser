import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path.cwd() / "tests/unit"))
from test_worker_checked_replay_http import OPERATION, action, replay_fixture, running
from test_worker_host_authorization import CONTROLLER, request


SWITCH = "close-managed-for-switch"


def switch_request(worker, kind=SWITCH):
    return request(
        {
            "kind": kind,
            "controlEpoch": worker.control.epoch,
            "targetEpoch": worker.control.target_epoch,
        }
    )


class OriginalRecording:
    def __init__(self, phase):
        self.phase = phase
        self.interrupted = 0

    async def interrupt(self):
        self.interrupted += 1

    async def attach(self, target, page):
        pass


@pytest.mark.parametrize(
    "phase,code",
    [
        ("recording", "browser_recording_pending"),
        ("pending-save", "browser_recording_pending"),
        ("storage-unknown", "browser_recording_write_unconfirmed"),
    ],
)
async def test_managed_switch_preserves_unfinished_recording(tmp_path, phase, code):
    f = await replay_fixture(tmp_path)
    worker = f.worker
    before, session = worker.control.snapshot(), worker.session
    recording = session._recording = OriginalRecording(phase)
    async with running(f) as (client, origin):
        async with client.post(
            origin + "/invoke", json=switch_request(worker)
        ) as response:
            assert response.status == 409
            assert await response.json() == {"error": code}
        assert worker.control.snapshot() == before
        assert worker.session is session and session._recording is recording
        assert recording.interrupted == 0 and not f.effects


@pytest.mark.parametrize("kind", [SWITCH, "stop"])
async def test_managed_switch_and_explicit_stop_keep_distinct_intent(tmp_path, kind):
    f = await replay_fixture(tmp_path)
    worker = f.worker
    before, session = worker.control.snapshot(), worker.session
    recording = session._recording = OriginalRecording(
        "saved" if kind == SWITCH else "recording"
    )
    async with running(f) as (client, origin):
        async with client.post(
            origin + "/invoke", json=request({"kind": "state"})
        ) as response:
            assert response.status == 200
            state = await response.json()
        async with client.post(
            origin + "/invoke", json=switch_request(worker, kind)
        ) as response:
            result = await response.json()
            assert response.status == 200, result
        assert worker.session is None
        assert recording.interrupted == 1
        assert f.effects[0][0] == "page-close"
        assert worker.control.epoch == before["controlEpoch"] + 1
        assert worker.control.target_epoch == before["targetEpoch"] + 1
        if kind == SWITCH:
            assert state["session"]["capabilities"]["managedCloseForSwitch"] is True


@pytest.mark.parametrize("already_active", [True, False])
async def test_guarded_managed_close_leaves_original_replay_running(
    tmp_path, already_active
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    worker = f.worker
    before, session = worker.control.snapshot(), worker.session
    entered, resume = asyncio.Event(), asyncio.Event()
    original = worker._invoke

    async def held(controller, intent, **kwargs):
        if intent["kind"] == SWITCH and not already_active:
            assert controller == CONTROLLER
            entered.set()
            await resume.wait()
        return await original(controller, intent, **kwargs)

    worker._invoke = held
    async with running(f) as (client, origin):
        switch = None
        if not already_active:
            switch = asyncio.create_task(
                client.post(origin + "/invoke", json=switch_request(worker))
            )
            await asyncio.wait_for(entered.wait(), 3)
        pending = asyncio.create_task(client.post(origin + "/replay", json=action(f)))
        await asyncio.wait_for(f.effect_entered.wait(), 3)
        if switch is None:
            switch = asyncio.create_task(
                client.post(origin + "/invoke", json=switch_request(worker))
            )
        try:
            resume.set()
            async with await asyncio.wait_for(asyncio.shield(switch), 3) as response:
                status, result = response.status, await response.json()
            assert worker.session is session and worker.control.snapshot() == before
            assert not next(iter(worker.replays.runs.values())).stop_requested
        finally:
            f.effect_release.set()
        async with await pending as response:
            assert response.status == 200
            checked = await response.json()
        assert status == 409 and result == {"error": "browser_replay_in_progress"}
        assert checked["operationId"] == OPERATION and checked["status"] == "passed"
        assert f.op.submissions == len(f.effects) == 1
