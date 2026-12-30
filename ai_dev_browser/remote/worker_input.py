"""Trusted Worker carrier for the host's original input journal and translator.

Hooks are server composition, never JSON callbacks. The existing HostInput
owns the page socket, operation barrier and release-only command receipt.
This module creates no user, grant, browser, profile or persistent store.
"""

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Callable

from .control import ControlError, check_effect_authorization


@dataclass(frozen=True)
class HostInputHooks:
    """Original host journal ports; dispatch/release/owned return None or raise.

    dispatch(binding, controller, owned_viewer, event, commands) writes the
    original journal before sending through commands. held(...) returns its
    current bool without I/O. release(..., commands) releases only that journal.
    owned(binding, controller, owned_viewer) proves original writer/custody;
    it is deliberately independent of a withdrawn human read/input grant.
    """

    dispatch: Callable[..., Any]
    release: Callable[..., Any]
    held: Callable[..., Any]
    owned: Callable[..., Any]

    def __post_init__(self):
        if not all(
            callable(f) for f in (self.dispatch, self.release, self.held, self.owned)
        ):
            raise ControlError("browser_input_journal_required")


@dataclass
class _Lease:
    session: Any
    binding: dict
    controller: str
    viewer: str
    phase: str = "active"


class WorkerHostInput:
    """Carry original host events through the same SDK page/cleanup barriers.

    No tap translation or event retry is performed. Keep this carrier until
    cleanup succeeds, including after an uncertain dispatch or grant loss.
    The Worker must drain it before detach, ownership/lifecycle transitions,
    rebind or session close. A cleanup error retains its original receipt.
    """

    def __init__(self, worker, hooks: HostInputHooks):
        if type(hooks) is not HostInputHooks:
            raise ControlError("browser_input_journal_required")
        self.worker, self.hooks = worker, hooks
        self.leases: dict[str, _Lease] = {}
        self._registry = asyncio.Lock()
        self.transitions = 0

    @asynccontextmanager
    async def transition(self):
        """Fence queued presses, then join releases before retiring context."""
        self.transitions += 1
        try:
            await self.drain()
            yield
        finally:
            self.transitions -= 1

    @staticmethod
    def _viewer(controller, viewer):
        if (
            not isinstance(controller, str)
            or not controller.startswith("user-")
            or not isinstance(viewer, str)
            or not viewer
            or len(controller + ":" + viewer) > 128
        ):
            raise ControlError("invalid_browser_viewer")
        return controller + ":" + viewer

    @staticmethod
    def _event(event):
        if not isinstance(event, dict):
            raise ControlError("invalid_browser_input")
        try:
            data = json.dumps(event, ensure_ascii=False, allow_nan=False)
            if len(data.encode("utf-8")) > 65536:
                raise ValueError()
            return json.loads(data)
        except (TypeError, ValueError, OverflowError, RecursionError):
            raise ControlError("invalid_browser_input") from None

    def _same(self, lease: _Lease, owned: str) -> None:
        if (
            self.leases.get(owned) is not lease
            or self.transitions
            or lease.phase != "active"
            or self.worker.session is not lease.session
            or self.worker.binding != lease.binding
            or owned not in self.worker.viewers
            or owned not in lease.session._viewers
        ):
            raise ControlError("browser_input_context_changed")

    async def perform(
        self, controller, viewer, epoch, target_epoch, event, *, before_effect
    ):
        owned = self._viewer(controller, viewer)
        frozen = self._event(event)
        if not callable(before_effect):
            raise ControlError("browser_authorization_required")
        if type(epoch) is not int or type(target_epoch) is not int:
            raise ControlError("stale_browser_operation")
        session = self.worker.session
        binding = copy.deepcopy(self.worker.binding)
        async with self._registry:
            if (
                self.transitions
                or self.worker.session is not session
                or self.worker.binding != binding
            ):
                raise ControlError("browser_input_context_changed")
            return await self._perform(
                controller, viewer, owned, epoch, target_epoch, frozen, before_effect
            )

    async def _perform(
        self, controller, viewer, owned, epoch, target_epoch, frozen, before_effect
    ):
        lease = self.leases.get(owned)
        if lease is not None:
            self._same(lease, owned)
        session = self.worker.session
        if (
            session is None
            or owned not in self.worker.viewers
            or owned not in session._viewers
        ):
            raise ControlError("browser_viewer_not_attached")
        if lease is None:
            lease = _Lease(
                session, copy.deepcopy(self.worker.binding), controller, viewer
            )
            self.leases[owned] = lease
        self._same(lease, owned)

        async def current():
            self._same(lease, owned)
            result = await before_effect()
            self._same(lease, owned)
            return result

        async def dispatch(commands):
            self._same(lease, owned)
            result = await self.hooks.dispatch(
                copy.deepcopy(lease.binding), controller, owned, frozen, commands
            )
            if result is not None:
                raise ControlError("invalid_browser_input_journal")
            await check_effect_authorization(current)

        try:
            await session.page_operation(
                owned, controller, epoch, target_epoch, dispatch, before_effect=current
            )
            await check_effect_authorization(current)
            held = self.hooks.held(copy.deepcopy(lease.binding), controller, owned)
            if type(held) is not bool:
                raise ControlError("invalid_browser_input_journal")
        except BaseException:
            lease.phase = "cleanup-required"
            raise
        if not held:
            await self._cleanup(controller, viewer)

    async def cleanup(self, controller, viewer):
        """Release retained original input; no new pixels or current read grant."""
        async with self._registry:
            return await self._cleanup(controller, viewer)

    async def cleanup_bound(self, binding, controller, viewer):
        """Private host release of one known original receipt; no state read."""
        owned = self._viewer(controller, viewer)
        binding = copy.deepcopy(binding)
        async with self._registry:
            lease = self.leases.get(owned)
            if lease is None or lease.binding != binding:
                raise ControlError("browser_input_context_changed")
            await self._cleanup(controller, viewer)

    async def _cleanup(self, controller, viewer):
        owned = self._viewer(controller, viewer)
        lease = self.leases.get(owned)
        if lease is None:
            return
        if (
            lease.controller != controller
            or lease.viewer != viewer
            or lease.phase not in {"active", "cleanup-required"}
        ):
            raise ControlError("browser_input_release_unconfirmed")
        lease.phase = "cleaning"

        async def original_owned():
            if self.leases.get(owned) is not lease or lease.phase != "cleaning":
                raise ControlError("browser_input_context_changed")
            result = await self.hooks.owned(
                copy.deepcopy(lease.binding), controller, owned
            )
            if result is not None:
                raise ControlError("invalid_browser_input_journal")
            if self.leases.get(owned) is not lease or lease.phase != "cleaning":
                raise ControlError("browser_input_context_changed")

        async def release(commands):
            result = await self.hooks.release(
                copy.deepcopy(lease.binding), controller, owned, commands
            )
            if (
                result is not None
                or self.hooks.held(copy.deepcopy(lease.binding), controller, owned)
                is not False
            ):
                raise ControlError("browser_input_release_unconfirmed")

        try:
            await check_effect_authorization(original_owned)
            await lease.session.cleanup_input(
                owned, controller, release, before_cleanup=original_owned
            )
            await check_effect_authorization(original_owned)
            if (
                self.hooks.held(copy.deepcopy(lease.binding), controller, owned)
                is not False
            ):
                raise ControlError("browser_input_release_unconfirmed")
        except BaseException:
            lease.phase = "unconfirmed"
            control = lease.session.control
            if (
                control.state != "error"
                or control.error != "browser_input_release_uncertain"
            ):
                control.state = "error"
                control.error = "browser_input_release_uncertain"
                control.epoch += 1
            raise
        lease.phase = "closed"
        self.leases.pop(owned)

    async def drain(self):
        """Join original journal cleanup before the Worker retires its session."""
        async with self._registry:
            for lease in list(self.leases.values()):
                await self._cleanup(lease.controller, lease.viewer)
