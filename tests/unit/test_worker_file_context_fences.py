"""Original Worker TCP and filesystem effects; page/grant actors are fixtures."""

import asyncio
import hashlib
import json
from copy import copy
from urllib.parse import quote, unquote

import pytest
from test_worker_file_context import headers
from test_worker_host_authorization import (
    CurrentAccess,
    serving,
    with_page,
    worker_at,
)

from ai_dev_browser.remote.files import BrowserFiles


def stored_bytes(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for store in (root / "files", root / "foreign-files")
        for path in store.rglob("*")
        if path.is_file()
    }


async def managed(tmp_path):
    worker, access = worker_at(tmp_path), CurrentAccess()
    await with_page(worker)
    worker.session.files = worker.files
    worker.files.receive("retained.txt", b"previous owned content")
    return worker, access


def withdraw_store(worker, change):
    if change == "personal":
        worker.personal_reference = {"sessionId": "personal", "profileId": "profile"}
        worker.session.files = None
    elif change == "closed":
        worker.session = None
        worker.browser = None
    elif change == "missing":
        worker.session.files = None
    else:
        assert change == "foreign"
        worker.session.files = BrowserFiles(worker.root / "foreign-files")


@pytest.mark.parametrize("change", ["personal", "closed", "missing", "foreign"])
async def test_queued_upload_rechecks_current_original_store_after_operation_wait(
    tmp_path, change
):
    worker, access = await managed(tmp_path)
    entered = asyncio.Event()
    original = worker.control.run

    async def queued(*args, **kwargs):
        entered.set()
        return await original(*args, **kwargs)

    worker.control.run = queued
    async with serving(worker, host_authorization=access) as (http, origin):
        async with worker.control._operations:
            pending = asyncio.create_task(
                http.post(
                    origin + "/files/receive",
                    data=b"late bytes",
                    headers=headers(worker),
                )
            )
            await asyncio.wait_for(entered.wait(), 3)
            withdraw_store(worker, change)
            original_control = worker.control.snapshot()
            before = stored_bytes(tmp_path)
        async with await asyncio.wait_for(pending, 3) as response:
            assert response.status == 409
            assert await response.json() == {
                "error": "browser_file_transfer_not_supported"
            }
        assert stored_bytes(tmp_path) == before
        assert worker.control.snapshot() == original_control


@pytest.mark.parametrize("change", ["grant", "epoch", "controller"])
async def test_queued_upload_still_rechecks_original_authority_and_version(
    tmp_path, change
):
    worker, access = await managed(tmp_path)
    entered = asyncio.Event()
    original = worker.control.run

    async def queued(*args, **kwargs):
        entered.set()
        return await original(*args, **kwargs)

    worker.control.run = queued
    async with serving(worker, host_authorization=access) as (http, origin):
        async with worker.control._operations:
            pending = asyncio.create_task(
                http.post(
                    origin + "/files/receive",
                    data=b"queued bytes",
                    headers=headers(worker),
                )
            )
            await asyncio.wait_for(entered.wait(), 3)
            if change == "grant":
                access.allowed = False
            elif change == "epoch":
                worker.control.target_epoch += 1
            else:
                worker.control.controller = "user-other"
            before = stored_bytes(tmp_path)
        async with await asyncio.wait_for(pending, 3) as response:
            assert response.status == 409
            assert await response.json() == {
                "error": {
                    "grant": "browser_authorization_denied",
                    "epoch": "stale_browser_operation",
                    "controller": "browser_control_not_owned",
                }[change]
            }
        assert stored_bytes(tmp_path) == before


@pytest.mark.parametrize("change", ["personal", "closed", "foreign"])
async def test_upload_body_wait_does_not_freeze_old_managed_file_context(
    tmp_path, change
):
    worker, access = await managed(tmp_path)
    release = asyncio.Event()

    async def body():
        yield b"first bytes"
        await release.wait()
        yield b"last bytes"

    async with serving(worker, host_authorization=access) as (http, origin):
        pending = asyncio.create_task(
            http.post(origin + "/files/receive", data=body(), headers=headers(worker))
        )
        await asyncio.wait_for(access.created.wait(), 3)
        withdraw_store(worker, change)
        before = stored_bytes(tmp_path)
        release.set()
        async with await asyncio.wait_for(pending, 3) as response:
            assert response.status == 409
            assert await response.json() == {
                "error": "browser_file_transfer_not_supported"
            }
        assert stored_bytes(tmp_path) == before


