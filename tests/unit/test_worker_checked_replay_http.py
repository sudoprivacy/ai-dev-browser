"""Real Worker HTTP and CheckedReplay; host store/grants/CDP are fixtures.

The separate application composition harness uses Mosswork's unchanged
SharedReplaySession. This portable SDK module imports no application package.
"""

import asyncio
import copy
from contextlib import asynccontextmanager

import aiohttp
from aiohttp import web
import pytest

from ai_dev_browser.record.replay import CheckedReplay
from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.worker import application
from ai_dev_browser.remote.worker_replay import HostCheckedReplay

from test_worker_host_authorization import BINDING, CONTROLLER, request
from test_worker_host_input_http import setup

OPERATION = "original-operation"


def action(f, kind="replay-run", operation_id=OPERATION, **changes):
    result = {"kind": kind, "operationId": operation_id}
    if kind == "replay-run":
        result.update(
            controlEpoch=f.worker.control.epoch,
            targetEpoch=f.worker.control.target_epoch,
        )
    result.update(changes)
    return request(result)


def document():
    return {
        "schemaVersion": "1.0",
        "recordingId": "original-recording",
        "inputs": [],
        "steps": [{"id": "original-step", "kind": "scroll_to", "value": "1,2"}],
    }


async def replay_fixture(tmp_path):
    f = await setup(tmp_path)
    f.effect_entered, f.effect_release = asyncio.Event(), asyncio.Event()
    original_call = f.page.call

    async def call(method, params=None, timeout=20):
        if method == "Page.getFrameTree":
            return {
                "frameTree": {
                    "frame": {
                        "id": "original-frame",
                        "loaderId": "original-loader",
                        "url": "https://fixture.example/",
                        "securityOrigin": "https://fixture.example",
                    }
                }
            }
        result = await original_call(method, params, timeout)
        if method == "Runtime.evaluate":
            f.effect_entered.set()
            if f.state.get("hold_effect"):
                await f.effect_release.wait()
            if f.state.get("effect_error"):
                raise ConnectionError("private original effect response lost")
        return result

    f.page.call = call
    f.resolve_calls = []
    f.operations = {}

    class OriginalOperation:
        def __init__(self, operation_id):
            self.runner = CheckedReplay(
                f.worker.session,
                operation_id,
                actor=CONTROLLER,
                control_epoch=f.worker.control.epoch,
                target_epoch=f.worker.control.target_epoch,
                target_bindings={},
                authorize_step=self.authorize,
            )
            self.saved = None
            self.submissions = 0

        async def authorize(self, recording, step, target, frame):
            assert recording == "original-recording" and target == "original-target"
            return f.access.check

        async def run(self, *, current):
            self.submissions += 1
            try:
                await self.runner.run(
                    document(), {}, before_run=current, before_result=current
                )
            finally:
                self.saved = copy.deepcopy(self.runner.status())
            return await self.status(current=current)

        async def status(self, *, current):
            await current()
            return {
                **self.runner.status(),
                "storageStatus": "saved" if self.saved else "pending",
            }

        async def report(self, *, current):
            await current()
            if self.saved is None:
                raise ControlError("browser_replay_write_unconfirmed")
            return {**copy.deepcopy(self.saved), "storageStatus": "saved"}

    op = OriginalOperation(OPERATION)
    f.operations[OPERATION] = op
    f.operation_class = OriginalOperation
    f.op = op

    async def resolve(request_, session, binding, controller, original_action):
        assert binding == BINDING and controller == CONTROLLER
        f.resolve_calls.append(copy.deepcopy(original_action))
        if f.state.get("resolve_hold"):
            f.entered.set()
            await f.released.wait()
        original = f.operations.get(original_action["operationId"])
        if original is None:
            raise PermissionError("original operation not admitted")
        if f.state.get("stored_only"):
            assert session is f.state["original_session"]
            return HostCheckedReplay(None, None, original.status, original.report)
        return HostCheckedReplay(
            original.runner, original.run, original.status, original.report
        )

    f.resolve = resolve
    return f


