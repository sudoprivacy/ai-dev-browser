"""File I/O from one browser must not stop another owner's control loop."""

import asyncio
import threading

import pytest

from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.worker import Worker
from test_worker_file_context_fences import managed
from test_worker_host_authorization import CurrentAccess, serving, with_page, worker_at


def hold_disk(monkeypatch, files, operation):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    released = threading.Event()
    method = getattr(files, operation)

    def held(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        # A bounded wait makes the original synchronous implementation fail
        # deterministically rather than hanging the test process.
        if not released.wait(2):
            raise AssertionError("file I/O blocked the browser event loop")
        return method(*args, **kwargs)

    monkeypatch.setattr(files, operation, held)
    return started, released


@pytest.mark.parametrize("source", ["host", "agent", "upload"])
async def test_other_browser_can_take_control_during_file_io(
    tmp_path, monkeypatch, source
):
    worker, access = await managed(tmp_path / "first")
    peer = Worker(tmp_path / "peer", "host", "ai")
    started, release = hold_disk(
        monkeypatch,
        worker.files,
        "receive" if source == "upload" else "collect_downloads",
    )
    if source == "upload":
        control = worker.control
        operation = worker.receive_file(
            control.controller,
            control.epoch,
            control.target_epoch,
            "note",
            b"hello",
            before_effect=access.check,
        )
    elif source == "agent":
        operation = worker.agent({"kind": "state"})
    else:
        operation = worker.state()
    pending = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert (await asyncio.wait_for(peer.control.take("operator"), 1))[
            "state"
        ] == "human"
        assert not pending.done()
    finally:
        release.set()
        await pending
    if source == "upload":
        assert worker.files.path(pending.result()["id"]).read_bytes() == b"hello"


async def test_queued_file_write_revalidates_after_download_scan(tmp_path, monkeypatch):
    worker, access = await managed(tmp_path)
    started, release = hold_disk(monkeypatch, worker.files, "collect_downloads")
    scan = asyncio.create_task(worker.state())
    try:
        await asyncio.wait_for(started.wait(), 3)
        control = worker.control
        write = asyncio.create_task(
            worker.receive_file(
                control.controller,
                control.epoch,
                control.target_epoch,
                "late",
                b"no",
                before_effect=access.check,
            )
        )
        await asyncio.sleep(0)
        access.allowed = False
        scan.cancel()
        await asyncio.sleep(0)
        assert not write.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await scan
    with pytest.raises(ControlError, match="browser_authorization_denied"):
        await write
    assert len(worker.files._index) == 1


async def test_agent_loses_receipt_if_grant_changes_during_final_scan(
    tmp_path, monkeypatch
):
    worker, access = worker_at(tmp_path), CurrentAccess()
    effects = await with_page(worker)
    control = worker.control
    await control.give_back(control.controller, lambda: asyncio.sleep(0))

    async def authorize(request, action):
        return access.check

    started, release = hold_disk(monkeypatch, worker.files, "collect_downloads")
    async with serving(worker, agent_authorization=authorize) as (http, origin):
        request = asyncio.create_task(
            http.post(
                origin + "/agent",
                headers={"Authorization": "Bearer " + worker.ai_token},
                json={
                    "kind": "reload",
                    "controlEpoch": control.epoch,
                    "targetEpoch": control.target_epoch,
                },
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 3)
            access.allowed = False
        finally:
            release.set()
        async with await request as response:
            assert response.status == 409
            assert (await response.json()) == {"error": "browser_authorization_denied"}
    assert effects == ["Page.reload"]
