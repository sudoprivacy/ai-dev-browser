"""Native window checks for an Electron child explicitly launched by a test."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from ai_dev_browser.cdp import runtime, target

from .._windows_tests import active_scope
from ._scope import settle
from ._transport import CDPConnection, ProtocolException
from .connection import BrowserClient

if TYPE_CHECKING:
    from ._tab import Tab

logger = logging.getLogger(__name__)
_INSPECTOR = re.compile(
    rb"(?m)^Debugger listening on (ws://127\.0\.0\.1:(\d+)/[0-9a-f-]{36})\r?$"
)
_BROWSER_PATH = re.compile(r"/devtools/browser/[0-9a-zA-Z-]+")


class ElectronTestError(RuntimeError):
    """The original test child or its exact native window was unavailable."""


@dataclass(frozen=True)
class NativeWindowVisibility:
    visible: bool
    focused: bool
    minimized: bool
    foreground: bool | None = None


@dataclass(frozen=True)
class ElectronWindowState:
    native: NativeWindowVisibility
    renderer_visible: bool
    renderer_focused: bool
    background_color: str
    dark_theme: bool
    theme_source: str


class _ThreadInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("active", wintypes.HWND),
        ("focus", wintypes.HWND),
        ("capture", wintypes.HWND),
        ("menu_owner", wintypes.HWND),
        ("move_size", wintypes.HWND),
        ("caret", wintypes.HWND),
        ("caret_rect", wintypes.RECT),
    ]


async def _until(check, timeout: float, message: str):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = await check()
        if result is not None:
            return result
        await asyncio.sleep(0.05)
    raise ElectronTestError(message)


_WINDOW_ACTION = """
  const {BrowserWindow,nativeTheme} = process.mainModule.require('electron');
  const windows = id === null ? BrowserWindow.getAllWindows() : [BrowserWindow.fromId(id)];
  const matched = [];
  for (const win of windows) {
    if (!win || win.isDestroyed()) continue;
    const contents = win.webContents, debug = contents.debugger;
    if (debug.isAttached()) continue;
    debug.attach('1.3');
    let targetInfo;
    try { ({targetInfo} = await debug.sendCommand('Target.getTargetInfo')); }
    finally { if (debug.isAttached()) debug.detach(); }
    if (targetInfo.targetId !== expected) continue;
    const handle = win.getNativeWindowHandle().toString('hex');
    if (expectedHandle !== null && handle !== expectedHandle) continue;
    matched.push({win,handle});
  }
  if (matched.length !== 1) return null;
  const {win,handle} = matched[0];
  if (operation === 'focus') {
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
  }
  const result = {
    id:win.id, handle,
    visible:win.isVisible(), focused:win.isFocused(), minimized:win.isMinimized(),
    color:win.getBackgroundColor(), dark:nativeTheme.shouldUseDarkColors,
    theme:nativeTheme.themeSource,
  };
  if (operation === 'close') setImmediate(() => { if (!win.isDestroyed()) win.close(); });
  return result;
