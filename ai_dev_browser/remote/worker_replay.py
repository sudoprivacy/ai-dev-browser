"""Wire carrier for the host's existing admitted checked-replay operation.

No recording codec, operation admission, grant, store or report writer lives
here. Trusted server composition resolves existing operations and read ports;
it must never allocate an operation or execute work on a status/report lookup.
"""

import asyncio
import copy
from dataclasses import dataclass
import json
from typing import Any, Callable

from .control import ControlError, check_effect_authorization


@dataclass(frozen=True)
class HostCheckedReplay:
    """Server-only references to one original host operation.

    runner is its actual CheckedReplay; run/current, status/current and
    report/current are the original host methods (keyword current). The host
    continues to reserve, write and reconcile its original operation/report.
    A stored-only reader uses runner=None/run=None, never a replacement SDK
    session. All reads require the same original principal's fresh full grant.
    """

    runner: Any
    run: Callable[..., Any] | None
    status: Callable[..., Any]
    report: Callable[..., Any]

    def __post_init__(self):
        if (
            not callable(self.status)
            or not callable(self.report)
            or (self.runner is None) != (self.run is None)
            or (self.run is not None and not callable(self.run))
        ):
            raise ControlError("browser_replay_provider_required")


@dataclass
class _Run:
    binding: dict
    controller: str
    session: Any
    operation_id: str
    ports: HostCheckedReplay | None = None
    task: asyncio.Task | None = None
    finished: bool = False
    stop_requested: bool = False


