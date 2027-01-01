"""Scoped offline emulation for one explicitly selected Chrome page."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from ai_dev_browser.cdp import network, page

from ._scope import settle
from ._transport import CDPConnection, ProtocolException
from .errors import SessionError

if TYPE_CHECKING:
    from ._tab import Tab

logger = logging.getLogger(__name__)


class _OfflinePage:
    def __init__(self, tab: Tab):
        self.tab = tab
        self.target_id = tab.target_id
        self.connection = CDPConnection(tab._connection.websocket_url)
        self.socket = None
        self.changed = asyncio.Event()
        self.lock = asyncio.Lock()
        self.active = True
        self.ready = False
        self.watcher: asyncio.Task | None = None

    async def _send(self, command):
        if self.tab.target_id != self.target_id:
            raise SessionError(
                "The original offline page changed", "offline_target_changed"
            )
        if self.connection._websocket is not self.socket or self.connection.closed:
            raise SessionError(
                "The original offline connection changed", "offline_unavailable"
            )
        try:
            return await self.connection.send(command, _is_update=True, reconnect=False)
        except ProtocolException:
            raise SessionError(
                "The original offline connection is unavailable", "offline_unavailable"
            ) from None

    async def start(self):
        await self.connection.connect()
        self.socket = self.connection._websocket
        self.connection.add_handler(page.FrameNavigated, self._on_navigation)
        await self._send(network.enable())
        await self._send(page.enable())
        await self.refresh()
        self.ready = True
        self.watcher = asyncio.create_task(self._watch())

    def _on_navigation(self, event: page.FrameNavigated, _connection):
        if self.active and event.frame.parent_id is None:
            self.changed.set()

    async def _watch(self):
        while self.active:
            await self.changed.wait()
            self.changed.clear()
            if self.active:
                await self.refresh()

    async def refresh(self):
        async with self.lock:
            if self.watcher is not None and self.watcher.done():
                self.watcher.result()
            await self._send(
                network.emulate_network_conditions_by_rule(
                    True, [network.NetworkConditions("", 0, -1, -1)]
                )
            )
            await self._send(network.override_network_state(True, 0, -1, -1))

    async def before_script(self):
        if not self.ready or not self.active:
            raise SessionError("Offline emulation is not ready", "offline_unavailable")
        # A cross-renderer commit can reset navigator state before the
        # navigation event reaches this client. Order SDK script execution
        # after the browser has acknowledged the native override.
        await self.refresh()

    async def close(self):
        self.active = False
        self.changed.set()
        self.connection.remove_handler(page.FrameNavigated, self._on_navigation)
        try:
            if self.watcher is not None:
                await self.watcher
        finally:
            try:
                async with self.lock:
                    if (
                        self.socket is not None
                        and self.connection._websocket is self.socket
                        and not self.connection.closed
                    ):
                        await self.connection.send(
                            network.emulate_network_conditions_by_rule(False, []),
                            _is_update=True,
                            reconnect=False,
                        )
                        await self.connection.send(
                            network.override_network_state(False, 0, -1, -1),
                            _is_update=True,
                            reconnect=False,
                        )
            finally:
                await self.connection.disconnect()


@asynccontextmanager
async def offline(tab: Tab):
    """Block this page's network and emulate its offline navigator state.

    Chrome enforces the page's network rule and applies navigator state to
    its renderer. Use separate browser contexts for independently networked
    pages. The scope reapplies the native navigator override after document
    replacement and before SDK evaluation. A new renderer's first inline
    script can still see Chrome's default state during the transition.
    """
    if getattr(tab.browser, "transport", None) == "extension":
        raise ValueError("offline requires an explicitly selected direct Chrome page")
    if tab._offline_network is not None:
        raise ValueError("The selected tab already has an offline scope")
    state = _OfflinePage(tab)
    tab._offline_network = state
    failed = False
    try:
        await settle(state.start())
        yield tab
    except BaseException:
        failed = True
        raise
    finally:
        try:
            await settle(state.close())
        except Exception:
            if not failed:
                raise
            logger.warning("Could not confirm cleanup of the original offline page")
        finally:
            tab._offline_network = None
