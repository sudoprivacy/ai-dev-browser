"""Private Chromium CDP transport for a worker that shares its network namespace.

There is one inherited socket per Chrome. Each SDK connection or page view gets
a distinct flattened CDP session, so their command counters remain independent.
Only the launcher can open these channels. There is no listener or discovery URL.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import secrets
import socket
import subprocess

import aiohttp

from ai_dev_browser.core._transport import CDPConnection, MAX_SIZE
from ai_dev_browser.core.browser import _with_lang_arg
from ai_dev_browser.core.chrome import launch_chrome
from ai_dev_browser.core.config import resolve_startup_timeout
from ai_dev_browser.core.connection import BrowserClient
from .cdp import CDP


@dataclass(frozen=True)
class _Endpoint:
    pipe: ChromePipe
    target: str | None = None

    async def open(self):
        return await self.pipe.attach(self.target)


class _Client(BrowserClient):
    def __init__(self, pipe):
        # Uncached, bound to this child for its entire lifetime.
        super().__init__("", 0)
        self._pipe = pipe
        self.connection = CDPConnection(_Endpoint(pipe))

    def _page_endpoint(self, tid):
        return _Endpoint(self._pipe, str(tid))


class _Channel:
    """The SDK consumes text frames, BrowserSession consumes aiohttp messages."""

    def __init__(self, pipe, sid):
        self.pipe, self.sid = pipe, sid
        self.frames = asyncio.Queue(maxsize=256)
        self.close_code = None
        self.children = set()

    def exception(self):
        return None

    async def send(self, message):
        await self.send_json(json.loads(message))

    async def send_json(self, value):
        sid = value.get("sessionId", self.sid)
        if self.close_code or (sid != self.sid and sid not in self.children):
            raise ConnectionError("Inactive browser channel")
        await self.pipe.send_json({**value, "sessionId": sid})

    async def recv(self):
        if self.close_code:
            raise ConnectionError("Browser channel closed")
        message = await self.frames.get()
        if message is None:
            raise ConnectionError("Browser channel closed")
        return message

    async def __aiter__(self):
        while not self.close_code:
            try:
                value = await self.recv()
            except ConnectionError:
                break
            yield aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, value, "")

    def finish(self):
        if self.close_code:
            return
        self.close_code = 1000
        for sid in (self.sid, *self.children):
            self.pipe.channels.pop(sid, None)
        while not self.frames.empty():
            self.frames.get_nowait()
        self.frames.put_nowait(None)

    async def close(self):
        if self.close_code:
            return
        self.finish()
        if not self.pipe.root.disconnected:
            with suppress(Exception):
                await self.pipe.root.call(
                    "Target.detachFromTarget", {"sessionId": self.sid}, timeout=2
                )


class ChromePipe:
    """Own Chrome until Browser.close or process failure, including failed startup."""

    def __init__(self, process, reader, writer):
        self.process, self.reader, self.writer = process, reader, writer
        self.channels = {}
        self.close_code = None
        self.root = CDP(self)
        self.client = _Client(self)
        self._starting = True

    @classmethod
    async def start(
        cls,
        profile,
        *,
        chrome_path,
        headless,
        extra_args,
        stealth,
        override_default_args,
        locale=None,
        display=None,
    ):
        parent, child = socket.socketpair()
        try:
            with child:
                process = launch_chrome(
                    chrome_path=chrome_path,
                    debug_socket=child.fileno(),
                    user_data_dir=profile,
                    headless=headless,
                    display=display,
                    extra_args=_with_lang_arg(extra_args, locale),
                    override_default_args={
                        **override_default_args,
                        "--no-startup-window": "",
                    },
                    start_url="",
                    silent_stderr=True,
                    stealth=stealth,
                )
            try:
                reader, writer = await asyncio.open_connection(
                    sock=parent, limit=MAX_SIZE
                )
            except BaseException:
                await _reap(process)
                raise
        except BaseException:
            parent.close()
            raise
        pipe = cls(process, reader, writer)
        try:
            await asyncio.wait_for(pipe._initialize(), resolve_startup_timeout())
            pipe._starting = False
            return pipe
        except BaseException:
            await pipe.stop()
            raise

    async def _initialize(self):
        # One deadline covers the first handshake and a usable blank page.
        await self.client.connection.connect()
        created = await self.root.call(
            "Target.createTarget", {"url": "about:blank"}, timeout=None
        )
        await self.client.update_targets()
        target = created["targetId"]
        if target not in {str(tab.target_id) for tab in self.client.tabs}:
            raise ConnectionError("No managed Chrome target")
        self.client._automation_target_id = target

    def identity(self):
        return {"session_id": secrets.token_hex(16), "pid": self.process.pid}

    def exception(self):
        return None

    async def attach(self, target):
        if target is None:
            # Reconnects keep the ordinary CDP command timeout.
            options = {"timeout": None} if self._starting else {}
            result = await self.root.call("Target.attachToBrowserTarget", **options)
        else:
            result = await self.root.call(
                "Target.attachToTarget", {"targetId": target, "flatten": True}
            )
        sid = result["sessionId"]
        if self.close_code or sid in self.channels:
            raise ConnectionError("Invalid browser session")
        channel = _Channel(self, sid)
        self.channels[sid] = channel
        return channel

    async def send_json(self, value):
        if self.close_code:
            raise ConnectionError("Browser pipe closed")
        self.writer.write(json.dumps(value, separators=(",", ":")).encode() + b"\0")
        await self.writer.drain()

    async def __aiter__(self):
        try:
            while not self.close_code:
                raw = (await self.reader.readuntil(b"\0"))[:-1]
                value = json.loads(raw)
                sid = value.get("sessionId")
                if value.get("method") == "Target.detachedFromTarget":
                    detached = value["params"]["sessionId"]
                    channel = self.channels.pop(detached, None)
                    if channel and detached == channel.sid:
                        channel.finish()
                    elif channel:
                        channel.children.discard(detached)
                if not sid:
                    yield aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, raw, "")
                    continue
                channel = self.channels.get(sid)
                if channel is None:
                    continue
                if value.get("method") == "Target.attachedToTarget":
                    nested = value["params"]["sessionId"]
                    if nested in self.channels:
                        raise ConnectionError("Conflicting browser session")
                    self.channels[nested] = channel
                    channel.children.add(nested)
                # Do not block every target behind one abandoned consumer.
                # A full queue closes the transport, never drops an input ACK.
                channel.frames.put_nowait(raw)
        finally:
            await self.close()

    async def close(self):
        self.close_code = 1000
        for channel in tuple(self.channels.values()):
            channel.finish()
        self.writer.close()

    async def stop(self):
        try:
            if not self.root.disconnected:
                with suppress(Exception):
                    await self.root.call("Browser.close", timeout=3)
            await self.root.close()
        finally:
            await _reap(self.process)


async def _reap(process):
    for signal in (process.terminate, process.kill):
        try:
            await asyncio.to_thread(process.wait, timeout=3)
            return
        except subprocess.TimeoutExpired:
            signal()
    await asyncio.to_thread(process.wait, timeout=3)
