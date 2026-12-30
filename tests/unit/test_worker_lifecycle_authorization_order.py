"""Original AI barrier timing and authorization before accepted-work cleanup."""

import asyncio

import pytest

from ai_dev_browser.remote.control import ControlError, check_effect_authorization
from ai_dev_browser.remote.worker import Worker
from test_worker_checked_replay_http import action, post, replay_fixture, running


async def test_ordinary_ai_launch_does_not_check_current_before_lifecycle_barrier(
    tmp_path,
):
    worker = Worker(
        tmp_path, "host", "ai", display_mode="native", require_agent_authorization=True
    )
    checks, launches = [], []

    async def current():
        checks.append("current")

    async def launch(intent, actor, *, before_effect):
        await check_effect_authorization(before_effect)
        launches.append(actor)

    worker._start_browser = launch
    await worker.lifecycle.acquire()
    starting = asyncio.create_task(
        worker.start(
            {"isHeadless": True, "transport": "cdp"}, "ai", before_effect=current
        )
    )
    try:

        async def waiting():
            while worker.lifecycle_changes != 1:
                await asyncio.sleep(0)

        await asyncio.wait_for(waiting(), 3)
        assert not checks and not launches
    finally:
        worker.lifecycle.release()
    await asyncio.wait_for(starting, 3)
    assert checks and launches == ["ai"]
    await worker.close()


@pytest.mark.parametrize("kind", ["start", "stop"])
async def test_direct_ai_denial_precedes_retiring_an_accepted_original_replay(
    tmp_path, kind
):
    f = await replay_fixture(tmp_path)
    f.state["hold_effect"] = True
    async with running(f) as (http, origin):
        replay = asyncio.create_task(post(http, origin, action(f)))
        await asyncio.wait_for(f.effect_entered.wait(), 3)
        original = f.worker.session
        run = next(iter(f.worker.replays.runs.values()))
        f.access.allowed = False
        intent = {
            "kind": kind,
            "isHeadless": True,
            "transport": "cdp",
            "controlEpoch": f.worker.control.epoch,
            "targetEpoch": f.worker.control.target_epoch,
        }
        try:
            with pytest.raises(ControlError, match="^browser_authorization_denied$"):
                if kind == "start":
                    await f.worker.start(intent, "ai", before_effect=f.access.check)
                else:
                    await f.worker.lifecycle_action(
                        "ai", intent, before_effect=f.access.check
                    )
            assert not run.stop_requested and not run.finished
            assert f.worker.session is original and f.op.submissions == 1
        finally:
            f.access.allowed = True
            f.effect_release.set()
            outcome = await asyncio.wait_for(
                asyncio.gather(replay, return_exceptions=True), 3
            )
        assert not isinstance(outcome[0], BaseException)
        assert (
            outcome[0]["status"] == "passed" and f.op.submissions == len(f.effects) == 1
        )
