"""One-action browser test observations. No operation is replayed."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from ai_dev_browser.cdp import network, page, target

from ._scope import settle
from ._transport import CDPConnection, ProtocolException

if TYPE_CHECKING:
    from ._tab import Tab

_Action = Callable[[], Awaitable[Any]]


class ObservationError(RuntimeError):
    """An observation failed, without including request data in the message."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class ObservedResponse:
    request_id: str
    method: str
    status: int
    url: str = field(repr=False)
    redirect_count: int = 0
    body: bytes | None = field(default=None, repr=False)


@asynccontextmanager
async def _observation_connection(url: str) -> AsyncIterator[CDPConnection]:
    """Keep the observation's protocol domains off the caller's connection."""
    connection = CDPConnection(url)
    try:
        await settle(connection.connect())
        yield connection
    finally:
        await settle(connection.disconnect())


@dataclass
class _Request:
    method: str
    loader: network.LoaderId
    redirects: int = 0
    response: ObservedResponse | None = None
    finished: bool = False
    failed: bool = False


class _NetworkCapture:
    def __init__(
        self,
        matches: Callable[[network.RequestWillBeSent], bool],
        main_frame: page.FrameId | None,
    ):
        self.matches = matches
        self.main_frame = main_frame
        self.requests: dict[network.RequestId, _Request] = {}
        self.changed = asyncio.Event()
        self.armed = False
        self.same_document = False
        self.invalid_predicate = False

    def receive(self, event, _connection):
        if not self.armed:
            return
        if isinstance(event, page.NavigatedWithinDocument):
            if event.frame_id == self.main_frame:
                self.same_document = True
                self.changed.set()
            return
        request = self.requests.get(event.request_id)
        if isinstance(event, network.RequestWillBeSent):
            if event.redirect_response is not None:
                if request is not None:
                    request.redirects += 1
                    request.loader = event.loader_id
                    request.response = None
                    request.finished = request.failed = False
            elif request is None:
                try:
                    if self.matches(event):
                        self.requests[event.request_id] = _Request(
                            event.request.method, event.loader_id
                        )
                except Exception:  # noqa: BLE001 - user predicates may raise arbitrary errors
                    self.invalid_predicate = True
        elif request is not None:
            if (
                isinstance(event, network.ResponseReceived)
                and event.loader_id == request.loader
            ):
                request.response = ObservedResponse(
                    event.request_id,
                    request.method,
                    event.response.status,
                    event.response.url,
                    request.redirects,
                )
            elif isinstance(event, network.LoadingFinished):
                request.finished = True
            elif isinstance(event, network.LoadingFailed):
                request.failed = True
        self.changed.set()

    def single_request(self) -> _Request | None:
        if self.invalid_predicate:
            raise ObservationError("predicate_failed", "Request predicate failed")
        if len(self.requests) > 1:
            raise ObservationError(
                "ambiguous_response", "Multiple requests matched the action"
            )
        request = next(iter(self.requests.values()), None)
        if request and request.failed:
            raise ObservationError(
                "loading_failed", "The original request failed while loading"
            )
        return request

    async def wait(self) -> ObservedResponse | None:
        while True:
            self.changed.clear()
            request = self.single_request()
            if request and request.finished and request.response is not None:
                return request.response
            if request is None and self.same_document:
                return None
            await self.changed.wait()


