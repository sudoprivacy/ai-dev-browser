"""Status must not query a driver while its owned browser is being retired."""

import asyncio
from types import SimpleNamespace

import pytest

from ai_dev_browser.core._transport import ProtocolException
from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.worker import Worker


async def test_first_host_start_drains_ai_before_acknowledging_human_control(tmp_path):
    worker = Worker(tmp_path, "host", "agent", display_mode="native")
    entered, release = asyncio.Event(), asyncio.Event()
    launches = []

    async def in_flight():
        entered.set()
        await release.wait()

    async def start_browser(action, actor):
        assert worker.control.state == "human"
        assert worker.control.controller == actor == "user-controller"
        launches.append(action)

    worker._start_browser = start_browser
    operation = asyncio.create_task(worker.control.run("ai", 0, 0, in_flight))
    await entered.wait()
    starting = asyncio.create_task(
        worker.start({"isHeadless": True, "transport": "cdp"}, "user-controller")
    )
    await asyncio.sleep(0)
    assert worker.control.state == "pausing" and not launches
    release.set()
    await operation
    await starting
    assert len(launches) == 1 and worker.control.state == "human"


async def test_invalid_host_start_does_not_change_the_control_lease(tmp_path):
    worker = Worker(tmp_path, "host", "agent", display_mode="native")
    before = worker.control.snapshot()
    with pytest.raises(ControlError, match="explicit_browser_launch_mode_required"):
        await worker.start({"transport": "cdp"}, "user-controller")
    assert worker.control.snapshot() == before


