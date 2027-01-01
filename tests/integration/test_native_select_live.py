"""Real native selection, browser events, and controlled form readback."""

import asyncio
import os
import sys

import pytest

from ai_dev_browser.core import browser, page_discover, press_key, select_by_ref
from ai_dev_browser.core.connection import connect_browser, get_active_tab


@pytest.fixture
async def owned_select_tab(monkeypatch, tmp_path):
    monkeypatch.setattr(browser._session, "_DIR", tmp_path / "sessions")
    result = await asyncio.to_thread(
        browser.browser_start,
        headless=True,
        temp=True,
        reuse="none",
        stealth=False,
        match_proxy=False,
        silent_stderr=True,
        chrome_path=os.environ.get("AI_DEV_BROWSER_CHROME"),
        extra_args=["--no-sandbox"] if sys.platform == "linux" else [],
    )
    assert "error" not in result, result
    try:
        client = await connect_browser(session_id=result["session_id"])
        async with client:
            yield await get_active_tab(client)
    finally:
        stopped = await asyncio.to_thread(
            browser.browser_stop, session_id=result["session_id"]
        )
        assert stopped["stopped"], stopped


@pytest.mark.parametrize(
    "scenario",
    ["enabled", "option-disabled", "group-disabled", "select-disabled", "rollback"],
)
async def test_native_option_selection_reports_actual_result(
    owned_select_tab, tmp_path, scenario
):
    tab = owned_select_tab
    path = tmp_path / "organizations.html"
    path.write_text(
        f"""<!doctype html><meta charset="utf-8">
        <label>Organization<select id="org" {"disabled" if scenario == "select-disabled" else ""}>
          <option value="1">First</option>
          <optgroup label="Workspaces" {"disabled" if scenario == "group-disabled" else ""}>
            <option value="2" {"disabled" if scenario == "option-disabled" else ""}>Second</option>
          </optgroup>
        </select></label>
        <output id="current">1</output>
        <script>
        window.events = [];
        for (const type of ['input','change']) org.addEventListener(type, e => {{
            events.push([type,e.target.tagName,org.value,e.isTrusted]);
        }});
        org.addEventListener('change', e => {{
            if ({str(scenario == "rollback").lower()}) org.value = '1';
            document.getElementById('current').value = org.value;
        }});
        </script>""",
        encoding="utf-8",
    )
    await tab.get(path.as_uri())
    nodes = await page_discover(tab, interactable_only=False)
    (original,) = [x for x in nodes if x.get("name") == "Second" and x.get("ref")]
    result = await select_by_ref(tab, original["ref"])
    state = await tab.evaluate(
        "({value:org.value, events:window.events, rendered:document.querySelector('output').value})"
    )
    if scenario.endswith("disabled"):
        assert result["selected"] is False
        assert state == {"value": "1", "events": [], "rendered": "1"}
    else:
        expected = "1" if scenario == "rollback" else "2"
        assert state == {
            "value": expected,
            "rendered": expected,
            "events": [
                ["input", "SELECT", "2", False],
                ["change", "SELECT", "2", False],
            ],
        }
        assert result["selected"] is (scenario == "enabled")
        if scenario == "enabled":
            assert (await select_by_ref(tab, original["ref"]))["selected"]
            assert len(await tab.evaluate("window.events")) == 2


async def test_real_keyboard_select_is_a_distinct_trusted_action(
    owned_select_tab, tmp_path
):
    tab = owned_select_tab
    page = tmp_path / "keyboard.html"
    page.write_text(
        """<!doctype html><select id="org" size="2"><option value="1" selected>First</option>
        <option value="2">Second</option></select><script>
        window.events = [];
        for (const type of ['input','change']) org.addEventListener(
          type, e => events.push([type,e.target.tagName,org.value,e.isTrusted]));
        </script>""",
        encoding="utf-8",
    )
    await tab.get(page.as_uri())
    # The listbox keeps both choices visible and accepts ArrowDown without
    # opening an OS-specific popup menu.
    assert await tab.evaluate("org.focus(); document.activeElement === org")
    assert (await press_key(tab, "ArrowDown"))["pressed"]
    assert await tab.evaluate("window.events") == [
        ["input", "SELECT", "2", True],
        ["change", "SELECT", "2", True],
    ]