async def _observe_network(
    tab: Tab,
    action: _Action,
    *,
    url: str | None,
    method: str | None,
    predicate: Callable[[network.Request], bool] | None,
    include_body: bool,
    navigation: bool,
) -> ObservedResponse | None:
    async with _observation_connection(tab._connection.websocket_url) as observer:
        main_frame = None
        if navigation:
            main_frame = (
                await observer.send(page.get_frame_tree(), reconnect=False)
            ).frame.id_

        def matches(event: network.RequestWillBeSent) -> bool:
            req = event.request
            if navigation:
                return (
                    event.frame_id == main_frame
                    and event.type_ == network.ResourceType.DOCUMENT
                )
            return (
                req.url == url
                and req.method == method
                and (predicate is None or predicate(req))
            )

        capture = _NetworkCapture(matches, main_frame)
        events: list[type] = [
            network.RequestWillBeSent,
            network.ResponseReceived,
            network.LoadingFinished,
            network.LoadingFailed,
        ]
        if navigation:
            events.append(page.NavigatedWithinDocument)
        for event in events:
            observer.add_handler(event, capture.receive)
        try:
            await observer.send(network.enable(), _is_update=True, reconnect=False)
            if navigation:
                await observer.send(page.enable(), _is_update=True, reconnect=False)
            capture.armed = True
            await action()
            result = await capture.wait()
            if result is not None and include_body:
                data = b""
                if result.method != "HEAD" and result.status not in (204, 205, 304):
                    value, encoded = await observer.send(
                        network.get_response_body(network.RequestId(result.request_id)),
                        _is_update=True,
                        reconnect=False,
                    )
                    data = base64.b64decode(value) if encoded else value.encode("utf-8")
                result = replace(result, body=data)
            capture.single_request()
            return result
        finally:
            capture.armed = False
            for event in events:
                observer.remove_handler(event, capture.receive)


async def _bounded(operation, timeout: float):
    try:
        return await asyncio.wait_for(operation, timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError):
        raise ObservationError(
            "timeout", "Timed out observing the original action"
        ) from None
    except ProtocolException:
        raise ObservationError(
            "observation_unavailable", "The original observation session failed"
        ) from None


async def expect_response(
    tab: Tab,
    action: _Action,
    *,
    url: str,
    method: str = "GET",
    predicate: Callable[[network.Request], bool] | None = None,
    include_body: bool = False,
    timeout: float = 10,
) -> ObservedResponse:
    """Observe a request started by one action on this tab.

    The original method and URL match before redirects. The receipt describes
    the final response after loading completes. Opt into body data explicitly.
    CDP supplies binary data as bytes and text as UTF-8. Ambiguous matches
    fail, and requests sent before the observation was armed are excluded.
    """
    response = await _bounded(
        _observe_network(
            tab,
            action,
            url=url,
            method=method.upper(),
            predicate=predicate,
            include_body=include_body,
            navigation=False,
        ),
        timeout,
    )
    return response


async def expect_navigation_response(
    tab: Tab,
    action: _Action,
    *,
    include_body: bool = False,
    timeout: float = 10,
) -> ObservedResponse | None:
    """Observe this tab's main document through one navigation or reload.

    A same-document navigation returns None. The supplied navigation method
    keeps its own success semantics regardless of the observed HTTP status.
    """
    return await _bounded(
        _observe_network(
            tab,
            action,
            url=None,
            method=None,
            predicate=None,
            include_body=include_body,
            navigation=True,
        ),
        timeout,
    )


async def expect_popup(
    tab: Tab,
    action: _Action,
    *,
    url: str,
    timeout: float = 10,
) -> Tab:
    """Observe the one new tab at the exact URL in the original browser context."""
    browser = tab.browser
    context = tab.browser_context_id
    if browser.connection is None or browser.connection.closed:
        raise ObservationError(
            "observation_unavailable", "The original browser connection closed"
        )

    async def observe():
        async with _observation_connection(
            browser.connection.websocket_url
        ) as observer:
            before = {
                info.target_id
                for info in await observer.send(target.get_targets(), reconnect=False)
            }
            await action()
            while True:
                pages = [
                    info
                    for info in await observer.send(
                        target.get_targets(), reconnect=False
                    )
                    if info.target_id not in before
                    and info.type_ == "page"
                    and info.browser_context_id == context
                    and (info.opener_id is None or info.opener_id == tab.target_id)
                ]
                matches = [info for info in pages if info.url == url]
                if len(matches) > 1:
                    raise ObservationError(
                        "ambiguous_popup", "Multiple new pages matched the action"
                    )
                if matches and not any(
                    info.url in ("", "about:blank") and info.url != url
                    for info in pages
                ):
                    info = matches[0]
                    existing = next(
                        (t for t in browser.tabs if t.target_id == info.target_id), None
                    )
                    return browser._add_tab(info) if existing is None else existing
                await asyncio.sleep(0.05)

    return await _bounded(observe(), timeout)
