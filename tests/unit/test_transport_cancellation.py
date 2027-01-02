"""Cancelling a viewer must not cancel the shared CDP reader."""

import asyncio
import json

import pytest
from websockets.asyncio.server import serve

from ai_dev_browser.cdp import target
from ai_dev_browser.core._transport import CDPConnection


@pytest.mark.asyncio
@pytest.mark.parametrize("late_error", [False, True])
async def test_cancelled_viewer_releases_only_its_transaction(late_error):
    arrived = asyncio.Event()
    release = asyncio.Event()

    async def server(ws):
        first = json.loads(await ws.recv())
        arrived.set()
        await release.wait()
        second = json.loads(await ws.recv())
        result = {"result": {"targetInfos": []}}
        late = {"error": {"code": -1, "message": "closed"}} if late_error else result
        await ws.send(json.dumps({"id": first["id"], **late}))
        await ws.send(json.dumps({"id": second["id"], **result}))
        await ws.wait_closed()

    async with serve(server, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        connection = CDPConnection(f"ws://127.0.0.1:{port}/")
        await connection.connect()
        original_reader = connection._listener_task
        try:
            first = asyncio.create_task(connection.send(target.get_targets()))
            await asyncio.wait_for(arrived.wait(), 3)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            release.set()
            assert (
                await asyncio.wait_for(connection.send(target.get_targets()), 3) == []
            )
            assert not connection._pending
            assert not original_reader.done()
            assert connection._listener_task is original_reader
        finally:
            release.set()
            await connection.disconnect()
            await asyncio.gather(original_reader, return_exceptions=True)