@asynccontextmanager
async def running(f, *, host=True, resolver=True):
    app = application(
        f.worker,
        host_authorization=f.access if host else None,
        replay_operations=f.resolve if resolver else None,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    origin = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
    try:
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer host-fixture"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as http:
            yield http, origin
    finally:
        f.effect_release.set()
        f.released.set()
        await runner.cleanup()


async def post(http, origin, body, status=200):
    async with http.post(origin + "/replay", json=body) as response:
        result = await response.json()
        assert response.status == status, result
        return result


async def test_original_checked_runner_one_effect_and_original_saved_report_over_tcp(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    async with running(f) as (http, origin):
        result = await post(http, origin, action(f))
        assert result["operationId"] == OPERATION and result["status"] == "passed"
        assert result["storageStatus"] == "saved" and "session" not in result
        assert f.effects == [
            (
                "Runtime.evaluate",
                {"expression": "window.scrollTo(1.0,2.0)", "returnByValue": True},
            )
        ]
        assert f.op.submissions == 1 and f.op.runner._used
        report = await post(http, origin, action(f, "replay-report"))
        assert report == result and f.op.submissions == 1 and len(f.effects) == 1
        again = await post(http, origin, action(f), 409)
        assert again == {"error": "browser_replay_already_submitted"}
        assert f.op.submissions == 1 and len(f.effects) == 1


@pytest.mark.parametrize(
    "host,resolver", [(False, True), (True, False), (False, False)]
)
async def test_no_token_only_authority_or_missing_original_operation_provider(
    tmp_path, host, resolver
):
    f = await replay_fixture(tmp_path)
    async with running(f, host=host, resolver=resolver) as (http, origin):
        assert await post(http, origin, action(f), 409) == {
            "error": "browser_replay_provider_required"
        }
        assert not f.effects and not f.resolve_calls and not f.worker.replays.runs


@pytest.mark.parametrize("token", ["agent-fixture", "wrong"])
async def test_replay_does_not_accept_ai_or_wrong_credential(tmp_path, token):
    f = await replay_fixture(tmp_path)
    async with running(f) as (http, origin):
        async with http.post(
            origin + "/replay",
            json=action(f),
            headers={"Authorization": "Bearer " + token},
        ) as response:
            assert response.status == 403
        assert not f.effects and not f.resolve_calls


async def test_current_grant_denies_before_original_operation_lookup(tmp_path):
    f = await replay_fixture(tmp_path)
    f.access.allowed = False
    async with running(f) as (http, origin):
        assert await post(http, origin, action(f), 409) == {
            "error": "browser_authorization_denied"
        }
        assert not f.resolve_calls and not f.effects and not f.worker.replays.runs


async def test_revocation_after_one_effect_withholds_then_reads_same_saved_unknown(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await f.effect_entered.wait()
        f.access.allowed = False
        f.effect_release.set()
        async with await pending as response:
            assert response.status == 409
        assert len(f.effects) == 1 and f.op.saved["status"] == "unconfirmed"
        assert await post(http, origin, action(f, "replay-report"), 409) == {
            "error": "browser_authorization_denied"
        }
        f.access.allowed = True
        result = await post(http, origin, action(f, "replay-report"))
        assert result["operationId"] == OPERATION and result["status"] == "unconfirmed"
        assert await post(http, origin, action(f), 409) == {
            "error": "browser_replay_already_submitted"
        }
        assert len(f.effects) == 1 and f.op.submissions == 1


async def test_original_effect_transport_failure_preserves_original_operation_and_no_replay(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    f.state["effect_error"] = True
    async with running(f) as (http, origin):
        assert await post(http, origin, action(f), 409) == {
            "error": "browser_replay_write_unconfirmed"
        }
        result = await post(http, origin, action(f, "replay-report"))
        assert result["operationId"] == OPERATION and result["status"] == "unconfirmed"
        assert len(f.effects) == 1 and f.op.submissions == 1


async def test_resolver_wait_is_fenced_by_original_session_change_before_execution(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    f.state["resolve_hold"] = True
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await f.entered.wait()
        original = f.worker.session
        f.worker.session = None
        f.released.set()
        async with await pending as response:
            assert response.status == 409
        assert not f.effects and f.op.submissions == 0
        f.worker.session = original
        assert await post(http, origin, action(f), 409) == {
            "error": "browser_replay_already_submitted"
        }


@pytest.mark.parametrize(
    "field", ["operation_id", "session", "actor", "epoch", "target_epoch"]
)
async def test_original_runner_binding_cannot_be_replaced_by_wire_equality(
    tmp_path, field
):
    f = await replay_fixture(tmp_path)
    setattr(
        f.op.runner,
        field,
        {
            "operation_id": "other",
            "session": None,
            "actor": "user-other",
            "epoch": 999,
            "target_epoch": 999,
        }[field],
    )
    async with running(f) as (http, origin):
        assert await post(http, origin, action(f), 409) == {
            "error": "browser_replay_context_changed"
        }
        assert not f.effects and f.op.submissions == 0


async def test_stored_only_report_needs_no_replacement_session_or_ready(tmp_path):
    f = await replay_fixture(tmp_path)
    async with running(f) as (http, origin):
        result = await post(http, origin, action(f))
        original = f.worker.session
        await f.worker.close()
        f.worker.binding = None
        f.state.update(stored_only=True, original_session=original)
        assert await post(http, origin, action(f, "replay-report")) == result
        assert f.resolve_calls[-1]["kind"] == "replay-report" and len(f.effects) == 3
        assert f.worker.session is None and f.worker.binding is None


async def test_close_waits_for_original_accepted_replay_before_releasing_lease(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    worker = f.worker
    session = worker.session
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await asyncio.wait_for(f.effect_entered.wait(), 3)
        entry = next(iter(worker.replays.runs.values()))
        closing = asyncio.create_task(worker.close())

        async def observed():
            while (
                not entry.stop_requested
                and not closing.done()
                and worker.session is session
            ):
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(observed(), 3)
            assert entry.stop_requested
            assert not closing.done() and worker.session is session
            assert not worker.profile_lease.file.closed
        finally:
            f.effect_release.set()
            await asyncio.wait_for(closing, 3)
            async with await pending as response:
                assert response.status == 409
                await response.read()
        assert worker.session is None and worker.profile_lease.file.closed
        assert entry.task.done() and f.op.submissions == 1
        assert [kind for kind, _ in f.effects] == [
            "Runtime.evaluate",
            "page-close",
            "browser-close",
        ]
        assert f.op.saved["status"] == "cancelled" and f.op.saved["possibleEffect"]


async def test_cancellation_waits_for_original_accepted_effect_then_preserves_saved_cancel(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await f.effect_entered.wait()
        cancelling = asyncio.create_task(
            http.post(origin + "/replay", json=action(f, "replay-cancel"))
        )
        while not next(iter(f.worker.replays.runs.values())).stop_requested:
            await asyncio.sleep(0)
        assert not cancelling.done() and f.worker.control._operations.locked()
        f.effect_release.set()
        async with await pending as response:
            assert response.status == 409
        async with await cancelling as response:
            result = await response.json()
            assert response.status == 200
        assert result["operationId"] == OPERATION and result["status"] == "cancelled"
        assert result["possibleEffect"] is True and result["storageStatus"] == "saved"
        assert f.op.submissions == 1 and len(f.effects) == 1


async def test_second_run_and_new_manual_input_refuse_while_original_operation_is_running(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    f.operations["other-operation"] = f.operation_class("other-operation")
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await f.effect_entered.wait()
        assert await post(
            http, origin, action(f, operation_id="other-operation"), 409
        ) == {"error": "browser_replay_in_progress"}
        async with http.post(
            origin + "/invoke",
            json=request(
                {
                    "kind": "input",
                    "input": {"kind": "key", "key": "Enter"},
                    "controlEpoch": f.worker.control.epoch,
                    "targetEpoch": f.worker.control.target_epoch,
                }
            ),
        ) as response:
            assert response.status == 409
            assert await response.json() == {"error": "browser_replay_in_progress"}
        f.effect_release.set()
        async with await pending as response:
            assert response.status == 200
        assert len(f.effects) == 1


@pytest.mark.parametrize("kind", ["take", "start", "stop", "return"])
async def test_direct_denied_transition_cannot_cancel_another_original_operation(
    tmp_path, kind
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await f.effect_entered.wait()
        f.access.allowed = False
        intent = {
            "kind": kind,
            "isHeadless": True,
            "transport": "cdp",
            "controlEpoch": f.worker.control.epoch,
            "targetEpoch": f.worker.control.target_epoch,
        }
        if kind == "start":
            invocation = f.worker.start(
                intent, CONTROLLER, before_effect=f.access.check
            )
        elif kind == "stop":
            invocation = f.worker.lifecycle_action(
                CONTROLLER, intent, before_effect=f.access.check
            )
        elif kind == "return":
            invocation = f.worker.give_back(
                CONTROLLER, intent, before_effect=f.access.check
            )
        else:
            invocation = f.worker.invoke(
                CONTROLLER, intent, before_effect=f.access.check
            )
        refused = asyncio.create_task(invocation)
        try:
            await asyncio.sleep(0)
            assert not next(iter(f.worker.replays.runs.values())).stop_requested
            with pytest.raises(ControlError, match="browser_authorization_denied"):
                await refused
        finally:
            f.access.allowed = True
            f.effect_release.set()
            await asyncio.gather(refused, return_exceptions=True)
            async with await pending as response:
                await response.read()


async def test_original_held_input_is_released_before_checked_replay_on_same_page(
    tmp_path,
):
    from test_worker_host_input_http import event

    f = await replay_fixture(tmp_path)
    async with running(f) as (http, origin):
        async with http.post(origin + "/invoke", json=event(f)) as response:
            assert response.status == 200
        assert f.journal
        assert (await post(http, origin, action(f)))["status"] == "passed"
        assert not f.journal
        assert [m for m, _ in f.effects] == [
            "Input.dispatchKeyEvent",
            "Input.dispatchKeyEvent",
            "Runtime.evaluate",
        ]
        assert [p["type"] for m, p in f.effects if m == "Input.dispatchKeyEvent"] == [
            "rawKeyDown",
            "keyUp",
        ]


@pytest.mark.parametrize(
    "injected", [{"document": {}}, {"inputs": {}}, {"grant": True}]
)
async def test_wire_cannot_replace_original_reviewed_document_inputs_or_authority(
    tmp_path, injected
):
    f = await replay_fixture(tmp_path)
    async with running(f) as (http, origin):
        payload = action(f)
        payload["action"].update(injected)
        assert await post(http, origin, payload, 409) == {
            "error": "browser_replay_operation_required"
        }
        assert not f.resolve_calls and not f.effects and not f.worker.replays.runs


async def test_foreign_report_identity_is_refused_without_executing_again(tmp_path):
    f = await replay_fixture(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, action(f))
        f.op.saved["operationId"] = "foreign-operation"
        assert await post(http, origin, action(f, "replay-report"), 409) == {
            "error": "browser_replay_result_unconfirmed"
        }
        assert len(f.effects) == 1 and f.op.submissions == 1


async def test_cancel_unknown_operation_does_not_resolve_or_create_work(tmp_path):
    f = await replay_fixture(tmp_path)
    async with running(f) as (http, origin):
        assert await post(http, origin, action(f, "replay-cancel"), 409) == {
            "error": "browser_replay_write_unconfirmed"
        }
        assert not f.resolve_calls and not f.effects and not f.worker.replays.runs


async def test_cancelled_cleanup_caller_still_joins_original_work_and_preserves_true_cancellation(
    tmp_path,
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    async with running(f) as (http, origin):
        pending = asyncio.create_task(http.post(origin + "/replay", json=action(f)))
        await f.effect_entered.wait()
        cancelling = asyncio.create_task(
            f.worker.replays.invoke(
                BINDING,
                CONTROLLER,
                action(f, "replay-cancel")["action"],
                resolve=f.resolve,
                current=f.access.check,
            )
        )
        while not next(iter(f.worker.replays.runs.values())).stop_requested:
            await asyncio.sleep(0)
        cancelling.cancel()
        await asyncio.sleep(0)
        assert not cancelling.done() and f.worker.control._operations.locked()
        f.effect_release.set()
        try:
            with pytest.raises(asyncio.CancelledError):
                await cancelling
        finally:
            async with await pending as response:
                await response.read()
        assert (
            f.op.saved["status"] == "cancelled" and f.op.saved["possibleEffect"] is True
        )
        assert len(f.effects) == 1


@pytest.mark.parametrize("kind", ["attach", "detach", "expire"])
async def test_viewer_lifecycle_keeps_original_checked_replay_running(tmp_path, kind):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    viewer = "independent-window" if kind == "attach" else "original-viewer"
    owned = CONTROLLER + ":" + viewer
    session = f.worker.session
    snapshot = f.worker.control.snapshot()

    async def update_viewer(http, origin):
        if kind == "expire":
            f.worker.viewers[owned] -= 21
            await f.worker.expire_viewers()
            return None
        async with http.post(
            origin + "/invoke", json=request({"kind": kind, "viewerId": viewer})
        ) as response:
            return response.status, await response.json()

    async with running(f) as (http, origin):
        replay = asyncio.create_task(post(http, origin, action(f)))
        await asyncio.wait_for(f.effect_entered.wait(), timeout=5)
        run = next(iter(f.worker.replays.runs.values()))
        updating = asyncio.create_task(update_viewer(http, origin))

        async def observe_viewer_boundary():
            while (owned in f.worker.viewers) != (kind == "attach") and not (
                run.stop_requested or updating.done()
            ):
                await asyncio.sleep(0)

        try:
            await asyncio.wait_for(observe_viewer_boundary(), timeout=5)
            interrupted = run.stop_requested
            attachment_changed = (owned in session._viewers) == (kind == "attach")
        finally:
            f.effect_release.set()
            result, viewer_result = await asyncio.gather(
                replay, updating, return_exceptions=True
            )

        assert not interrupted, "a viewer action cancelled the original replay"
        assert attachment_changed
        if kind != "expire":
            assert viewer_result[0] == 200, viewer_result
        assert result["operationId"] == OPERATION and result["status"] == "passed"
        assert result["storageStatus"] == "saved"
        assert f.worker.session is session and f.worker.control.snapshot() == snapshot
        assert f.op.submissions == 1 and len(f.effects) == 1
        assert await post(http, origin, action(f, "replay-report")) == result
