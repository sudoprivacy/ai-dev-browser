"""Configured wire support is discovery metadata, never a grant/Ready claim."""

import aiohttp
from aiohttp import web
import pytest

from ai_dev_browser.remote.worker import application
from test_worker_host_input_http import setup, VIEWER, cleanup


@pytest.mark.parametrize("journal", [False, True])
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("replay", [False, True])
async def test_protocols_follow_actual_server_configuration_without_allocating_native(
    tmp_path, journal, host, replay
):
    f = await setup(tmp_path, configured=journal)
    original_assertions = f.access.assertions

    async def resolve(*args):
        raise AssertionError("discovery must not resolve/admit replay")

    app = application(
        f.worker,
        host_authorization=f.access if host else None,
        replay_operations=resolve if replay else None,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    origin = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
    try:
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer host-fixture"}
        ) as http:
            async with http.get(origin + "/binding") as response:
                assert response.status == 200
                result = await response.json()
        assert result["hostProtocols"] == {
            "version": 1,
            "hostAuthorization": host,
            "inputJournal": journal and host,
            "inputCleanup": journal,
            "checkedReplay": replay and host,
            "recordingCapture": False,
        }
        assert not f.effects and f.access.assertions == original_assertions
        assert not f.worker.replays.runs
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("missing", [None, "host", "sink", "reconcile", "events"])
async def test_recording_capture_requires_every_installed_port(tmp_path, missing):
    f = await setup(tmp_path)

    async def unused(*args):
        raise AssertionError("Discovery must never execute a recording port")

    runner = web.AppRunner(
        application(
            f.worker,
            host_authorization=unused if missing != "host" else None,
            recording_sink=unused if missing != "sink" else None,
            recording_reconcile=unused if missing != "reconcile" else None,
            recording_event_sink=unused if missing != "events" else None,
        )
    )
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    origin = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
    try:
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer host-fixture"}
        ) as http:
            async with http.get(origin + "/binding") as response:
                assert response.status == 200
                result = await response.json()
        assert result["hostProtocols"]["recordingCapture"] is (missing is None)
        assert not f.effects
    finally:
        await runner.cleanup()


async def test_cleanup_protocol_does_not_depend_on_a_new_human_read_provider(tmp_path):
    f = await setup(tmp_path)
    await f.worker.host_input.perform(
        "user-original",
        VIEWER,
        f.worker.control.epoch,
        f.worker.control.target_epoch,
        {"type": "keydown", "key": "a", "code": "KeyA", "modifiers": 2},
        before_effect=f.access.check,
    )
    f.access.allowed = False
    runner = web.AppRunner(application(f.worker))
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    origin = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
    try:
        async with aiohttp.ClientSession(
            headers={"Authorization": "Bearer host-fixture"}
        ) as http:
            async with http.get(origin + "/binding") as response:
                result = await response.json()
            assert result["hostProtocols"]["inputJournal"] is False
            assert result["hostProtocols"]["inputCleanup"] is True
            async with http.post(origin + "/input/cleanup", json=cleanup()) as response:
                assert response.status == 200 and await response.json() == {
                    "released": True
                }
        assert not f.journal
        assert [p["type"] for _, p in f.effects] == ["rawKeyDown", "keyUp"]
    finally:
        await runner.cleanup()
