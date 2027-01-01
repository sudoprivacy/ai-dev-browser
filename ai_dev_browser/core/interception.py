"""Hold one real request for a test and continue that same request unchanged."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from ai_dev_browser.cdp import fetch, network, target

from ._scope import settle
from ._transport import CDPConnection, ProtocolException
from .observation import ObservationError, _observation_connection

if TYPE_CHECKING:
    from ._tab import Tab

logger = logging.getLogger(__name__)


def _continue(connection: CDPConnection, event: fetch.RequestPaused):
    response = (
        event.response_status_code is not None
        or event.response_error_reason is not None
    )
    command = fetch.continue_response if response else fetch.continue_request
    return connection.send(command(event.request_id), _is_update=True, reconnect=False)


class PausedRequest:
    """A receipt for the original Fetch pause. Credentials and body stay in Chrome."""

    def __init__(self, connection: CDPConnection, event: fetch.RequestPaused):
        self._connection = connection
        self._event = event
        self._release: asyncio.Task | None = None
        self.request_id = event.request_id
        self.network_id = event.network_id
        self.response_status = event.response_status_code

    def _begin_release(self):
        if self._release is None:
            self._release = asyncio.create_task(
                _continue(self._connection, self._event)
            )
        return self._release

    async def _release_once(self):
        self._begin_release()
        await asyncio.shield(self._release)

    async def resume(self) -> None:
        """Pass the original request through once, preserving URL, headers and body."""
        if self._release is not None:
            raise ObservationError(
                "request_already_resumed", "Resume was already attempted"
            )
        self._begin_release()
        try:
            await settle(self._release_once())
        except ProtocolException:
            raise ObservationError(
                "resume_unconfirmed", "Original request resume was not confirmed"
            ) from None


class RequestPause:
    def __init__(
        self,
        connection: CDPConnection,
        tab: Tab,
        url: str,
        method: str,
        stage: fetch.RequestStage,
    ):
        self._connection = connection
        self._tab = tab
        self._target_id = tab.target_id
        self._url = url
        self._method = method
        self._stage = stage
        self._held: PausedRequest | None = None
        self._passed: set[asyncio.Task] = set()
        self._changed = asyncio.Event()
        self._failed = False
        self._closing = False

    async def _pass(self, event: fetch.RequestPaused):
        try:
            await _continue(self._connection, event)
        except ProtocolException:
            self._failed = True
            self._changed.set()

    def _receive(self, event: fetch.RequestPaused, _connection):
        if self._closing:
            return
        response = (
            event.response_status_code is not None
            or event.response_error_reason is not None
        )
        if (
            self._held is None
            and event.request.method == self._method
            and event.request.url == self._url
            and response == (self._stage == fetch.RequestStage.RESPONSE)
        ):
            self._held = PausedRequest(self._connection, event)
            self._changed.set()
            return
        passing = asyncio.create_task(self._pass(event))
        self._passed.add(passing)
        passing.add_done_callback(self._passed.discard)

    async def _original_target_gone(self) -> bool:
        browser = self._tab.browser.connection
        if browser is None or browser.closed:
            return False
        try:
            targets = await browser.send(
                target.get_targets(), _is_update=True, reconnect=False
            )
        except ProtocolException:
            return False
        return all(info.target_id != self._target_id for info in targets)

    async def wait(self, *, timeout: float = 10) -> PausedRequest:
        """Wait for the first exact match without submitting any action."""

        async def find():
            while True:
                self._changed.clear()
                if self._failed:
                    raise ObservationError(
                        "interception_failed", "A request could not be continued"
                    )
                if self._held is not None:
                    return self._held
                changed = asyncio.create_task(self._changed.wait())
                listener = self._connection._listener_task
                try:
                    if listener is None:
                        break
                    finished, _ = await asyncio.wait(
                        (changed, listener), return_when=asyncio.FIRST_COMPLETED
                    )
                    if listener in finished:
                        break
                finally:
                    changed.cancel()
                    await asyncio.gather(changed, return_exceptions=True)
            gone = await self._original_target_gone()
            code = "target_closed" if gone else "interception_failed"
            raise ObservationError(code, "The original interception connection closed")

        try:
            return await asyncio.wait_for(find(), timeout=timeout)
        except asyncio.TimeoutError:
            raise ObservationError(
                "timeout", "Timed out waiting for the original paused request"
            ) from None

    async def _close(self):
        self._closing = True
        try:
            try:
                if self._held is not None:
                    await self._held._release_once()
                if self._passed:
                    await asyncio.gather(*self._passed)
                if self._failed:
                    raise ProtocolException("A pass-through request was not confirmed")
            finally:
                await self._connection.send(
                    fetch.disable(), _is_update=True, reconnect=False
                )
        except ProtocolException:
            if not await self._original_target_gone():
                raise ObservationError(
                    "interception_cleanup_failed",
                    "Original interception cleanup was not confirmed",
                ) from None


@asynccontextmanager
async def pause_request(
    tab: Tab,
    *,
    url: str,
    method: str = "GET",
    stage: str = "request",
):
    """Intercept the first exact URL/method match at the specified stage.

    Other traffic passes through. Leaving the scope releases an outstanding
    original request and removes the scope's interception connection.
    """
    try:
        protocol_stage = {
            "request": fetch.RequestStage.REQUEST,
            "response": fetch.RequestStage.RESPONSE,
        }[stage]
    except KeyError:
        raise ValueError("stage must be request or response") from None
    pattern = "".join("\\" + c if c in "*?\\" else c for c in url)
    async with _observation_connection(tab._connection.websocket_url) as connection:
        scope = RequestPause(connection, tab, url, method.upper(), protocol_stage)
        connection.add_handler(fetch.RequestPaused, scope._receive)
        failed = False
        try:
            await settle(
                connection.send(network.enable(), _is_update=True, reconnect=False)
            )
            await settle(
                connection.send(
                    fetch.enable(
                        patterns=[
                            fetch.RequestPattern(pattern, request_stage=protocol_stage)
                        ]
                    ),
                    _is_update=True,
                    reconnect=False,
                )
            )
            yield scope
        except BaseException:
            failed = True
            raise
        finally:
            try:
                await settle(scope._close())
            except Exception:
                if not failed:
                    raise
                logger.warning("Could not confirm interception cleanup")
            finally:
                connection.remove_handler(fetch.RequestPaused, scope._receive)
