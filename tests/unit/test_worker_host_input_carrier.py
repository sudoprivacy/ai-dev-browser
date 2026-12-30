"""Actual SDK barriers and command receipt; host journal/grants/page are fixtures."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import ai_dev_browser
from ai_dev_browser.remote import worker_input
from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.session import BrowserSession
from ai_dev_browser.remote.worker_input import HostInputHooks, WorkerHostInput


async def allowed():
    return None


@pytest.fixture(autouse=True)
def independent_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


class Page:
    disconnected = False

    def __init__(self):
        self.calls = []
        self.fail_release = False

    async def call(self, method, params=None, timeout=20):
        self.calls.append((method, params))
        if self.fail_release and params.get("type") == "keyUp":
            raise ConnectionError("original release acknowledgement lost")
        return {}

    async def close(self):
        self.disconnected = True


async def fixture_host():
    assert Path(worker_input.__file__).resolve() == (
        Path(ai_dev_browser.__file__).resolve().parent / "remote" / "worker_input.py"
    )
    session = BrowserSession(
        SimpleNamespace(_automation_target_id="original-target"), None
    )
    session._page = page = Page()
    controller, viewer = "user-original", "original-viewer"
    owned = controller + ":" + viewer
    await session.control.take(controller)
    await session.attach(owned, before_effect=allowed)
    binding = {
        "orgId": "original-org",
        "userId": "original-user",
        "sessionId": "original-app",
    }
    worker = SimpleNamespace(
        session=session, binding=binding.copy(), viewers={owned: 1}
    )
    held = {}
    state = {"grant": True, "custody": True, "dispatches": 0}
    entered, release = asyncio.Event(), asyncio.Event()

    async def current():
        if not state["grant"]:
            raise PermissionError("original input grant revoked")

    async def dispatch(original, actor, identity, event, commands):
        assert original == binding and actor == controller and identity == owned
        state["dispatches"] += 1
        params = {k: event[k] for k in ["key", "code", "modifiers"] if k in event}
        if event["type"] == "keydown":
            held[event["code"]] = params.copy()
        entered.set()
        if state.get("wait"):
            await release.wait()
        await commands.call(
            "Input.dispatchKeyEvent",
            {"type": "rawKeyDown" if event["type"] == "keydown" else "keyUp", **params},
        )
        if event["type"] == "keyup":
            held.pop(event["code"], None)
        return state.get("dispatch_result")

    async def release_inputs(original, actor, identity, commands):
        assert original == binding and actor == controller and identity == owned
        for code, params in list(held.items()):
            await commands.call("Input.dispatchKeyEvent", {"type": "keyUp", **params})
            held.pop(code)

    async def owns(original, actor, identity):
        assert original == binding and actor == controller and identity == owned
        if not state["custody"]:
            raise PermissionError("original journal custody withdrawn")

    carrier = WorkerHostInput(
        worker, HostInputHooks(dispatch, release_inputs, lambda *_: bool(held), owns)
    )

    async def send(kind="keydown", **changes):
        event = {"type": kind, "key": "a", "code": "KeyA", "modifiers": 2, **changes}
        return await carrier.perform(
            controller,
            viewer,
            session.control.epoch,
            session.control.target_epoch,
            event,
            before_effect=current,
        )

    return SimpleNamespace(**locals())


async def test_physical_code_modifiers_and_hold_survive_until_original_keyup():
    f = await fixture_host()
    await f.send()
    assert f.held == {"KeyA": {"key": "a", "code": "KeyA", "modifiers": 2}}
    assert f.page.calls == [
        (
            "Input.dispatchKeyEvent",
            {"type": "rawKeyDown", "key": "a", "code": "KeyA", "modifiers": 2},
        )
    ]
    await f.send("keyup")
    assert not f.held and not f.carrier.leases and not f.session._host_input.scopes
    assert [params["type"] for _, params in f.page.calls] == ["rawKeyDown", "keyUp"]


async def test_original_journal_wait_is_rechecked_and_revoked_cleanup_only_releases():
    f = await fixture_host()
    f.state["wait"] = True
    pending = asyncio.create_task(f.send())
    await f.entered.wait()
    assert f.session.control._operations.locked() and f.held
    f.state["grant"] = False
    f.release.set()
    with pytest.raises(ControlError, match="browser_authorization_denied"):
        await pending
    assert not f.page.calls
    await f.carrier.cleanup(f.controller, f.viewer)
    assert [params["type"] for _, params in f.page.calls] == ["keyUp"]
    assert not f.held and not f.carrier.leases


async def test_cleanup_uses_retained_original_page_after_worker_replacement():
    f = await fixture_host()
    await f.send()
    replacement = BrowserSession(
        SimpleNamespace(_automation_target_id="replacement"), None
    )
    replacement._page = other = Page()
    f.worker.session = replacement
    f.worker.binding = {**f.binding, "sessionId": "replacement"}
    with pytest.raises(ControlError, match="browser_input_context_changed"):
        await f.send()
    await f.carrier.cleanup(f.controller, f.viewer)
    assert not other.calls and not f.held
    assert [params["type"] for _, params in f.page.calls] == ["rawKeyDown", "keyUp"]


async def test_release_acknowledgement_loss_is_retained_without_cleanup_replay():
    f = await fixture_host()
    await f.send()
    f.page.fail_release = True
    with pytest.raises(ConnectionError):
        await f.carrier.cleanup(f.controller, f.viewer)
    before = list(f.page.calls)
    with pytest.raises(ControlError, match="browser_input_release_unconfirmed"):
        await f.carrier.cleanup(f.controller, f.viewer)
    assert f.page.calls == before and f.held and f.carrier.leases
    assert f.session.control.state == "error"


async def test_missing_sdk_receipt_cannot_acknowledge_still_held_original_journal():
    f = await fixture_host()
    await f.send()
    f.session._host_input.invalidate()
    with pytest.raises(ControlError, match="browser_input_release_unconfirmed"):
        await f.carrier.cleanup(f.controller, f.viewer)
    assert f.held and f.carrier.leases
    assert f.session.control.state == "error"


async def test_invalid_journal_acknowledgement_blocks_new_input_until_cleanup():
    f = await fixture_host()
    f.state["dispatch_result"] = True
    with pytest.raises(ControlError, match="invalid_browser_input_journal"):
        await f.send()
    before = list(f.page.calls)
    with pytest.raises(ControlError):
        await f.send(code="KeyB")
    assert f.page.calls == before and f.state["dispatches"] == 1
    await f.carrier.cleanup(f.controller, f.viewer)
    assert not f.held


async def test_true_task_cancellation_keeps_original_journal_for_explicit_drain():
    f = await fixture_host()
    f.state["wait"] = True
    pending = asyncio.create_task(f.send())
    await f.entered.wait()
    pending.cancel()
    await asyncio.sleep(0)
    assert not pending.done() and f.session.control._operations.locked()
    assert f.held and not f.page.calls
    f.release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert f.held and [params["type"] for _, params in f.page.calls] == ["rawKeyDown"]
    await f.carrier.drain()
    assert [params["type"] for _, params in f.page.calls] == ["rawKeyDown", "keyUp"]
    assert not f.carrier.leases


@pytest.mark.parametrize("event", [None, [], {"x": float("nan")}, {"x": "a" * 65537}])
async def test_invalid_wire_event_refuses_before_journal_or_page(event):
    f = await fixture_host()
    with pytest.raises(ControlError, match="invalid_browser_input"):
        await f.carrier.perform(
            f.controller,
            f.viewer,
            f.session.control.epoch,
            f.session.control.target_epoch,
            event,
            before_effect=f.current,
        )
    assert not f.held and not f.page.calls and not f.carrier.leases


async def test_withdrawn_viewer_refuses_input_and_cleanup_retains_original_custody():
    f = await fixture_host()
    await f.send()
    f.worker.viewers.clear()
    f.session._viewers.clear()
    with pytest.raises(ControlError):
        await f.send()
    f.state["custody"] = False
    with pytest.raises(ControlError, match="browser_authorization_denied"):
        await f.carrier.cleanup(f.controller, f.viewer)
    assert f.held and f.carrier.leases
