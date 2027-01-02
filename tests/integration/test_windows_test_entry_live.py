"""Verify the Windows test entry with an actual headless browser."""

import asyncio
import os
from pathlib import Path
from urllib.parse import quote

import psutil
import pytest

from ai_dev_browser._windows_tests import active_scope
from ai_dev_browser.core.browser import browser_start, browser_stop
from ai_dev_browser.core.connection import connect_browser


async def test_windows_test_entry_scopes_profile_and_merges_live_browser_flags():
    scope = active_scope()
    if os.name != "nt" or scope is None:
        pytest.skip("Run this Windows live case through ai_dev_browser.windows_tests")
    started = await asyncio.to_thread(
        browser_start,
        headless=True,
        temp=True,
        reuse="none",
        override_default_args={"--disable-features": "Translate"},
        extra_args=["--disable-features=MediaRouter"],
    )
    assert "error" not in started, started
    try:
        process = psutil.Process(started["pid"])
        args = process.cmdline()
        (profile,) = [
            arg.split("=", 1)[1] for arg in args if arg.startswith("--user-data-dir=")
        ]
        assert Path(profile).resolve().is_relative_to(scope)
        switches = [arg for arg in args if arg.startswith("--disable-features=")]
        assert switches == [
            (
                "--disable-features=Translate,MediaRouter,"
                "AutofillAiWalletPrivatePasses,AutofillAmbientAutofill"
            )
        ]
        document = '<button id="send" onclick="this.dataset.trusted=event.isTrusted">Submit</button>'
        async with await connect_browser(session_id=started["session_id"]) as browser:
            tab = await browser.get("data:text/html," + quote(document))
            button = await tab.select("#send")
            await button.mouse_click()
            assert (
                await tab.evaluate("document.querySelector('#send').dataset.trusted")
                == "true"
            )
    finally:
        stopped = await asyncio.to_thread(
            browser_stop, session_id=started["session_id"]
        )
    assert "error" not in stopped, stopped
    assert not process.is_running()
