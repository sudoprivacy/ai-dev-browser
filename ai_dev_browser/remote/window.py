"""Pixels and trusted input for a host-owned isolated X11 browser display."""

import asyncio
import base64
import errno
import io
import math
import os
import re
import shutil
import socket
import stat
from contextlib import suppress
from pathlib import Path

from PIL import ImageGrab

from .page import drag_points


def _drop_socket_link(fd):
    # Xvfb removed the public name on a normal close (or rebound it on
    # restart). Only the private reference to the old inode remains.
    with suppress(OSError):
        old = os.stat(".x11-link", dir_fd=fd, follow_symlinks=False)
        if stat.S_ISSOCK(old.st_mode) and old.st_nlink == 1:
            os.unlink(".x11-link", dir_fd=fd)


def _record_private_socket(number, fd, root=Path("/tmp")):
    """Keep a reference to the exact X server socket inside its locked directory."""
    endpoint = root / ".X11-unix" / f"X{number}"
    # Filesystems without socket links remain usable. After a crash the next
    # reservation skips any socket whose ownership it cannot prove.
    _drop_socket_link(fd)
    with suppress(OSError):
        if stat.S_ISSOCK(endpoint.lstat().st_mode):
            os.link(endpoint, ".x11-link", dst_dir_fd=fd, follow_symlinks=False)


