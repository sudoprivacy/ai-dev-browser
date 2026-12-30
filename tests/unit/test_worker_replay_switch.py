"""Real Worker TCP/original CheckedReplay; CDP and current grants are fixtures."""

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
from test_worker_host_authorization import CONTROLLER, request


@pytest.mark.parametrize("kind", ["attach", "detach", "disconnect-existing-extension"])
async def test_original_replay_survives_view_lifecycle_and_personal_switch(
    tmp_path, kind
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    worker = f.worker
    original_session = worker.session
    viewer = "original-viewer" if kind == "detach" else "second-viewer"
    if kind == "disconnect-existing-extension":
        worker.existing_extension = SimpleNamespace(close=lambda: None)
        worker.personal_reference = {"sessionId": "original", "profileId": "profile"}
    intent = {"kind": kind}
    if kind in {"attach", "detach"}:
        intent.update(viewerId=viewer, surface="page")
    else:
        intent.update(
            controlEpoch=worker.control.epoch,
            targetEpoch=worker.control.target_epoch,
            **worker.personal_reference,
        )
    observed = asyncio.Event()
    paths = []
    original_drain = worker.replays.drain
    original_invoke = worker._invoke

    async def drain():
        if worker.replays.active():
            paths.append("cancel")
            observed.set()
        return await original_drain()

    async def invoke(controller, action, **kwargs):
        if action["kind"] == kind:
            paths.append("view")
            observed.set()
        return await original_invoke(controller, action, **kwargs)

    worker.replays.drain, worker._invoke = drain, invoke

    async with running(f) as (client, origin):
        pending = asyncio.create_task(client.post(origin + "/replay", json=action(f)))
        await asyncio.wait_for(f.effect_entered.wait(), 3)
        switching = asyncio.create_task(
            client.post(origin + "/invoke", json=request(intent))
        )
        signal = asyncio.create_task(observed.wait())
        ready, _ = await asyncio.wait(
            {switching, signal}, timeout=3, return_when=asyncio.FIRST_COMPLETED
        )
        assert ready, "request never reached the real Worker dispatch"
        if not signal.done():
            signal.cancel()
            await asyncio.gather(signal, return_exceptions=True)
        try:
            cancelled_before_finish = "cancel" in paths
            if kind == "disconnect-existing-extension" and not cancelled_before_finish:
                async with await switching as response:
                    assert response.status == 409
                    assert await response.json() == {
                        "error": "browser_replay_in_progress"
                    }
                assert worker.session is original_session
        finally:
            f.effect_release.set()
        async with await pending as response:
            replay_result = await response.json()
            replay_status = response.status
        async with await switching as response:
            switch_status = response.status
        assert not cancelled_before_finish, (
            kind,
            switch_status,
            replay_status,
            replay_result,
        )
        assert replay_status == 200 and replay_result["status"] == "passed"
        assert f.op.submissions == 1 and not f.worker.replays.active()
        assert len(f.effects) == 1 and f.effects[0][0] == "Runtime.evaluate"
        assert await post(client, origin, action(f, "replay-report")) == replay_result
        assert replay_result["operationId"] == OPERATION
        if kind in {"attach", "detach"}:
            assert switch_status == 200 and worker.session is original_session


async def test_replay_admitted_while_personal_switch_waits_is_not_cancelled(tmp_path):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    worker = f.worker
    worker.existing_extension = SimpleNamespace(close=lambda: None)
    worker.personal_reference = {"sessionId": "original", "profileId": "profile"}
    original_session = worker.session
    entered, resume = asyncio.Event(), asyncio.Event()
    original_invoke = worker._invoke

    async def invoke(controller, action, **kwargs):
        if action["kind"] == "disconnect-existing-extension":
            entered.set()
            await resume.wait()
        return await original_invoke(controller, action, **kwargs)

    worker._invoke = invoke
    async with running(f) as (client, origin):
        switching = asyncio.create_task(
            client.post(
                origin + "/invoke",
                json=request(
                    {
                        "kind": "disconnect-existing-extension",
                        "controlEpoch": worker.control.epoch,
                        "targetEpoch": worker.control.target_epoch,
                        **worker.personal_reference,
                    }
                ),
            )
        )
        await asyncio.wait_for(entered.wait(), 3)
        pending = asyncio.create_task(client.post(origin + "/replay", json=action(f)))
        await asyncio.wait_for(f.effect_entered.wait(), 3)
        try:
            resume.set()
            async with await asyncio.wait_for(asyncio.shield(switching), 3) as response:
                assert response.status == 409
                assert await response.json() == {"error": "browser_replay_in_progress"}
            assert worker.session is original_session
            assert not next(iter(worker.replays.runs.values())).stop_requested
        finally:
            f.effect_release.set()
        async with await pending as response:
            assert response.status == 200
            result = await response.json()
        assert result["operationId"] == OPERATION and result["status"] == "passed"
        assert f.op.submissions == len(f.effects) == 1


def personal_switch(f, kind):
    return {
        "kind": kind,
        "controlEpoch": f.worker.control.epoch,
        "targetEpoch": f.worker.control.target_epoch,
        "sessionId": "original",
        "profileId": "profile",
    }


@pytest.mark.parametrize(
    "kind", ["connect-existing-extension", "disconnect-existing-extension"]
)
async def test_resolving_original_replay_refuses_personal_switch_without_retirement(
    tmp_path, kind
):
    f = await replay_fixture(tmp_path)
    f.state["resolve_hold"] = True
    worker = f.worker
    worker.existing_extension = SimpleNamespace(close=lambda: None)
    worker.personal_reference = {"sessionId": "original", "profileId": "profile"}
    session, snapshot = worker.session, worker.control.snapshot()
    journal = worker.journal.read_bytes()
    async with running(f) as (client, origin):
        pending = asyncio.create_task(post(client, origin, action(f)))
        await asyncio.wait_for(f.entered.wait(), 3)
        run = next(iter(worker.replays.runs.values()))
        assert worker.replays.active() and run.ports is None and run.task is None
        try:
            async with await asyncio.wait_for(
                client.post(origin + "/invoke", json=request(personal_switch(f, kind))),
                3,
            ) as response:
                assert response.status == 409
                assert await response.json() == {"error": "browser_replay_in_progress"}
            assert worker.session is session and worker.control.snapshot() == snapshot
            assert worker.journal.read_bytes() == journal
            assert not run.stop_requested and f.op.submissions == 0 and not f.effects
        finally:
            f.released.set()
            outcome = await asyncio.wait_for(
                asyncio.gather(pending, return_exceptions=True), 3
            )
        assert not isinstance(outcome[0], BaseException)
        assert (
            outcome[0]["operationId"] == OPERATION and outcome[0]["status"] == "passed"
        )
        assert f.op.submissions == len(f.effects) == 1
        assert await post(client, origin, action(f, "replay-report")) == outcome[0]


async def test_connect_rechecks_replay_started_after_original_dispatch_check(tmp_path):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    worker = f.worker
    worker.existing_extension = SimpleNamespace(close=lambda: None)
    session, snapshot = worker.session, worker.control.snapshot()
    entered, resume = asyncio.Event(), asyncio.Event()
    original = worker._invoke

    async def entering(controller, intent, **kwargs):
        if intent["kind"] == "connect-existing-extension":
            entered.set()
            await resume.wait()
        return await original(controller, intent, **kwargs)

    worker._invoke = entering
    async with running(f) as (client, origin):
        switching = asyncio.create_task(
            client.post(
                origin + "/invoke",
                json=request(personal_switch(f, "connect-existing-extension")),
            )
        )
        await asyncio.wait_for(entered.wait(), 3)
        replay = asyncio.create_task(post(client, origin, action(f)))
        await asyncio.wait_for(f.effect_entered.wait(), 3)
        try:
            resume.set()
            async with await asyncio.wait_for(asyncio.shield(switching), 3) as response:
                assert response.status == 409
                assert await response.json() == {"error": "browser_replay_in_progress"}
            assert worker.session is session and worker.control.snapshot() == snapshot
            assert not next(iter(worker.replays.runs.values())).stop_requested
        finally:
            worker._invoke = original
            f.effect_release.set()
            outcome = await asyncio.wait_for(
                asyncio.gather(replay, return_exceptions=True), 3
            )
        assert not isinstance(outcome[0], BaseException)
        assert (
            outcome[0]["operationId"] == OPERATION and outcome[0]["status"] == "passed"
        )
        assert f.op.submissions == len(f.effects) == 1


async def test_waiting_personal_lifecycle_fences_new_replay_before_provider_or_effect(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    worker = f.worker
    worker.existing_extension = SimpleNamespace(close=lambda: None)
    session, snapshot = worker.session, worker.control.snapshot()
    await worker.lifecycle.acquire()
    async with running(f) as (client, origin):
        switching = asyncio.create_task(
            client.post(
                origin + "/invoke",
                json=request(personal_switch(f, "connect-existing-extension")),
            )
        )
        try:

            async def waiting():
                while worker.lifecycle_changes != 1:
                    await asyncio.sleep(0)

            await asyncio.wait_for(waiting(), 3)
            assert await post(client, origin, action(f), 409) == {
                "error": "browser_replay_context_changed"
            }
            assert not worker.replays.runs and not f.resolve_calls
            assert f.op.submissions == 0 and not f.effects
            assert worker.session is session and worker.control.snapshot() == snapshot
        finally:
            worker.lifecycle.release()
        async with await asyncio.wait_for(switching, 3) as response:
            assert response.status == 409
            assert await response.json() == {"error": "browser_restart_required"}
        assert worker.control.controller == CONTROLLER and worker.lifecycle_changes == 0