class WorkerReplayOperations:
    """Dispatch once, read the original report, join actual cancellation.

    resolve is trusted server code, not wire authority. It resolves ONLY an
    already-admitted operation/read port. Unknown/resolving/submitted entries
    are retained; a lost response cannot create a second submission. Durable
    same-ID recovery across Worker restarts remains the original host's job.
    """

    def __init__(self, worker):
        self.worker = worker
        self.runs: dict[tuple[str, ...], _Run] = {}
        self.retiring = 0

    @staticmethod
    def action(action):
        action = copy.deepcopy(action)
        kind = action.get("kind") if isinstance(action, dict) else None
        if kind not in {
            "replay-run",
            "replay-status",
            "replay-report",
            "replay-cancel",
        }:
            raise ControlError("invalid_browser_request")
        keys = {"kind", "operationId"}
        if kind == "replay-run":
            keys |= {"controlEpoch", "targetEpoch"}
            if any(
                type(action.get(n)) is not int for n in ("controlEpoch", "targetEpoch")
            ):
                raise ControlError("stale_browser_operation")
        if (
            set(action) != keys
            or not isinstance(action["operationId"], str)
            or not 1 <= len(action["operationId"]) <= 128
        ):
            raise ControlError("browser_replay_operation_required")
        return action

    @staticmethod
    def _result(value, operation_id):
        # Interpretation/projection belongs to the original report reader.
        # This boundary checks identity and finite wire data, never supplies
        # missing status, persistence or possible-effect fields.
        if not isinstance(value, dict) or value.get("operationId") != operation_id:
            raise ControlError("browser_replay_result_unconfirmed")
        try:
            encoded = json.dumps(value, allow_nan=False)
            if len(encoded.encode("utf-8")) > 16 * 1024 * 1024:
                raise ValueError()
            return json.loads(encoded)
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise ControlError("browser_replay_result_unconfirmed") from None

    def active(self):
        return any(not r.finished for r in self.runs.values())

    async def _resolve(self, resolve, binding, controller, action, session):
        try:
            ports = await resolve(
                session, copy.deepcopy(binding), controller, copy.deepcopy(action)
            )
        except ControlError:
            raise
        except PermissionError:
            raise ControlError("browser_authorization_denied") from None
        except Exception:
            raise ControlError("browser_replay_provider_unavailable") from None
        if type(ports) is not HostCheckedReplay:
            raise ControlError("browser_replay_provider_required")
        return ports

    async def invoke(self, binding, controller, action, *, resolve, current):
        binding = copy.deepcopy(binding)
        self.worker.validate_binding(binding)
        action = self.action(action)
        if not isinstance(controller, str) or not controller.startswith("user-"):
            raise ControlError("invalid_browser_controller")
        if not callable(resolve) or not callable(current):
            raise ControlError("browser_replay_provider_required")
        await check_effect_authorization(current)
        key = tuple(binding[n] for n in ("orgId", "userId", "sessionId")) + (
            controller,
            action["operationId"],
        )
        if action["kind"] == "replay-run":
            return await self._run(key, binding, controller, action, resolve, current)
        entry = self.runs.get(key)
        if action["kind"] == "replay-cancel":
            if entry is None or entry.ports is None or entry.task is None:
                raise ControlError("browser_replay_write_unconfirmed")
            entry.stop_requested = True
            if not entry.task.done():
                entry.task.cancel()
            await self._join(entry.task)
            ports = entry.ports
        else:
            ports = await self._resolve(
                resolve, binding, controller, action, entry.session if entry else None
            )
        await check_effect_authorization(current)
        read = ports.report if action["kind"] == "replay-report" else ports.status
        value = await read(current=current)
        await check_effect_authorization(current)
        return self._result(value, action["operationId"])

    def _same(self, entry):
        if (
            self.retiring
            or self.worker.lifecycle_changes
            or self.worker.session is not entry.session
            or self.worker.binding != entry.binding
        ):
            raise ControlError("browser_replay_context_changed")

    async def _run(self, key, binding, controller, action, resolve, current):
        if key in self.runs:
            raise ControlError("browser_replay_already_submitted")
        if len(self.runs) >= 1024:
            raise ControlError("browser_replay_capacity_exceeded")
        entry = _Run(binding, controller, self.worker.session, action["operationId"])
        self._same(entry)
        if entry.session is None:
            raise ControlError("browser_not_started")
        if self.active():
            raise ControlError("browser_replay_in_progress")
        self.runs[key] = entry  # Consume before the first provider wait.

        async def admitted():
            self._same(entry)
            result = await current()
            self._same(entry)
            return result

        try:
            if self.worker.host_input is not None:
                await self.worker.host_input.drain()
            entry.ports = await self._resolve(
                resolve, binding, controller, action, entry.session
            )
            await check_effect_authorization(admitted)
            # Optional recording dependency stays lazy for ordinary Workers.
            from ..record.replay import CheckedReplay

            runner = entry.ports.runner
            if (
                not isinstance(runner, CheckedReplay)
                or runner.session is not entry.session
                or runner.operation_id != entry.operation_id
                or runner.actor not in {controller, "ai"}
                or runner.epoch != action["controlEpoch"]
                or runner.target_epoch != action["targetEpoch"]
                or runner._used
            ):
                raise ControlError("browser_replay_context_changed")
            execute = entry.ports.run
            if not callable(execute):
                raise ControlError("browser_replay_provider_required")
            entry.task = asyncio.create_task(execute(current=admitted))
            try:
                value = await asyncio.shield(entry.task)
            except asyncio.CancelledError:
                if entry.stop_requested and entry.task.done():
                    raise ControlError("browser_replay_cancelled") from None
                entry.task.cancel()
                await self._join(entry.task)
                raise
            await check_effect_authorization(current)
            return self._result(value, entry.operation_id)
        except (ControlError, asyncio.CancelledError):
            raise
        except Exception:
            runner = entry.ports.runner if entry.ports else None
            raise ControlError(
                "browser_replay_write_unconfirmed"
                if getattr(runner, "_any_effect", False)
                else "browser_replay_unavailable"
            ) from None
        finally:
            entry.finished = True

    @staticmethod
    async def _join(task):
        interrupted = False
        while not task.done():
            try:
                # wait() observes child cancellation as a completed task;
                # CancelledError here belongs to this waiting caller. Keep
                # joining accepted work, then preserve that true cancellation.
                # This also works on supported Python 3.10, without cancelling().
                await asyncio.wait({task})
            except asyncio.CancelledError:
                interrupted = True
        if task.done() and not task.cancelled():
            task.exception()  # Observe the original failure, never resubmit it.
        if interrupted:
            raise asyncio.CancelledError

    async def drain(self):
        """Join existing native/report work before lifecycle retires its socket."""
        self.retiring += 1
        try:
            for entry in list(self.runs.values()):
                if entry.task is not None and not entry.task.done():
                    entry.stop_requested = True
                    entry.task.cancel()
                    await self._join(entry.task)
        finally:
            self.retiring -= 1
