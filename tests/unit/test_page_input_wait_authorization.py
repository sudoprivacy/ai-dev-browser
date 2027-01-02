"""Current public session action; page and host grant are explicit fixtures."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import ai_dev_browser.remote.session as implementation
from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.session import BrowserSession


@pytest.mark.parametrize("withdraw", ["before", "focus", "never"])
async def test_input_authorization_after_original_focus_wait(withdraw, tmp_path):
    # Regular source qualification, no product install/PYTHONPATH/module patch.
    expected = Path(__file__).resolve().parents[2] / "ai_dev_browser/remote/session.py"
    assert Path(implementation.__file__).resolve() == expected
    allowed = withdraw != "before"
    sent = []

    async def current():
        if not allowed:
            raise PermissionError("explicit original input grant withdrawn")

    class Page:
        disconnected = False

        async def call(self, method, params=None, timeout=20):
            nonlocal allowed
            sent.append({"method": method, "params": params, "current": allowed})
            if method == "Page.getLayoutMetrics":
                return {"cssLayoutViewport": {"clientWidth": 300, "clientHeight": 200}}
            if method == "Page.bringToFront" and withdraw == "focus":
                allowed = False
            return {}

    session = BrowserSession(
        SimpleNamespace(_automation_target_id="original-target"), None
    )
    session._page = Page()
    refused = None
    try:
        await session.action(
            "ai",
            0,
            0,
            {"kind": "input", "input": {"kind": "click", "x": 20, "y": 20}},
            before_effect=current,
        )
    except ControlError as error:
        refused = error.code
    (tmp_path / "original-input-wait-observation.json").write_text(
        json.dumps(
            {
                "source": str(expected),
                "withdraw": withdraw,
                "refused": refused,
                "sent": sent,
                "sourceOnlyFixtureNoHttpNativeOrProductionEffect": True,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if withdraw == "never":
        assert refused is None
        assert [
            x["params"]["type"]
            for x in sent
            if x["method"] == "Input.dispatchMouseEvent"
        ] == [
            "mouseMoved",
            "mousePressed",
            "mouseReleased",
        ]
    else:
        assert refused == "browser_authorization_denied", sent
        assert not any(x["method"] == "Input.dispatchMouseEvent" for x in sent)


@pytest.mark.parametrize("boundary", ["move", "press", "target", "socket"])
async def test_input_rechecks_each_wait_but_releases_only_original_pressed_button(
    boundary,
):
    allowed, sent = True, []

    async def current():
        if not allowed:
            raise PermissionError("original current grant withdrawn")

    class Page:
        disconnected = False

        async def call(self, method, params=None, timeout=20):
            nonlocal allowed
            sent.append((self, method, params))
            if method == "Page.getLayoutMetrics":
                return {"cssLayoutViewport": {"clientWidth": 300, "clientHeight": 200}}
            if method == "Page.bringToFront":
                if boundary == "target":
                    session.control.change_target()
                elif boundary == "socket":
                    session._page = Page()
            if method == "Input.dispatchMouseEvent" and params["type"] == {
                "move": "mouseMoved",
                "press": "mousePressed",
            }.get(boundary):
                allowed = False
            return {}

    session = BrowserSession(
        SimpleNamespace(_automation_target_id="original-target"), None
    )
    original_page = Page()
    session._page = original_page
    operation = session.action(
        "ai",
        0,
        0,
        {"kind": "input", "input": {"kind": "click", "x": 20, "y": 20}},
        before_effect=current,
    )
    if boundary == "press":
        await operation
        assert [
            params["type"]
            for _, method, params in sent
            if method == "Input.dispatchMouseEvent"
        ] == [
            "mouseMoved",
            "mousePressed",
            "mouseReleased",
        ]
        assert not allowed
    else:
        expected = {
            "move": "browser_authorization_denied",
            "target": "stale_browser_operation",
            "socket": "browser_target_closed",
        }[boundary]
        with pytest.raises(ControlError, match="^" + expected + "$"):
            await operation
        assert [
            params["type"]
            for _, method, params in sent
            if method == "Input.dispatchMouseEvent"
        ] == (["mouseMoved"] if boundary == "move" else [])
    assert all(page is original_page for page, _, _ in sent)


@pytest.mark.parametrize("change", ["none", "account", "grant", "socket", "target"])
async def test_input_dispatch_proof_is_specific_to_the_pending_command(change):
    checks, sent = [], []
    live = True

    class Page:
        disconnected = False

        async def call(self, method, params=None, timeout=20):
            if method == "Page.getLayoutMetrics":
                return {"cssLayoutViewport": {"clientWidth": 300, "clientHeight": 200}}
            sent.append(params["type"] if params else method)
            return {}

    async def current():
        if not live:
            raise PermissionError

    async def check_dispatch():
        nonlocal live
        checks.append(tuple(sent))
        if sent and sent[-1] == "mouseMoved":
            if change == "account":
                raise PermissionError
            if change == "grant":
                live = False
            if change == "socket":
                session._page = Page()
            if change == "target":
                session.control.change_target()

    session = BrowserSession(SimpleNamespace(_automation_target_id="original"), None)
    session._page = Page()
    action = session.action(
        "ai",
        0,
        0,
        {"kind": "input", "input": {"kind": "click", "x": 20, "y": 20}},
        before_effect=current,
        before_input_dispatch=check_dispatch,
    )
    if change == "none":
        await action
        assert sent == [
            "Page.bringToFront",
            "mouseMoved",
            "mousePressed",
            "mouseReleased",
        ]
    else:
        with pytest.raises(ControlError):
            await action
        assert sent == ["Page.bringToFront", "mouseMoved"]
    assert checks == [(), ("Page.bringToFront",), ("Page.bringToFront", "mouseMoved")]


async def test_dispatch_proof_cannot_be_silently_ignored_on_a_non_input_action():
    session = BrowserSession(SimpleNamespace(_automation_target_id="original"), None)
    with pytest.raises(ControlError, match="invalid_browser_action"):
        await session.action(
            "ai", 0, 0, {"kind": "reload"}, before_input_dispatch=lambda: None
        )


@pytest.mark.parametrize(
    "kind,phase",
    [
        ("click", "mouseMoved"),
        ("click", "mousePressed"),
        ("click", "mouseReleased"),
        ("key", "keyDown"),
        ("key", "keyUp"),
        ("drag", "mousePressed"),
        ("drag", "mouseReleased"),
    ],
)
async def test_paired_input_reports_only_unconfirmed_releases(kind, phase):
    sent = []

    class Page:
        disconnected = False

        async def call(self, method, params=None, timeout=20):
            if method == "Page.getLayoutMetrics":
                return {"cssLayoutViewport": {"clientWidth": 300, "clientHeight": 200}}
            if method.startswith("Input.dispatch"):
                sent.append(params["type"])
                if sent[-1] == phase:
                    raise TimeoutError("private transport details")
            return {}

    session = BrowserSession(SimpleNamespace(_automation_target_id="target"), None)
    session._page = Page()
    event = {
        "click": {"kind": "click", "x": 20, "y": 20},
        "key": {"kind": "key", "key": "Enter"},
        "drag": {"kind": "drag", "points": [{"x": 20, "y": 20}, {"x": 30, "y": 30}]},
    }[kind]
    action = session.action("ai", 0, 0, {"kind": "input", "input": event})
    if phase == "mouseMoved" or (kind == "drag" and phase == "mousePressed"):
        # Only drag runs a button release in finally, even on a lost press.
        with pytest.raises(TimeoutError):
            await action
        if kind == "drag":
            assert sent[-1] == "mouseReleased"
    else:
        with pytest.raises(ControlError, match="^browser_input_release_unconfirmed$"):
            await action
    assert sent.count(phase) == 1