"""


class ElectronTestWindow:
    """One BrowserWindow bound to an exact renderer target and native handle."""

    def __init__(self, owner: ElectronTestApp, tab: Tab, window_id: int, handle: str):
        self._owner = owner
        self.tab = tab
        self._target_id = tab.target_id
        self._window_id = window_id
        self._handle = handle

    async def _require_original(self):
        if self.tab.target_id != self._target_id or not await self._owner._contains(
            self._target_id
        ):
            raise ElectronTestError("The original Electron renderer closed or changed")

    def _windows_handle(self):
        if sys.platform != "win32":
            raise ElectronTestError(
                "Native inspection is sealed for this Electron test"
            )
        user = ctypes.WinDLL("user32", use_last_error=True)
        handle = int.from_bytes(bytes.fromhex(self._handle), "little")
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        thread = user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if not thread or pid.value != self._owner.pid:
            raise ElectronTestError("The original native window is unavailable")
        return user, handle, thread

    def _windows_visibility(self) -> NativeWindowVisibility:
        user, handle, thread = self._windows_handle()
        user.IsWindowVisible.argtypes = user.IsIconic.argtypes = [wintypes.HWND]
        user.GetForegroundWindow.restype = wintypes.HWND
        user.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetAncestor.restype = wintypes.HWND
        user.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_ThreadInfo)]
        root = user.GetAncestor(handle, 2)  # GA_ROOT
        foreground = user.GetForegroundWindow()
        state = _ThreadInfo(size=ctypes.sizeof(_ThreadInfo))
        if not user.GetGUIThreadInfo(thread, ctypes.byref(state)):
            raise ElectronTestError(
                "Could not read focus from the original native window thread"
            )
        return NativeWindowVisibility(
            bool(user.IsWindowVisible(handle)),
            bool(state.focus) and user.GetAncestor(state.focus, 2) == root,
            bool(user.IsIconic(handle)),
            bool(foreground) and user.GetAncestor(foreground, 2) == root,
        )

    def _inspector_visibility(self, raw) -> NativeWindowVisibility:
        foreground = (
            self._windows_visibility().foreground if sys.platform == "win32" else None
        )
        return NativeWindowVisibility(
            raw["visible"], raw["focused"], raw["minimized"], foreground
        )

    async def state(self) -> ElectronWindowState:
        """Read live native theme/background and independent renderer visibility."""
        raw = await self._owner._window_action(
            self._target_id, self._window_id, self._handle, "read"
        )
        renderer = await self.tab.evaluate(
            "({visible:document.visibilityState === 'visible', focused:document.hasFocus()})"
        )
        return ElectronWindowState(
            self._inspector_visibility(raw),
            renderer["visible"],
            renderer["focused"],
            raw["color"],
            raw["dark"],
            raw["theme"],
        )

    async def visibility(self) -> NativeWindowVisibility:
        """Read native visibility; Windows can also read it after sealing."""
        if self._owner._inspector is not None:
            raw = await self._owner._window_action(
                self._target_id, self._window_id, self._handle, "read"
            )
            return self._inspector_visibility(raw)
        await self._require_original()
        return self._windows_visibility()

    async def focus(
        self, *, require_foreground: bool = False, timeout: float = 5
    ) -> None:
        """Focus the owned window. On Windows, optionally require desktop foreground."""
        if require_foreground and sys.platform != "win32":
            raise ElectronTestError("Desktop foreground confirmation requires Windows")
        if self._owner._inspector is not None:
            await self._owner._window_action(
                self._target_id, self._window_id, self._handle, "focus"
            )
        else:
            await self._require_original()
            user, handle, _ = self._windows_handle()
            user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user.SetForegroundWindow.argtypes = [wintypes.HWND]
            user.ShowWindow(handle, 9)  # SW_RESTORE
            user.SetForegroundWindow(handle)

        async def focused():
            state = await self.visibility()
            if (
                state.visible
                and state.focused
                and not state.minimized
                and (not require_foreground or state.foreground is True)
            ):
                return True
            return None

        message = "The original native window did not gain focus"
        if require_foreground:
            message = (
                "Windows did not grant the original native window foreground focus"
            )
        await _until(focused, timeout, message)

    async def close(self, *, timeout: float = 10) -> None:
        """Request a normal native close, then verify this renderer disappeared."""
        if self._owner._inspector is not None:
            await self._owner._window_action(
                self._target_id, self._window_id, self._handle, "close"
            )
        else:
            await self._require_original()
            user, handle, _ = self._windows_handle()
            user.PostMessageW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPARAM,
            ]
            if not user.PostMessageW(handle, 0x10, 0, 0):  # WM_CLOSE
                raise ElectronTestError(
                    "Could not post a close to the original native window"
                )

        async def closed():
            if not await self._owner._contains(self._target_id):
                return True
            return None

        await _until(closed, timeout, "The original native window did not close")


class ElectronTestApp:
    """An Electron child, its disposable profile, and its local SDK connections."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        browser: BrowserClient,
        inspector: CDPConnection,
        inspector_port: int,
    ):
        self._process = process
        self.browser = browser
        self._inspector: CDPConnection | None = inspector
        self._inspector_port = inspector_port

    @property
    def pid(self) -> int:
        return self._process.pid

    async def _inspect(self, expression: str):
        if self._inspector is None:
            raise ElectronTestError(
                "Native inspection is sealed for this Electron test"
            )
        try:
            result, error = await self._inspector.send(
                runtime.evaluate(expression, return_by_value=True, await_promise=True),
                _is_update=True,
                reconnect=False,
            )
        except ProtocolException:
            raise ElectronTestError(
                "The original Electron inspector is unavailable"
            ) from None
        if error is not None:
            raise ElectronTestError(
                "The original Electron process could not resolve native state"
            )
        return result.value

    async def _contains(self, target_id: str) -> bool:
        if self._process.returncode == 0:
            return False
        if self._process.returncode is not None:
            raise ElectronTestError("The original Electron process exited unexpectedly")
        connection = self.browser.connection
        assert connection is not None
        try:
            infos = await connection.send(target.get_targets(), reconnect=False)
        except ProtocolException:
            # The window server can close CDP just before the process exit
            # notification. Confirm the original process instead of reconnecting.
            try:
                exit_code = await asyncio.wait_for(self._process.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                raise ElectronTestError(
                    "The original Electron browser connection closed"
                ) from None
            if exit_code == 0:
                return False
            raise ElectronTestError(
                "The original Electron process exited unexpectedly"
            ) from None
        return any(info.target_id == target_id for info in infos)

    async def _window_action(
        self, target_id: str, window_id: int | None, handle: str | None, operation: str
    ):
        args = json.dumps([target_id, window_id, handle, operation])
        raw = await self._inspect(
            "(async ([expected,id,expectedHandle,operation])=>{"
            + _WINDOW_ACTION
            + "})("
            + args
            + ")"
        )
        if raw is None:
            raise ElectronTestError(
                "No unique native window matches the original renderer"
            )
        return raw

    async def window(self, tab: Tab) -> ElectronTestWindow:
        """Associate an owned renderer with its native window, regardless of URL."""
        if tab.browser is not self.browser:
            raise ElectronTestError("The tab does not belong to this Electron test")
        raw = await self._window_action(tab.target_id, None, None, "read")
        return ElectronTestWindow(self, tab, raw["id"], raw["handle"])

    async def seal_main(self) -> None:
        """Close the temporary main-process listener before a renderer sign-in."""
        if self._inspector is None:
            return
        await self._inspect(
            "void setImmediate(() => process.mainModule.require('node:inspector').close())"
        )
        await self._inspector.disconnect()
        self._inspector = None

        async def sealed():
            try:
                _, writer = await asyncio.open_connection(
                    "127.0.0.1", self._inspector_port
                )
            except ConnectionRefusedError:
                return True
            writer.close()
            await writer.wait_closed()
            return None

        await _until(sealed, 5, "The temporary Electron inspector did not close")

    async def wait_for_exit(self, *, timeout: float = 10) -> int:
        """Wait for the original child to exit without forcing termination."""
        return await asyncio.wait_for(self._process.wait(), timeout=timeout)


@asynccontextmanager
async def launch_electron_test(
    executable: str | Path, *, app: str | Path | None = None, timeout: float = 20
):
    """Launch a test Electron binary using a fresh profile and loopback endpoints.

    The binary must support an isolated --user-data-dir. Use app only with
    the Electron runtime and an explicit test fixture. Do not attach to an
    existing application process.
    """
    exe = Path(executable).resolve(strict=True)
    application = [] if app is None else [str(Path(app).resolve(strict=True))]
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "NODE_OPTIONS",
            "ELECTRON_RUN_AS_NODE",
        }
    }
    if active_scope() is not None:
        raise ElectronTestError(
            "Use a separate interactive Windows test session for Electron"
        )
    with TemporaryDirectory(prefix="adb-electron-") as folder:
        root = Path(folder)
        profile = root / "profile"
        profile.mkdir()
        log = root / "electron.log"
        process = browser = inspector = owned = None
        with log.open("xb") as output:

            async def spawn():
                nonlocal process
                process = await asyncio.create_subprocess_exec(
                    str(exe),
                    *application,
                    f"--user-data-dir={profile}",
                    "--no-register-protocol",
                    "--remote-debugging-address=127.0.0.1",
                    "--remote-debugging-port=0",
                    "--inspect=127.0.0.1:0",
                    env=env,
                    stdout=output,
                    stderr=output,
                )

            try:
                await settle(spawn())
                assert process is not None

                async def endpoints():
                    if process.returncode is not None:
                        raise ElectronTestError(
                            "The test Electron child exited during startup"
                        )
                    match = _INSPECTOR.search(log.read_bytes())
                    marker = profile / "DevToolsActivePort"
                    if match is None or not marker.is_file():
                        return None
                    values = marker.read_text(encoding="utf-8").splitlines()
                    if len(values) != 2 or not _BROWSER_PATH.fullmatch(values[1]):
                        return None
                    return match[1].decode(), int(match[2]), int(values[0]), values[1]

                node_url, inspector_port, chrome_port, chrome_path = await _until(
                    endpoints,
                    timeout,
                    "The owned Electron debugger endpoints did not become ready",
                )
                inspector = CDPConnection(node_url)
                await inspector.connect()
                info, error = await inspector.send(
                    runtime.evaluate(
                        "({pid:process.pid,profile:process.mainModule.require('electron').app.getPath('userData')})",
                        return_by_value=True,
                    ),
                    _is_update=True,
                    reconnect=False,
                )
                value = info.value
                if (
                    error is not None
                    or not isinstance(value, dict)
                    or value.get("pid") != process.pid
                    or not isinstance(value.get("profile"), str)
                    or Path(value["profile"]).resolve() != profile.resolve()
                ):
                    raise ElectronTestError(
                        "Could not verify the original Electron process and isolated profile"
                    )
                browser = await BrowserClient.connect(
                    "127.0.0.1",
                    chrome_port,
                    ws_url=f"ws://127.0.0.1:{chrome_port}{chrome_path}",
                )
                owned = ElectronTestApp(process, browser, inspector, inspector_port)
                yield owned
            finally:

                async def cleanup():
                    try:
                        if (
                            owned is not None
                            and owned._inspector is not None
                            and process.returncode is None
                        ):
                            try:
                                await owned._inspect(
                                    "void setImmediate(() => process.mainModule.require('electron').app.quit())"
                                )
                                await owned.wait_for_exit(timeout=3)
                            except (ElectronTestError, asyncio.TimeoutError):
                                logger.debug(
                                    "Owned Electron did not exit during graceful cleanup"
                                )
                        if browser is not None:
                            await browser.close()
                        if inspector is not None:
                            await inspector.disconnect()
                    finally:
                        if process is not None and process.returncode is None:
                            try:
                                process.terminate()
                            except ProcessLookupError:
                                pass
                            await asyncio.wait_for(process.wait(), timeout=5)

                await settle(cleanup())
