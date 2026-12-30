"""Real private Worker TCP; browser/grants/recording CDP remain explicit fixtures."""

import asyncio
from types import SimpleNamespace

import pytest

from test_worker_checked_replay_http import (
    OPERATION,
    action,
    post,
    replay_fixture,
    running,
)
from test_worker_host_authorization import CONTROLLER, request, serving
from test_worker_managed_switch import OriginalRecording, switch_request


@pytest.mark.parametrize(
    "phase,code",
    [
        ("recording", "browser_recording_pending"),
        ("pending-save", "browser_recording_pending"),
        ("storage-unknown", "browser_recording_write_unconfirmed"),
    ],
)
async def test_switch_checks_the_recording_that_begins_while_waiting_for_control(
    tmp_path, phase, code
):
    f = await replay_fixture(tmp_path)
    worker, session = f.worker, f.worker.session
    original = worker.control.snapshot()
    entered = asyncio.Event()
    original_run = worker.control.run

    async def queued(*args, **kwargs):
        entered.set()
        return await original_run(*args, **kwargs)

    worker.control.run = queued
    async with running(f) as (http, origin):
        async with worker.control._operations:
            closing = asyncio.create_task(
                http.post(origin + "/invoke", json=switch_request(worker))
            )
            await asyncio.wait_for(entered.wait(), 3)
            recording = session._recording = OriginalRecording(phase)
        async with await asyncio.wait_for(closing, 3) as response:
            assert response.status == 409
            assert await response.json() == {"error": code}
        assert worker.session is session and session._recording is recording
        assert worker.control.snapshot() == original and not f.effects
        assert recording.interrupted == 0


@pytest.mark.parametrize("change", ["grant", "epoch", "controller"])
async def test_switch_rechecks_original_grant_and_epochs_after_control_wait(
    tmp_path, change
):
    f = await replay_fixture(tmp_path)
    worker, session = f.worker, f.worker.session
    entered = asyncio.Event()
    original_run = worker.control.run

    async def queued(*args, **kwargs):
        entered.set()
        return await original_run(*args, **kwargs)

    worker.control.run = queued
    async with running(f) as (http, origin):
        async with worker.control._operations:
            closing = asyncio.create_task(
                http.post(origin + "/invoke", json=switch_request(worker))
            )
            await asyncio.wait_for(entered.wait(), 3)
            if change == "grant":
                f.access.allowed = False
            elif change == "epoch":
                worker.control.target_epoch += 1
            else:
                worker.control.controller = "user-other"
            changed = worker.control.snapshot()
        async with await asyncio.wait_for(closing, 3) as response:
            assert response.status == 409
            assert await response.json() == {
                "error": {
                    "grant": "browser_authorization_denied",
                    "epoch": "stale_browser_operation",
                    "controller": "browser_control_not_owned",
                }[change]
            }
        assert worker.session is session and not f.effects
        assert worker.control.snapshot() == changed


async def test_stop_authority_does_not_authorize_the_new_switch_intent(tmp_path):
    f = await replay_fixture(tmp_path)
    session = f.worker.session
    observed = []

    async def exact_intent(request_, binding, controller, intent):
        observed.append(intent.copy())
        if intent["kind"] == "close-managed-for-switch":
            raise PermissionError("fixture stop grant is not a switch-close grant")
        return f.access.check

    async with serving(f.worker, host_authorization=exact_intent) as (http, origin):
        async with http.post(
            origin + "/invoke", json=request({"kind": "state"})
        ) as response:
            assert response.status == 200
            assert (await response.json())["session"]["capabilities"][
                "managedCloseForSwitch"
            ] is True
        intent = switch_request(f.worker)
        async with http.post(origin + "/invoke", json=intent) as response:
            assert response.status == 409
            assert await response.json() == {"error": "browser_authorization_denied"}
        assert f.worker.session is session and not f.effects
        assert observed[-1] == intent["action"]
        assert set(observed[-1]) == {"kind", "controlEpoch", "targetEpoch"}
        async with http.post(
            origin + "/invoke", json=switch_request(f.worker, "stop")
        ) as response:
            assert response.status == 200
        assert f.worker.session is None