async def test_concurrent_status_readers_preserve_idle_human_control(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    worker = Worker(tmp_path, "host", "agent", display_mode="native")
    worker.bind({"orgId": "org", "userId": "user", "sessionId": "conversation"})
    worker.control.controller = "user-controller"
    worker.control.state = "human"
    worker.browser = {
        "session_id": "same-browser",
        "headless": True,
        "transport": "cdp",
    }

    class ReadingSession:
        async def state(self):
            entered.set()
            await release.wait()
            return {
                **worker.control.snapshot(),
                "activeTargetId": "same-tab",
                "tabs": [{"id": "same-tab", "title": "Review", "url": "about:blank"}],
            }

    worker.session = ReadingSession()
    first = asyncio.create_task(worker.state("user-controller"))
    await entered.wait()
    second = asyncio.create_task(worker.state("user-controller"))
    await asyncio.sleep(0)
    release.set()
    snapshots = await asyncio.gather(first, second)
    assert all(value["state"] == "human" for value in snapshots)
    assert all(
        value["isController"] and value["isHumanControlHeld"] for value in snapshots
    )
    assert all(value["capabilities"]["pageView"] for value in snapshots)
    assert all(value["activeTargetId"] == "same-tab" for value in snapshots)


@pytest.mark.parametrize("is_stop_confirmed", [True, False])
async def test_status_preserves_the_human_lease_during_browser_close(
    tmp_path, monkeypatch, is_stop_confirmed
):
    entered, release = asyncio.Event(), asyncio.Event()
    worker = Worker(tmp_path, "host", "agent", display_mode="native")
    worker.bind({"orgId": "org", "userId": "user", "sessionId": "conversation"})
    worker.control.controller = "user-controller"
    worker.control.state = "human"
    worker.browser = {
        "session_id": "retiring-browser",
        "headless": False,
        "transport": "extension",
    }

    async def close_browser():
        pass

    class RetiringSession:
        browser = SimpleNamespace(close=close_browser)

        async def close(self):
            entered.set()
            await release.wait()

        async def state(self):
            # This is the actual protocol failure returned by the production
            # extension after close has started. Status must not touch it.
            raise ProtocolException(
                "Browser session changed; reconnect explicitly and inspect state before further input"
            )

    worker.session = RetiringSession()
    stop_calls = []

    def stop(*, session_id):
        stop_calls.append(session_id)
        return {"stopped": is_stop_confirmed}

    monkeypatch.setattr("ai_dev_browser.remote.worker.browser_stop", stop)
    task = asyncio.create_task(
        worker.invoke(
            "user-controller", {"kind": "stop", "controlEpoch": 0, "targetEpoch": 0}
        )
    )
    try:
        await entered.wait()
        current = (await worker.invoke("user-controller", {"kind": "state"}))["session"]
        assert current["state"] == "pausing"
        assert current["isController"] and current["isHumanControlHeld"]
        assert not current["capabilities"]["pageView"]
        assert not current["capabilities"]["windowView"]
        assert current["activeTargetId"] is None and current["tabs"] == []
    finally:
        release.set()
        if is_stop_confirmed:
            stopped = (await task)["session"]
            assert stopped["state"] == "stopped" and stopped["isHumanControlHeld"]
        else:
            with pytest.raises(ControlError, match="browser_stop_uncertain"):
                await task
            stopped = (await worker.invoke("user-controller", {"kind": "state"}))[
                "session"
            ]
            assert stopped["error"] == "browser_restart_requires_observation"
            assert stopped["isHumanControlHeld"]
    assert stop_calls == ["retiring-browser"]


@pytest.mark.parametrize(
    "wire,expected",
    [
        ({"controlEpoch": 3, "targetEpoch": 7}, "stale_browser_operation"),
        ({"controlEpoch": 4, "targetEpoch": 6}, "stale_browser_operation"),
        ({"controlEpoch": 4}, "invalid_browser_epoch"),
        ({"controlEpoch": True, "targetEpoch": 7}, "invalid_browser_epoch"),
        ({"controlEpoch": 4, "targetEpoch": 7}, "owned_attach_probe"),
        ({}, "owned_attach_probe"),
    ],
)
async def test_personal_connect_checks_original_epochs_before_touching_extension(
    tmp_path, wire, expected
):
    worker = Worker(tmp_path, "host", "agent", require_host_authorization=True)
    worker.control.epoch, worker.control.target_epoch = 4, 7
    entered = []

    async def current():
        return None

    async def connect(reference):
        entered.append(reference)
        raise ControlError("owned_attach_probe")

    worker.existing_extension = SimpleNamespace(connect=connect, close=lambda: None)
    action = {
        "kind": "connect-existing-extension",
        "sessionId": "extension-owned",
        "profileId": "profile-owned",
    }
    before = worker.control.snapshot()
    try:
        with pytest.raises(ControlError, match=expected):
            await worker.invoke(
                "user-controller", {**action, **wire}, before_effect=current
            )
        if expected == "owned_attach_probe":
            assert entered == [
                {"sessionId": "extension-owned", "profileId": "profile-owned"}
            ]
        else:
            assert not entered and worker.control.snapshot() == before
    finally:
        await worker.close()


async def test_personal_connect_refuses_drift_at_authorization_before_extension_io(
    tmp_path,
):
    worker = Worker(tmp_path, "host", "agent", require_host_authorization=True)
    worker.control.epoch, worker.control.target_epoch = 4, 7
    entered = []

    async def current():
        if worker.control.target_epoch == 8:
            worker.control.change_target()

    async def connect(reference):
        entered.append(reference)
        raise ControlError("owned_attach_probe")

    worker.existing_extension = SimpleNamespace(connect=connect, close=lambda: None)
    try:
        with pytest.raises(ControlError, match="stale_browser_operation"):
            await worker.invoke(
                "user-controller",
                {
                    "kind": "connect-existing-extension",
                    "sessionId": "extension-owned",
                    "profileId": "profile-owned",
                    "controlEpoch": 4,
                    "targetEpoch": 7,
                },
                before_effect=current,
            )
        assert not entered and worker.control.target_epoch == 9
    finally:
        await worker.close()


async def test_personal_connect_rechecks_epochs_after_lifecycle_lock_wait(tmp_path):
    worker = Worker(tmp_path, "host", "agent", require_host_authorization=True)
    worker.control.epoch, worker.control.target_epoch = 4, 7
    authenticated = asyncio.Event()
    entered = []

    async def current():
        authenticated.set()

    async def connect(reference):
        entered.append(reference)
        raise ControlError("owned_attach_probe")

    worker.existing_extension = SimpleNamespace(connect=connect, close=lambda: None)
    action = {
        "kind": "connect-existing-extension",
        "sessionId": "extension-owned",
        "profileId": "profile-owned",
        "controlEpoch": 4,
        "targetEpoch": 7,
    }
    try:
        async with worker.lifecycle:
            attaching = asyncio.create_task(
                worker.invoke("user-controller", action, before_effect=current)
            )
            await authenticated.wait()
            assert worker.lifecycle_changes == 1
            worker.control.change_target()
        with pytest.raises(ControlError, match="stale_browser_operation"):
            await attaching
        assert not entered
    finally:
        await worker.close()


@pytest.mark.parametrize(
    "wire",
    [
        {"targetEpoch": 7},
        {"controlEpoch": None, "targetEpoch": 7},
        {"controlEpoch": 4, "targetEpoch": True},
        {"controlEpoch": 4, "targetEpoch": 7.0},
        {"controlEpoch": "4", "targetEpoch": 7},
        {"controlEpoch": -1, "targetEpoch": 7},
    ],
)
async def test_personal_attach_requires_two_exact_nonnegative_integers(tmp_path, wire):
    worker = Worker(tmp_path, "host", "agent", require_host_authorization=True)
    worker.control.epoch, worker.control.target_epoch = 4, 7
    attempts = []

    async def current():
        return None

    async def connect(reference):
        attempts.append(reference)
        raise AssertionError("Malformed original epochs reached extension IO")

    worker.existing_extension = SimpleNamespace(connect=connect, close=lambda: None)
    original = worker.control.snapshot()
    try:
        with pytest.raises(ControlError, match="^invalid_browser_epoch$"):
            await worker.invoke(
                "user-controller",
                {
                    "kind": "connect-existing-extension",
                    "sessionId": "extension-owned",
                    "profileId": "profile-owned",
                    **wire,
                },
                before_effect=current,
            )
        assert not attempts and worker.control.snapshot() == original
    finally:
        await worker.close()


async def test_epoch_capability_requires_personal_attachment_configuration(tmp_path):
    worker = Worker(tmp_path, "host", "agent")
    worker.bind({"orgId": "org", "userId": "user", "sessionId": "conversation"})
    try:
        state = await worker.state("user-controller")
        assert state["capabilities"]["existingExtension"] is False
        assert state["capabilities"]["existingExtensionEpochCheck"] is False
    finally:
        await worker.close()


@pytest.mark.parametrize(
    "requested,unconfirmed,expected",
    [
        ({"controlEpoch": 3, "targetEpoch": 7}, False, "stale_browser_operation"),
        ({"controlEpoch": 4, "targetEpoch": 6}, False, "stale_browser_operation"),
        ({"controlEpoch": 4}, False, "invalid_browser_epoch"),
        ({"controlEpoch": False, "targetEpoch": 7}, False, "invalid_browser_epoch"),
        (
            {"controlEpoch": 4, "targetEpoch": 7},
            True,
            "browser_managed_start_unavailable",
        ),
        ({"controlEpoch": 4, "targetEpoch": 7}, False, "owned_start_probe"),
        ({}, False, "owned_start_probe"),
    ],
)
async def test_managed_start_claims_only_the_supplied_idle_epochs(
    tmp_path, requested, unconfirmed, expected
):
    worker = Worker(tmp_path, "host", "agent", require_host_authorization=True)
    worker.control.epoch, worker.control.target_epoch = 4, 7
    entered = []

    async def current():
        return None

    async def start(action, actor, *, before_effect):
        entered.append((action, actor))
        raise ControlError("owned_start_probe")

    worker._start_browser = start
    if unconfirmed:
        worker.pending_launch = {"session_id": "owned-unconfirmed"}
    action = {"kind": "start", "isHeadless": True, "transport": "cdp", **requested}
    before = worker.control.snapshot()
    try:
        with pytest.raises(ControlError, match=expected):
            await worker.invoke("user-controller", action, before_effect=current)
        if expected == "owned_start_probe":
            assert entered == [(action, "user-controller")]
        else:
            assert not entered and worker.control.snapshot() == before
    finally:
        worker.pending_launch = None
        await worker.close()


async def test_managed_start_rechecks_original_epochs_after_lifecycle_lock_wait(
    tmp_path,
):
    worker = Worker(tmp_path, "host", "agent", require_host_authorization=True)
    worker.control.epoch, worker.control.target_epoch = 4, 7
    checked = asyncio.Event()
    entered = []

    async def current():
        checked.set()

    async def start(action, actor, *, before_effect):
        entered.append(action)
        raise ControlError("owned_start_probe")

    worker._start_browser = start
    action = {
        "kind": "start",
        "isHeadless": True,
        "transport": "cdp",
        "controlEpoch": 4,
        "targetEpoch": 7,
    }
    try:
        async with worker.lifecycle:
            running = asyncio.create_task(
                worker.invoke("user-controller", action, before_effect=current)
            )
            await checked.wait()
            assert worker.lifecycle_changes == 1
            worker.control.change_target()
        with pytest.raises(ControlError, match="stale_browser_operation"):
            await running
        assert not entered
    finally:
        await worker.close()


async def test_managed_start_capability_tracks_ownership_and_unconfirmed_launch(
    tmp_path,
):
    worker = Worker(tmp_path, "host", "agent", require_host_authorization=True)
    worker.bind({"orgId": "org", "userId": "member", "sessionId": "conversation"})

    async def current():
        return None

    async def available(controller):
        return (await worker.state(controller, before_effect=current))["capabilities"][
            "managedStartWithEpochs"
        ]

    try:
        assert await available("user-controller") is True
        worker.pending_launch = {"session_id": "owned-unconfirmed"}
        assert await available("user-controller") is False
        worker.pending_launch = None
        worker.control.state = "human"
        worker.control.controller = "user-other"
        assert await available("user-controller") is False
        assert await available("user-other") is True
        async with worker.changing_lifecycle():
            assert await available("user-other") is False
    finally:
        worker.pending_launch = None
        await worker.close()


@pytest.mark.parametrize(
    "wire", [{}, {"controlEpoch": 1, "targetEpoch": 2}, {"targetEpoch": "old"}]
)
async def test_ai_start_keeps_its_original_epoch_omission_contract(tmp_path, wire):
    worker = Worker(tmp_path, "host", "agent", require_agent_authorization=True)
    reached = []

    async def current():
        return None

    async def start(action, actor, *, before_effect):
        reached.append((action, actor))
        raise ControlError("owned_ai_start_probe")

    worker._start_browser = start
    action = {"kind": "start", "isHeadless": True, "transport": "cdp", **wire}
    original = worker.control.snapshot()
    try:
        with pytest.raises(ControlError, match="^owned_ai_start_probe$"):
            await worker.agent(action, before_effect=current)
        assert reached == [(action, "ai")] and worker.control.snapshot() == original
    finally:
        await worker.close()


async def test_uncertain_empty_managed_allocation_requires_original_recovery(tmp_path):
    worker = Worker(tmp_path, "host", "agent", require_host_authorization=True)
    worker.bind({"orgId": "org", "userId": "member", "sessionId": "conversation"})
    worker.control.state = "error"
    worker.control.error = "browser_start_uncertain"
    reached = []

    async def current():
        return None

    async def start(action, actor, *, before_effect):
        reached.append(action)

    worker._start_browser = start
    original = worker.control.snapshot()
    try:
        state = await worker.state("user-controller", before_effect=current)
        assert state["capabilities"]["managedStartWithEpochs"] is False
        with pytest.raises(ControlError, match="^browser_managed_start_unavailable$"):
            await worker.invoke(
                "user-controller",
                {
                    "kind": "start",
                    "isHeadless": True,
                    "transport": "cdp",
                    "controlEpoch": worker.control.epoch,
                    "targetEpoch": worker.control.target_epoch,
                },
                before_effect=current,
            )
        assert reached == [] and worker.control.snapshot() == original
    finally:
        await worker.close()
