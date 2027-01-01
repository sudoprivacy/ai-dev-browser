"""Owned Windows Electron windows exercised through the public test SDK."""

import asyncio
import json
import os
import sys

import pytest

from ai_dev_browser.core import press_key
from ai_dev_browser.core.electron_testing import ElectronTestError, launch_electron_test

_APP = """
const {app,BrowserWindow,nativeTheme}=require('electron');
app.setPath('userData', app.commandLine.getSwitchValue('user-data-dir'));
app.on('window-all-closed', () => app.quit());
app.whenReady().then(async () => {
  nativeTheme.themeSource='dark';
  for(const backgroundColor of ['#112233','#445566']){
    const win = new BrowserWindow({show:false,backgroundColor});
    await win.loadURL('data:text/html,%3Ctitle%3ESame%20renderer%3C/title%3E');
  }
});
"""


async def test_owned_electron_native_binding_and_normal_close(tmp_path):
    electron = os.environ.get("AI_DEV_BROWSER_TEST_ELECTRON")
    if sys.platform != "win32" or not electron:
        pytest.skip(
            "An interactive Windows desktop and a real Electron binary are required"
        )
    script = tmp_path / "main.cjs"
    script.write_text(_APP, encoding="utf-8")
    async with launch_electron_test(electron, app=script) as desktop:
        for _ in range(100):
            await desktop.browser.update_targets()
            if len(desktop.browser.tabs) == 2:
                break
            await asyncio.sleep(0.05)
        first_tab, second_tab = desktop.browser.tabs
        assert first_tab.target_id != second_tab.target_id
        assert first_tab.url == second_tab.url
        assert await first_tab.evaluate("document.title") == "Same renderer"
        assert await second_tab.evaluate("document.title") == "Same renderer"

        first = await desktop.window(first_tab)
        second = await desktop.window(second_tab)
        assert first._handle != second._handle
        first_state, second_state = await first.state(), await second.state()
        assert {first_state.background_color, second_state.background_color} == {
            "#112233",
            "#445566",
        }
        assert first_state.dark_theme and second_state.dark_theme
        assert first_state.theme_source == second_state.theme_source == "dark"
        assert not first_state.native.visible and not second_state.native.visible

        await first.focus()
        assert (await first.state()).native.focused
        await first_tab.evaluate(
            "addEventListener('keydown',e=>window.received=[e.key,e.isTrusted])"
        )
        await desktop.seal_main()
        native_visibility = await first.visibility()
        assert native_visibility.visible
        assert type(native_visibility.foreground) is bool
        assert not (await second.visibility()).visible
        with pytest.raises(ElectronTestError, match="sealed"):
            await first.state()
        assert (await press_key(first_tab, "Enter"))["pressed"]
        assert await first_tab.evaluate("window.received") == ["Enter", True]
        assert await second_tab.evaluate("window.received === undefined")

        await first.close()
        assert await second_tab.evaluate("document.title") == "Same renderer"
        await second.close()
        assert await desktop.wait_for_exit() == 0
        (tmp_path / "owned-electron-acceptance.json").write_text(
            json.dumps(
                {
                    "exact_targets": 2,
                    "same_url": True,
                    "different_backgrounds": True,
                    "native_focus": True,
                    "desktop_foreground_after_sealing": native_visibility.foreground,
                    "inspector_sealed": True,
                    "trusted_key": True,
                    "last_window_exit": 0,
                }
            ),
            encoding="utf-8",
        )