@pytest.mark.parametrize("token", ["agent-fixture", "wrong"])
async def test_managed_switch_still_requires_the_original_host_credential(
    tmp_path, token
):
    f = await replay_fixture(tmp_path)
    before, session = f.worker.control.snapshot(), f.worker.session
    async with running(f) as (http, origin):
        async with http.post(
            origin + "/invoke",
            json=switch_request(f.worker),
            headers={"Authorization": "Bearer " + token},
        ) as response:
            assert response.status == 403
        assert not f.access.observed and not f.effects
        assert f.worker.session is session and f.worker.control.snapshot() == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("controlEpoch", None),
        ("targetEpoch", None),
        ("controlEpoch", True),
        ("targetEpoch", -1),
    ],
)
async def test_switch_refuses_missing_or_malformed_original_epoch_pair(
    tmp_path, field, value
):
    f = await replay_fixture(tmp_path)
    original, session = f.worker.control.snapshot(), f.worker.session
    intent = switch_request(f.worker)
    if value is None:
        intent["action"].pop(field)
    else:
        intent["action"][field] = value
    async with running(f) as (http, origin):
        async with http.post(origin + "/invoke", json=intent) as response:
            assert response.status == 409
        assert f.worker.control.snapshot() == original
        assert f.worker.session is session and not f.effects


async def test_switch_does_not_cancel_a_resolving_original_replay(tmp_path):
    f = await replay_fixture(tmp_path)
    f.state["resolve_hold"] = True
    original, session = f.worker.control.snapshot(), f.worker.session
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await asyncio.wait_for(f.entered.wait(), 3)
        try:
            async with await asyncio.wait_for(
                http.post(origin + "/invoke", json=switch_request(f.worker)), 3
            ) as response:
                assert response.status == 409
                assert await response.json() == {"error": "browser_replay_in_progress"}
            assert (
                f.worker.session is session and f.worker.control.snapshot() == original
            )
            assert f.op.submissions == 0 and not f.effects
        finally:
            f.released.set()
        async with await pending as response:
            assert response.status == 200
            assert (await response.json())["operationId"] == OPERATION
        assert f.op.submissions == 1 and len(f.effects) == 1


async def test_explicit_stop_still_drains_accepted_replay_before_closing(tmp_path):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    original_session = f.worker.session
    entered = asyncio.Event()
    original_drain = f.worker.replays.drain

    async def draining():
        entered.set()
        return await original_drain()

    f.worker.replays.drain = draining
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await asyncio.wait_for(f.effect_entered.wait(), 3)
        stopping = asyncio.create_task(
            http.post(origin + "/invoke", json=switch_request(f.worker, "stop"))
        )
        await asyncio.wait_for(entered.wait(), 3)
        assert not stopping.done() and f.worker.session is original_session
        f.effect_release.set()
        async with await pending as response:
            assert response.status == 409
            assert await response.json() == {"error": "browser_replay_cancelled"}
        async with await stopping as response:
            assert response.status == 200
        assert f.worker.session is None and f.op.submissions == 1
        assert sum(method == "Runtime.evaluate" for method, _ in f.effects) == 1
        f.state.update(stored_only=True, original_session=original_session)
        result = await post(http, origin, action(f, "replay-report"))
        assert result["operationId"] == OPERATION and result["status"] == "cancelled"
        assert result["storageStatus"] == "saved" and result["possibleEffect"] is True


@pytest.mark.parametrize("owner", [CONTROLLER, "user-other"])
async def test_switch_leaves_held_drag_intact_and_checks_original_owner(
    tmp_path, owner
):
    f = await replay_fixture(tmp_path)
    held = asyncio.get_running_loop().create_future()
    original = f.worker.control.snapshot()
    f.worker.live_drag = {"gesture": SimpleNamespace(task=held)}
    intent = switch_request(f.worker)
    intent["controller"] = owner
    async with running(f) as (http, origin):
        try:
            async with await asyncio.wait_for(
                http.post(origin + "/invoke", json=intent), 3
            ) as response:
                assert response.status == 409
                assert await response.json() == {
                    "error": "browser_drag_in_progress"
                    if owner == CONTROLLER
                    else "browser_control_not_owned"
                }
            assert not held.done() and f.worker.control.snapshot() == original
            assert not f.effects
        finally:
            f.worker.live_drag = None
            held.cancel()
