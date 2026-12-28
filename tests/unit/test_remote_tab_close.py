"""Closing a tab is a single effect followed by bounded target discovery."""

from types import SimpleNamespace

import pytest

from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.session import BrowserSession


class ClosingBrowser:
    _automation_target_id = "first"

    def __init__(self, delay):
        self.tabs = [
            SimpleNamespace(
                _target=SimpleNamespace(target_id=t, title=t, url="about:blank")
            )
            for t in ("first", "other")
        ]
        self.delay = delay
        self.sent = []
        self.checks = 0

    async def call(self, method, params):
        assert method == "Target.closeTarget"
        self.sent.append(params["targetId"])
        return {"success": True}

    async def update_targets(self):
        if self.sent:
            self.checks += 1
            if self.checks > self.delay:
                self.tabs = [
                    t for t in self.tabs if t._target.target_id != self.sent[0]
                ]


@pytest.mark.parametrize("closing", ["first", "other"])
@pytest.mark.parametrize("delay", [0, 3])
async def test_close_awaits_exact_target_without_replaying(closing, delay):
    browser = ClosingBrowser(delay)
    session = BrowserSession(browser, None)
    session._browser = browser
    await session.action("ai", 0, 0, {"kind": "close-tab", "targetId": closing})
    assert browser.sent == [closing]
    assert browser.checks == delay + 1
    state = await session.state()
    remaining = "other" if closing == "first" else "first"
    assert state["activeTargetId"] == remaining
    assert [tab["id"] for tab in state["tabs"]] == [remaining]
    assert state["targetEpoch"] == int(closing == "first")


async def test_unconfirmed_close_does_not_select_a_replacement_or_report_success():
    browser = ClosingBrowser(float("inf"))
    session = BrowserSession(browser, None)
    session._browser = browser
    with pytest.raises(ControlError, match="^browser_tab_close_unconfirmed$"):
        await session.action("ai", 0, 0, {"kind": "close-tab", "targetId": "first"})
    assert browser.sent == ["first"]
    assert session.target_id == "first"
    assert session.control.target_epoch == 0
