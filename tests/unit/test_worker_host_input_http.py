"""Real loopback Worker HTTP; original journal, grant and page are fixtures."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
import time

import aiohttp
from aiohttp import web
import pytest

from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.session import BrowserSession
from ai_dev_browser.remote.worker import Worker, application
from ai_dev_browser.remote.worker_input import HostInputHooks

from test_worker_host_authorization import BINDING, CONTROLLER, CurrentAccess, request

VIEWER = "original-viewer"
OWNED = CONTROLLER + ":" + VIEWER


async def setup(tmp_path, *, configured=True):
    journal, effects = {}, []
    state = {"custody": True, "fail_release": False, "dispatch_result": None}
    entered, released = asyncio.Event(), asyncio.Event()

    class Page:
        disconnected = False

        async def call(self, method, params=None, timeout=20):
            effects.append((method, params))
            if method == "Input.dispatchKeyEvent" and params["type"] == "keyUp":
                if state["fail_release"]:
                    raise ConnectionError("original release acknowledgement lost")
            return {}

        async def close(self):
            effects.append(("page-close", None))
            self.disconnected = True

    class Browser:
        _automation_target_id = "original-target"
        tabs = [
            SimpleNamespace(
                _target=SimpleNamespace(
                    target_id="original-target",
                    title="fixture",
                    url="https://fixture.example/",
                )
            )
        ]

        async def update_targets(self):
            pass

        async def close(self):
            effects.append(("browser-close", None))

    async def dispatch(binding, actor, identity, event, commands):
        assert binding == BINDING and actor == CONTROLLER and identity == OWNED
        params = {k: event[k] for k in ("key", "code", "modifiers")}
        if event["type"] == "keydown":
            journal[event["code"]] = params.copy()
        entered.set()
        if state.get("wait"):
            await released.wait()
        await commands.call(
            "Input.dispatchKeyEvent",
            {"type": "rawKeyDown" if event["type"] == "keydown" else "keyUp", **params},
        )
        if event["type"] == "keyup":
            journal.pop(event["code"], None)
        return state["dispatch_result"]

    async def release(binding, actor, identity, commands):
        assert binding == BINDING and actor == CONTROLLER and identity == OWNED
        for code, params in list(journal.items()):
            await commands.call("Input.dispatchKeyEvent", {"type": "keyUp", **params})
            journal.pop(code)

    async def owned(binding, actor, identity):
        assert binding == BINDING and actor == CONTROLLER and identity == OWNED
        if not state["custody"]:
            raise PermissionError("original writer custody withdrawn")

    worker = Worker(
        tmp_path,
        "host-fixture",
        "agent-fixture",
        require_host_authorization=True,
        host_input_hooks=HostInputHooks(
            dispatch, release, lambda *_: bool(journal), owned
        )
        if configured
        else None,
    )
    worker.bind(BINDING.copy())
    await worker.control.take(CONTROLLER)
    worker.browser = {
        "session_id": "fixture",
        "transport": "cdp",
        "headless": True,
        "external_attachment": True,
    }
    worker.session = BrowserSession(Browser(), None, control=worker.control)
    worker.session._page = page = Page()
    access = CurrentAccess()
    await worker.session.attach(OWNED, before_effect=access.check)
    worker.viewers[OWNED] = time.monotonic()
    return SimpleNamespace(**locals())


@asynccontextmanager
async def running(f):
    runner = web.AppRunner(application(f.worker, host_authorization=f.access))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer host-fixture"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as http:
            yield http, f"http://127.0.0.1:{port}"
    finally:
        try:
            await runner.cleanup()
        except ControlError as error:
            if not f.state.get("expected_close_error"):
                raise
            assert error.code == "browser_input_release_unconfirmed"
        finally:
            await f.worker.http.close()


def event(f, kind="keydown", **changes):
    return request(
        {
            "kind": "host-input",
            "viewerId": VIEWER,
            "controlEpoch": f.worker.control.epoch,
            "targetEpoch": f.worker.control.target_epoch,
            "event": {"type": kind, "key": "a", "code": "KeyA", "modifiers": 2},
            **changes,
        }
    )


def cleanup(**changes):
    return {
        "binding": BINDING.copy(),
        "controller": CONTROLLER,
        "viewerId": VIEWER,
        **changes,
    }


async def post(http, origin, path, payload, status=200):
    async with http.post(origin + path, json=payload) as response:
        body = await response.json()
        assert response.status == status, body
        return body


async def test_real_tcp_physical_keydown_hold_and_keyup_use_original_journal(tmp_path):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        body = await post(http, origin, "/invoke", event(f))
        assert body["session"]["isController"] is True and f.journal
        assert f.effects == [
            (
                "Input.dispatchKeyEvent",
                {"type": "rawKeyDown", "key": "a", "code": "KeyA", "modifiers": 2},
            )
        ]
        await post(http, origin, "/invoke", event(f, "keyup"))
        assert not f.journal and not f.worker.host_input.leases
        assert [p["type"] for m, p in f.effects] == ["rawKeyDown", "keyUp"]


async def test_revoked_read_grant_still_releases_without_page_or_state_disclosure(
    tmp_path,
):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        f.access.allowed = False
        denied = await post(http, origin, "/invoke", event(f), 409)
        assert denied == {"error": "browser_authorization_denied"}
        body = await post(http, origin, "/input/cleanup", cleanup())
        assert body == {"released": True} and not f.journal
        assert len(f.effects) == 2 and f.effects[-1][1]["type"] == "keyUp"
        again = await post(http, origin, "/input/cleanup", cleanup(), 409)
        assert again == {"error": "browser_input_context_changed"}
        assert len(f.effects) == 2


@pytest.mark.parametrize(
    "change",
    [
        {"binding": {**BINDING, "sessionId": "other"}},
        {"controller": "user-other"},
        {"viewerId": "other"},
    ],
)
async def test_release_requires_exact_original_binding_controller_and_viewer(
    tmp_path, change
):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        denied = await post(http, origin, "/input/cleanup", cleanup(**change), 409)
        assert denied == {"error": "browser_input_context_changed"}
        assert f.journal and len(f.effects) == 1


@pytest.mark.parametrize("token", ["agent-fixture", "wrong"])
async def test_cleanup_rejects_ai_or_wrong_private_host_credential(tmp_path, token):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        async with http.post(
            origin + "/input/cleanup",
            json=cleanup(),
            headers={"Authorization": "Bearer " + token},
        ) as response:
            assert response.status == 403
        assert f.journal and len(f.effects) == 1


@pytest.mark.parametrize(
    "path,payload", [("/invoke", "press"), ("/input/cleanup", "release")]
)
async def test_missing_server_journal_never_falls_back_to_tap_input(
    tmp_path, path, payload
):
    f = await setup(tmp_path, configured=False)
    async with running(f) as (http, origin):
        body = await post(
            http, origin, path, event(f) if payload == "press" else cleanup(), 409
        )
        assert body == {"error": "browser_input_journal_required"}
        assert not f.effects


@pytest.mark.parametrize("kind", ["detach", "return", "take", "stop"])
async def test_context_transition_releases_original_key_before_retirement(
    tmp_path, kind
):
    f = await setup(tmp_path)
    if kind == "return":

        async def observe(*args, **kwargs):
            f.effects.append(("observe", None))
            return {"original": True}

        f.worker.session._observe = observe
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        action = {
            "kind": kind,
            "viewerId": VIEWER,
            "controlEpoch": f.worker.control.epoch,
            "targetEpoch": f.worker.control.target_epoch,
        }
        await post(http, origin, "/invoke", request(action))
        assert not f.journal and not f.worker.host_input.leases
        assert f.effects[1] == (
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": 2},
        )
        if kind == "detach":
            assert (
                OWNED not in f.worker.viewers and OWNED not in f.worker.session._viewers
            )
        if kind == "stop":
            assert f.worker.session is None
            assert [m for m, _ in f.effects].index("page-close") > 1


async def test_reaper_joins_release_before_detaching_expired_original_viewer(tmp_path):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        f.worker.viewers[OWNED] -= 21
        await f.worker.expire_viewers()
        assert not f.journal and OWNED not in f.worker.viewers
        assert f.effects[-1][1]["type"] == "keyUp"


async def test_unknown_release_blocks_detach_retains_journal_and_is_not_replayed(
    tmp_path,
):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        f.state.update(fail_release=True, expected_close_error=True)
        body = await post(http, origin, "/input/cleanup", cleanup(), 503)
        assert body == {"error": "browser_disconnected"}
        before = list(f.effects)
        body = await post(
            http,
            origin,
            "/invoke",
            request({"kind": "detach", "viewerId": VIEWER}),
            409,
        )
        assert body == {"error": "browser_input_release_unconfirmed"}
        assert f.effects == before and f.journal and OWNED in f.worker.viewers
        assert not f.page.disconnected and f.worker.control.state == "error"


async def test_custody_withdrawal_cannot_ack_cleanup_or_close_original_viewer(tmp_path):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        f.state.update(custody=False, expected_close_error=True)
        body = await post(http, origin, "/input/cleanup", cleanup(), 409)
        assert body == {"error": "browser_authorization_denied"}
        assert len(f.effects) == 1 and f.journal and OWNED in f.worker.viewers


async def test_transition_fences_inflight_press_before_new_bytes_then_joins_cleanup(
    tmp_path,
):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        f.state["wait"] = True
        pending = asyncio.create_task(http.post(origin + "/invoke", json=event(f)))
        await f.entered.wait()
        expiry = asyncio.create_task(f.worker.close())
        await asyncio.sleep(0)
        assert not expiry.done() and f.journal and not f.effects
        f.released.set()
        async with await pending as response:
            assert response.status == 409
        await expiry
        assert not f.journal and f.worker.session is None
        assert f.effects[0][1]["type"] == "keyUp"
        assert all(
            p.get("type") != "rawKeyDown" for m, p in f.effects if isinstance(p, dict)
        )


async def test_original_host_grant_rechecked_after_journal_wait_before_wire_bytes(
    tmp_path,
):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        f.state["wait"] = True
        pending = asyncio.create_task(http.post(origin + "/invoke", json=event(f)))
        await f.entered.wait()
        f.access.allowed = False
        f.released.set()
        async with await pending as response:
            assert response.status == 409
            assert await response.json() == {"error": "browser_authorization_denied"}
        assert not f.effects and f.journal
        assert await post(http, origin, "/input/cleanup", cleanup()) == {
            "released": True
        }
        assert f.effects[0][1]["type"] == "keyUp"


async def test_direct_worker_return_also_drains_before_releasing_human_control(
    tmp_path,
):
    f = await setup(tmp_path)

    async def observation():
        f.effects.append(("observe", None))
        return {"original": True}

    f.worker.session._observe = observation
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        await f.worker.give_back(
            CONTROLLER,
            {
                "controlEpoch": f.worker.control.epoch,
                "targetEpoch": f.worker.control.target_epoch,
            },
            before_effect=f.access.check,
        )
        assert not f.journal and not f.worker.host_input.leases
        assert f.effects[1][1]["type"] == "keyUp"
        assert f.effects[2] == ("observe", None)


async def test_original_rebind_releases_on_old_binding_before_persisting_new_session(
    tmp_path,
):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        body = {
            **request(
                {"kind": "bind-session", "previousSessionId": BINDING["sessionId"]}
            ),
            "binding": {**BINDING, "sessionId": "next-conversation"},
        }
        await post(http, origin, "/invoke", body)
        assert not f.journal and not f.worker.host_input.leases
        assert f.worker.binding == body["binding"]
        assert f.effects[-1][1]["type"] == "keyUp"


async def test_close_tab_releases_before_original_page_and_target_retirement(tmp_path):
    f = await setup(tmp_path)

    class BrowserSocket:
        async def call(self, method, params):
            assert method == "Target.closeTarget" and params == {
                "targetId": "original-target"
            }
            f.effects.append((method, params))
            f.worker.session.browser.tabs = []
            return {}

        async def close(self):
            pass

    f.worker.session._browser = BrowserSocket()
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        await post(
            http,
            origin,
            "/invoke",
            request(
                {
                    "kind": "close-tab",
                    "targetId": "original-target",
                    "controlEpoch": f.worker.control.epoch,
                    "targetEpoch": f.worker.control.target_epoch,
                }
            ),
        )
        assert not f.journal and not f.worker.host_input.leases
        assert f.effects[1][1]["type"] == "keyUp"
        assert f.effects[2][0] == "Target.closeTarget"
        assert f.effects[3][0] == "page-close"
        assert f.worker.session.target_id is None


@pytest.mark.parametrize(
    "extra", [{"event": {"type": "keydown"}}, {"grant": True}, {"session": {}}]
)
async def test_cleanup_wire_cannot_supply_input_or_new_authority(tmp_path, extra):
    f = await setup(tmp_path)
    async with running(f) as (http, origin):
        await post(http, origin, "/invoke", event(f))
        assert await post(
            http, origin, "/input/cleanup", {**cleanup(), **extra}, 409
        ) == {"error": "invalid_browser_request"}
        assert len(f.effects) == 1 and f.journal
