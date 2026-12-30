"""Original Worker HTTP/barrier with explicit page and recording fixtures."""

import asyncio
import copy
from types import SimpleNamespace

import pytest

from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.worker import Worker
from test_worker_host_authorization import (
    CONTROLLER,
    CurrentAccess,
    request,
    serving,
    with_page,
)


async def personal_worker(tmp_path, phase):
    worker = Worker(
        tmp_path, "host-fixture", "agent-fixture", require_host_authorization=True
    )
    effects = await with_page(worker)
    worker.existing_extension = SimpleNamespace(
        close=lambda: effects.append("release-personal-lease")
    )
    worker.personal_reference = {
        "sessionId": "extension-original",
        "profileId": "original-personal-profile",
        "isHeadless": None,
    }

    async def interrupt():
        effects.append("recording-interrupted")

    if phase is not None:
        worker.session._recording = SimpleNamespace(phase=phase, interrupt=interrupt)
    worker.save()
    return worker, effects


def disconnect_action(worker):
    return {
        "kind": "disconnect-existing-extension",
        "controlEpoch": worker.control.epoch,
        "targetEpoch": worker.control.target_epoch,
    }


@pytest.mark.parametrize(
    "phase,code",
    [
        ("recording", "browser_recording_pending"),
        ("pending-save", "browser_recording_pending"),
        ("storage-unknown", "browser_recording_write_unconfirmed"),
        ("unexpected-phase", "browser_recording_pending"),
        ("saved", None),
        (None, None),
    ],
)
async def test_personal_disconnect_retains_unfinished_recording_before_effects(
    tmp_path, phase, code
):
    worker, effects = await personal_worker(tmp_path, phase)
    original_session, original_browser = worker.session, worker.browser
    original_recording = original_session._recording
    original_reference = copy.deepcopy(worker.personal_reference)
    original_control = worker.control.snapshot()
    original_journal = worker.journal.read_bytes()
    async with serving(worker, host_authorization=CurrentAccess()) as (http, origin):
        async with http.post(
            origin + "/invoke", json=request(disconnect_action(worker))
        ) as response:
            data = await response.json()
            assert response.status == (409 if code else 200), data
        if code:
            assert data == {"error": code}
            assert worker.control.snapshot() == original_control
            assert worker.session is original_session
            assert worker.browser is original_browser
            assert worker.session._recording is original_recording
            assert original_recording.phase == phase
            assert worker.personal_reference == original_reference
            assert worker.journal.read_bytes() == original_journal
            assert effects == [] and not original_session._page.disconnected
        else:
            assert worker.session is None and worker.browser is None
            assert worker.personal_reference is None
            assert data["session"]["personalExtension"] is None
            assert worker.control.epoch == original_control["controlEpoch"] + 1
            assert worker.control.target_epoch == original_control["targetEpoch"] + 1
            assert effects == (
                ["recording-interrupted", "release-personal-lease"]
                if phase
                else ["release-personal-lease"]
            )


@pytest.mark.parametrize(
    "before,after,code",
    [
        ("saved", "recording", "browser_recording_pending"),
        ("recording", "storage-unknown", "browser_recording_write_unconfirmed"),
        ("recording", "saved", None),
    ],
)
async def test_disconnect_checks_original_recording_after_operation_barrier_wait(
    tmp_path, before, after, code
):
    worker, effects = await personal_worker(tmp_path, before)
    recording = worker.session._recording
    original = worker.control.snapshot()
    entered = asyncio.Event()

    async def current():
        entered.set()

    try:
        async with worker.control._operations:
            pending = asyncio.create_task(
                worker.invoke(
                    CONTROLLER, disconnect_action(worker), before_effect=current
                )
            )
            await asyncio.wait_for(entered.wait(), 1)
            assert not pending.done() and effects == []
            recording.phase = after
        if code:
            with pytest.raises(ControlError, match="^" + code + "$"):
                await pending
            assert worker.control.snapshot() == original
            assert worker.session._recording is recording
            assert recording.phase == after and effects == []
        else:
            await pending
            assert worker.session is None and worker.personal_reference is None
            assert recording.phase == "saved"
    finally:
        await worker.close()


@pytest.mark.parametrize("withdrawal", ["cancel", "revoke"])
async def test_disconnect_keeps_original_cancellation_and_current_grant_fences(
    tmp_path, withdrawal
):
    worker, effects = await personal_worker(tmp_path, "recording")
    recording = worker.session._recording
    original = worker.control.snapshot()
    entered = asyncio.Event()
    allowed = True

    async def current():
        entered.set()
        if not allowed:
            raise PermissionError("original fixture grant withdrawn")

    try:
        async with worker.control._operations:
            pending = asyncio.create_task(
                worker.invoke(
                    CONTROLLER, disconnect_action(worker), before_effect=current
                )
            )
            await asyncio.wait_for(entered.wait(), 1)
            if withdrawal == "cancel":
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                allowed = False
        if withdrawal == "revoke":
            with pytest.raises(ControlError, match="^browser_authorization_denied$"):
                await pending
        assert worker.control.snapshot() == original
        assert worker.session._recording is recording
        assert recording.phase == "recording" and effects == []
    finally:
        await worker.close()


async def test_stale_disconnect_refuses_before_recording_or_browser_effects(tmp_path):
    worker, effects = await personal_worker(tmp_path, "recording")
    original = worker.control.snapshot()
    action = disconnect_action(worker)
    action["targetEpoch"] += 1
    try:
        with pytest.raises(ControlError, match="^stale_browser_operation$"):
            await worker.invoke(CONTROLLER, action, before_effect=CurrentAccess().check)
        assert worker.control.snapshot() == original
        assert worker.session._recording.phase == "recording" and effects == []
    finally:
        await worker.close()