@pytest.mark.parametrize("change", ["none", "session", "store", "initially-unbound"])
async def test_upload_body_stays_bound_to_original_session_and_store(tmp_path, change):
    worker, access = await managed(tmp_path)
    original_store = worker.files
    if change == "initially-unbound":
        worker.session.files = None
    first_chunk, release = asyncio.Event(), asyncio.Event()
    check = access.check

    async def check_body():
        await check()
        if access.assertions == 2:
            first_chunk.set()

    access.check = check_body

    async def body():
        yield b"first bytes"
        await release.wait()
        yield b"last bytes"

    async with serving(worker, host_authorization=access) as (http, origin):
        pending = asyncio.create_task(
            http.post(origin + "/files/receive", data=body(), headers=headers(worker))
        )
        body_wait = asyncio.create_task(first_chunk.wait())
        before = stored_bytes(tmp_path)
        original_control = worker.control.snapshot()
        try:
            done, _ = await asyncio.wait(
                {pending, body_wait}, timeout=3, return_when=asyncio.FIRST_COMPLETED
            )
            assert done, "neither upload body nor refusal observed"
            if pending in done:
                assert change == "initially-unbound"
            elif change == "session":
                worker.session = copy(worker.session)
            elif change == "store":
                worker.files = BrowserFiles(tmp_path / "foreign-files")
                worker.session.files = worker.files
            elif change == "initially-unbound":
                worker.session.files = original_store
            release.set()
            async with await asyncio.wait_for(pending, 3) as response:
                value = await response.json()
                if change == "none":
                    assert response.status == 200
                    assert original_store.path(value["file"]["id"]).read_bytes() == (
                        b"first byteslast bytes"
                    )
                else:
                    assert response.status == 409
                    assert value == {"error": "browser_file_transfer_not_supported"}
                    assert stored_bytes(tmp_path) == before
            assert worker.control.snapshot() == original_control
        finally:
            release.set()
            for task in (body_wait, pending):
                if not task.done():
                    task.cancel()
            await asyncio.gather(body_wait, pending, return_exceptions=True)


@pytest.mark.parametrize("change", ["missing", "foreign"])
async def test_other_session_store_cannot_stage_into_original_worker_store(
    tmp_path, change
):
    worker, access = await managed(tmp_path)
    withdraw_store(worker, change)
    before = stored_bytes(tmp_path)
    async with serving(worker, host_authorization=access) as (http, origin):
        async with http.post(
            origin + "/files/receive", data=b"wrong store", headers=headers(worker)
        ) as response:
            assert response.status == 409
            assert await response.json() == {
                "error": "browser_file_transfer_not_supported"
            }
        assert stored_bytes(tmp_path) == before


@pytest.mark.parametrize("context", ["personal", "closed"])
async def test_authorized_retained_download_does_not_require_upload_context(
    tmp_path, context
):
    worker, access = await managed(tmp_path)
    payload = b"retained original download"
    (worker.files.downloads / "original.txt").write_bytes(payload)
    assert not worker.files.collect_downloads(settle_seconds=0)
    item = worker.files.collect_downloads(settle_seconds=0)[0]
    withdraw_store(worker, context)
    request_headers = headers(worker)
    original = json.loads(unquote(request_headers["X-ADB-Browser-Context"]))
    original["fileId"] = item["id"]
    request_headers["X-ADB-Browser-Context"] = quote(json.dumps(original))
    before = stored_bytes(tmp_path)
    async with serving(worker, host_authorization=access) as (http, origin):
        async with http.post(
            origin + "/files/read", headers=request_headers
        ) as response:
            assert response.status == 200 and await response.read() == payload
        assert access.observed[-1][2]["kind"] == "read-file"
        assert stored_bytes(tmp_path) == before


async def test_post_write_authority_loss_withholds_reply_without_repeating_file(
    tmp_path,
):
    worker, access = await managed(tmp_path)
    original = worker.files.receive
    writes = []

    def write_then_withdraw(name, data):
        result = original(name, data)
        writes.append(result)
        access.allowed = False
        return result

    worker.files.receive = write_then_withdraw
    async with serving(worker, host_authorization=access) as (http, origin):
        async with http.post(
            origin + "/files/receive", data=b"accepted once", headers=headers(worker)
        ) as response:
            assert response.status == 409
            assert await response.json() == {"error": "browser_authorization_denied"}
        assert len(writes) == 1
        assert worker.files.path(writes[0]["id"]).read_bytes() == b"accepted once"
        assert len(worker.files._index) == 2
