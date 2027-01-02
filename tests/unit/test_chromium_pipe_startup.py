"""The private transport must share the SDK's cold-start budget."""

import asyncio
import os
import socket
from unittest.mock import Mock

import pytest

from ai_dev_browser.core.config import STARTUP_TIMEOUT_ENV
from ai_dev_browser.remote import chromium_pipe as pipe


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.name != "posix", reason="POSIX pipe"),
]


@pytest.fixture
def chrome(monkeypatch):
    process = Mock()
    peers = []

    def launch(**kwargs):
        peers.append(socket.socket(fileno=os.dup(kwargs["debug_socket"])))
        return process

    monkeypatch.setattr(pipe, "launch_chrome", launch)
    try:
        yield process
    finally:
        for peer in peers:
            peer.close()


async def start(tmp_path):
    return await pipe.ChromePipe.start(
        tmp_path,
        chrome_path="unused",
        headless=True,
        extra_args=[],
        stealth=False,
        override_default_args={},
    )


@pytest.mark.parametrize("stall", ["attach", "create", "discover"])
async def test_stalled_startup_reaps_child(monkeypatch, chrome, tmp_path, stall):
    monkeypatch.setenv(STARTUP_TIMEOUT_ENV, "0.05")
    waiting = asyncio.Event()

    async def step(name):
        if name == stall:
            waiting.set()
            await asyncio.Event().wait()

    async def call(self, method, params=None, **kwargs):
        if method == "Target.attachToBrowserTarget":
            await step("attach")
            return {"sessionId": "browser"}
        if method == "Target.createTarget":
            await step("create")
            return {"targetId": "page"}
        assert method == "Browser.close"

    async def update_targets(self):
        await step("discover")

    monkeypatch.setattr(pipe.CDP, "call", call)
    monkeypatch.setattr(pipe._Client, "update_targets", update_targets)
    task = asyncio.create_task(start(tmp_path))
    try:
        done, _ = await asyncio.wait({task}, timeout=2)
        assert task in done, "private transport ignored startup deadline"
        with pytest.raises(asyncio.TimeoutError):
            await task
        assert waiting.is_set()
        chrome.wait.assert_called_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