def _stopped_private_socket(endpoint, fd):
    # An orphan X server may still be alive after its parent lost the flock.
    # Never unlink the public path. Xvfb binds it itself on the next launch.
    try:
        saved = os.stat(".x11-link", dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISSOCK(saved.st_mode) or saved.st_uid != os.geteuid():
            return False
        if not os.path.samestat(saved, endpoint.lstat()):
            return False
        with socket.socket(socket.AF_UNIX) as probe:
            probe.setblocking(False)
            return probe.connect_ex(os.fspath(endpoint)) == errno.ECONNREFUSED
    except OSError:
        return False


def _reserve_private_display(root=Path("/tmp")):
    """Keep one filesystem-only X server per number across worker processes.

    With the abstract listener disabled, Xvfb -displayfd can unlink a live
    filesystem socket and reuse its number. Keep the lock inode in the same
    temporary filesystem as X11. Only the open descriptor carries ownership.
    """
    import fcntl

    # Xtrans treats EEXIST as fatal when two Xvfb processes create the
    # socket directory concurrently on the first use of an empty volume.
    sockets = root / ".X11-unix"
    sockets.mkdir(mode=0o700, exist_ok=True)
    directory = sockets.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid not in (0, os.geteuid()):
        raise RuntimeError("Untrusted private X socket directory")
    for number in range(100, 356):
        path = root / f".adb-X{number}"
        try:
            path.mkdir(mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except (FileExistsError, NotADirectoryError, PermissionError):
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owner = os.fstat(fd)
            endpoint = sockets / f"X{number}"
            if (
                owner.st_uid == os.geteuid()
                # An fsGroup volume propagates setgid to child directories.
                # It controls group inheritance without granting group access.
                and stat.S_IMODE(owner.st_mode) in (0o700, 0o2700)
                and not os.path.lexists(root / f".X{number}-lock")
                and (
                    not os.path.lexists(endpoint)
                    or _stopped_private_socket(endpoint, fd)
                )
            ):
                return number, fd
        except BlockingIOError:
            pass
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
    raise RuntimeError("No private X display available")


class XDisplay:
    """Own a headful display and its window manager, with no public listener.

    Hosts create this only for headful Chrome and keep it until Chrome stops.
    It manages keyboard focus and native windows; viewers do not own its life.
    """

    def __init__(self, width=1280, height=900, *, private=False):
        if os.name != "posix" or any(
            not shutil.which(tool) for tool in ("Xvfb", "openbox", "xprop")
        ):
            raise ValueError("Headful display requires Xvfb, openbox and xprop")
        if not 320 <= width <= 8192 or not 240 <= height <= 8192:
            raise ValueError("Invalid display dimensions")
        self.width, self.height = width, height
        self.private = private
        self.server = self.manager = None
        self.display = None
        self._display_fd = None
        self._manager_reader = None
        self._manager_output = b""

    async def start(self):
        if self.server:
            if self.server.returncode is not None:
                raise RuntimeError("Owned display disconnected")
            return self.display
        self._manager_output = b""
        try:
            requested = None
            if self.private:
                requested, self._display_fd = _reserve_private_display()
            self.server = await asyncio.create_subprocess_exec(
                "Xvfb",
                *([f":{requested}"] if self.private else []),
                "-displayfd",
                "1",
                "-screen",
                "0",
                f"{self.width}x{self.height}x24",
                "-nolisten",
                "tcp",
                # On Linux, "local" selects the abstract socket visible across
                # the Pod. Keep the socket in the worker's own /tmp mount.
                *(["-nolisten", "local"] if self.private else []),
                # Readiness probes may be the first and last X client before
                # Openbox connects. Keep this owned server generation alive
                # across that gap; close() owns its complete lifetime.
                "-noreset",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            number = (
                (await asyncio.wait_for(self.server.stdout.readline(), 10))
                .decode()
                .strip()
            )
            if not re.fullmatch(r"\d+", number) or (
                self.private and number != str(requested)
            ):
                raise RuntimeError("Owned display did not start")
            if self.private:
                _record_private_socket(requested, self._display_fd)
            self.display = ":" + number
            self.manager = await asyncio.create_subprocess_exec(
                "openbox",
                "--sm-disable",
                env={**os.environ, "DISPLAY": self.display},
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )

            async def drain_manager():
                while chunk := await self.manager.stdout.read(1024):
                    self._manager_output = (self._manager_output + chunk)[-4096:]

            self._manager_reader = asyncio.create_task(drain_manager())
            probe_result = "not probed"
            deadline = asyncio.get_running_loop().time() + 10
            while self.manager.returncode is None:
                probe = await asyncio.create_subprocess_exec(
                    "xprop",
                    "-display",
                    self.display,
                    "-root",
                    "_NET_SUPPORTING_WM_CHECK",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                try:
                    output, error = await asyncio.wait_for(probe.communicate(), 2)
                    probe_result = repr((probe.returncode, output[-512:], error[-512:]))
                finally:
                    if probe.returncode is None:
                        probe.kill()
                        await probe.wait()
                if b"window id #" in output:
                    return self.display
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.05)
            if self.manager.returncode is not None:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(self._manager_reader), 0.5)
            raise RuntimeError(
                f"Owned window manager did not start: display={self.display}, "
                f"server_exit={self.server.returncode}, manager_exit={self.manager.returncode}, "
                f"probe={probe_result}, output={self._manager_output.decode(errors='replace')}"
            )
        except BaseException:
            await self.close()
            raise

    async def close(self):
        for process in (self.manager, self.server):
            if process and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except TimeoutError:
                    process.kill()
                    await process.wait()
        if self._display_fd is not None:
            _drop_socket_link(self._display_fd)
            os.close(self._display_fd)
            self._display_fd = None
        if self._manager_reader:
            await self._manager_reader
            self._manager_reader = None
        self.server = self.manager = self.display = None


class WindowView:
    """Share Chrome UI using the same frame/input surface as a page view.

    The host creates an isolated X display, authenticates callers and holds a
    browser control lease around every call. This adapter owns no Chrome,
    display server, profile or public port. It never captures the user's local
    desktop or automatically replays input.
    """

    def __init__(self, *, display, quality=65, max_text=512):
        if os.name != "posix" or not re.fullmatch(r":\d+(?:\.\d+)?", display or ""):
            raise ValueError("An isolated local X11 display is required")
        if not 0 <= quality <= 100 or max_text <= 0 or not shutil.which("xdotool"):
            raise ValueError("Window view requires valid limits and xdotool")
        self.display, self.quality, self.max_text = display, quality, max_text
        self.width = self.height = 0
        self._clipboard = None
        self._clipboard_reader = None

    async def capture(self):
        def grab():
            image = ImageGrab.grab(xdisplay=self.display)
            encoded = io.BytesIO()
            image.convert("RGB").save(encoded, format="JPEG", quality=self.quality)
            return {
                "data": base64.b64encode(encoded.getvalue()).decode("ascii"),
                "width": image.width,
                "height": image.height,
            }

        frame = await asyncio.to_thread(grab)
        self.width, self.height = frame["width"], frame["height"]
        return frame

    async def _run(self, *args, text=None):
        process = await asyncio.create_subprocess_exec(
            "xdotool",
            *args,
            env={**os.environ, "DISPLAY": self.display},
            stdin=asyncio.subprocess.PIPE
            if text is not None
            else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(
                process.communicate(text.encode("utf-8") if text is not None else None),
                max(5, len(text) * 0.03 + 3) if text is not None else 5,
            )
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        if process.returncode:
            raise RuntimeError("Window input failed; input was not replayed")

    async def _paste(self, text):
        # Only this host-owned X display is touched. Unicode keyboard mapping
        # changes can race Chrome's key processing and drop characters. A
        # native paste sends the exact UTF-8 bytes in one selection transfer.
        if not shutil.which("xclip"):
            raise RuntimeError("Native Unicode input requires xclip")
        process = await asyncio.create_subprocess_exec(
            "xclip",
            "-selection",
            "clipboard",
            "-in",
            "-loops",
            "0",
            "-verbose",
            env={**os.environ, "DISPLAY": self.display, "LC_ALL": "C.UTF-8"},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            process.stdin.write(text.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()
            await process.stdin.wait_closed()

            async def ready():
                while True:
                    line = await process.stderr.readline()
                    if not line:
                        raise RuntimeError("Native clipboard did not become ready")
                    if b"Waiting for selection requests" in line:
                        return

            await asyncio.wait_for(ready(), 5)
            previous, previous_reader = self._clipboard, self._clipboard_reader
            self._clipboard = process

            async def drain():
                while await process.stderr.read(4096):
                    pass

            self._clipboard_reader = asyncio.create_task(drain())
            await self._close_clipboard(previous, previous_reader)
            await self._run("key", "--clearmodifiers", "ctrl+v")
            # Chrome also reads the selection proactively. Retain ownership
            # until the next text or viewer close, so that such a read cannot
            # consume the clipboard before the actual paste arrives.
            if process.returncode is not None:
                raise RuntimeError("Native clipboard closed; no input was replayed")
        except BaseException:
            if self._clipboard is process:
                await self.close()
            else:
                await self._close_clipboard(process, None)
            raise

    @staticmethod
    async def _close_clipboard(process, reader):
        if process and process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if reader:
            await reader

    async def close(self):
        process, self._clipboard = self._clipboard, None
        reader, self._clipboard_reader = self._clipboard_reader, None
        await self._close_clipboard(process, reader)

    async def press(self, point):
        await self._run(
            "mousemove",
            str(round(point["x"])),
            str(round(point["y"])),
            "mousedown",
            "1",
            "sleep",
            "0.05",
        )

    async def move(self, point):
        await self._run("mousemove", str(round(point["x"])), str(round(point["y"])))

    async def release(self):
        await self._run("mouseup", "1")

    async def input(self, event):
        if not isinstance(event, dict):
            return False
        kind = event.get("kind")
        if kind == "drag":
            points = drag_points(event, self.width, self.height)
            if points is None:
                return False
            first = points[0]
            try:
                # Give Chrome time to process the native press and successive
                # motion events. An unpaced X11 batch can collapse to one move,
                # which only arms the drag threshold in canvas applications.
                await self._run(
                    "mousemove",
                    str(round(first["x"])),
                    str(round(first["y"])),
                    "mousedown",
                    "1",
                    "sleep",
                    "0.05",
                )
                moves = []
                for point in points[1:]:
                    moves.extend(
                        [
                            "mousemove",
                            str(round(point["x"])),
                            str(round(point["y"])),
                            "sleep",
                            "0.01",
                        ]
                    )
                await self._run(*moves)
            finally:
                await self._run("mouseup", "1")
            return True
        if kind in ("click", "wheel"):
            try:
                if any(isinstance(event.get(key), bool) for key in ("x", "y")):
                    return False
                x, y = float(event.get("x", -1)), float(event.get("y", -1))
            except (TypeError, ValueError, OverflowError):
                return False
            if not (
                math.isfinite(x)
                and math.isfinite(y)
                and 0 <= x < self.width
                and 0 <= y < self.height
            ):
                return False
            if kind == "click":
                await self._run("mousemove", str(round(x)), str(round(y)), "click", "1")
            else:
                try:
                    delta = float(event.get("dy", 0))
                except (TypeError, ValueError, OverflowError):
                    return False
                if not math.isfinite(delta):
                    return False
                if delta:
                    await self._run(
                        "mousemove",
                        str(round(x)),
                        str(round(y)),
                        "click",
                        "--repeat",
                        str(min(8, max(1, round(abs(delta) / 80)))),
                        "4" if delta < 0 else "5",
                    )
            return True
        if kind in ("text", "paste"):
            text = event.get("text")
            if (
                not isinstance(text, str)
                or not 0 < len(text) <= (8192 if kind == "paste" else self.max_text)
                or any(
                    ord(char) < 32 and (kind != "paste" or char not in "\n\r\t")
                    for char in text
                )
            ):
                return False
            if kind == "paste" or not text.isascii():
                await self._paste(text)
                return True
            # Stdin keeps passwords out of process arguments.
            await self._run(
                "type",
                "--clearmodifiers",
                "--delay",
                "1",
                "--file",
                "-",
                text=text,
            )
            return True
        if kind == "key":
            keys = {
                "Tab": "Tab",
                "Enter": "Return",
                "Backspace": "BackSpace",
                "Delete": "Delete",
                "Escape": "Escape",
                "ArrowLeft": "Left",
                "ArrowRight": "Right",
                "ArrowUp": "Up",
                "ArrowDown": "Down",
                "Home": "Home",
                "End": "End",
                "SelectAll": "ctrl+a",
                "AddressBar": "ctrl+l",
                "NewTab": "ctrl+t",
                "NextTab": "ctrl+Tab",
                "PreviousTab": "ctrl+shift+Tab",
                "CloseTab": "ctrl+w",
            }
            key = keys.get(event.get("key"))
            if key:
                await self._run(
                    "key",
                    "--clearmodifiers",
                    "shift+" + key if event.get("shift") else key,
                )
                return True
        return False
