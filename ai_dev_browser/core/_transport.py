"""Async WebSocket transport for Chrome DevTools Protocol."""

from __future__ import annotations

import asyncio
import collections
import importlib
import inspect
import itertools
import json
import logging
import types
from asyncio import iscoroutinefunction
from typing import Any, Callable, Generator, Protocol
from urllib.parse import urlsplit

import websockets
import websockets.asyncio.client
import websockets.exceptions

from ai_dev_browser import cdp

from ._case import camel_to_snake
from .port import _is_loopback_host
from .errors import SessionError

logger = logging.getLogger(__name__)

MAX_SIZE: int = 2**28
PING_TIMEOUT: int = 900  # 15 minutes
COMMAND_TIMEOUT: int = 30  # seconds per CDP command

# Bounded timeout for input dispatches (Input.dispatchMouseEvent). Unlike most
# CDP commands, an input dispatch's response waits on the page's own event
# handler running on the render main thread — a handler that blocks (heavy
# enterprise SPA, a modal, a synchronous recalc) stalls the response. At the
# 30s COMMAND_TIMEOUT that reads as a hang, and a humanized move fires many
# dispatches back-to-back, multiplying it. A short, dedicated cap makes a
# stuck handler fail loud fast instead of hanging the whole call.
MOUSE_EVENT_TIMEOUT: float = 5.0  # seconds per mouse dispatch


class ProtocolException(Exception):
    """CDP protocol error."""

    def __init__(self, *args, method: str = None, params: dict = None):
        self.message = None
        self.code = None
        self.method = method  # For retry: original CDP method
        self.params = params  # For retry: original CDP params
        self.args = args
        if isinstance(args[0], dict):
            self.message = args[0].get("message")
            self.code = args[0].get("code")
        else:
            self.message = "| ".join(str(x) for x in args)

    def __str__(self):
        return f"{self.message} [code: {self.code}]" if self.code else f"{self.message}"


class CommandTimeout(ProtocolException):
    """A CDP command did not answer within its timeout.

    A distinct type — rather than a string for callers to sniff — so a layer
    that knows *what* it was running (Tab.evaluate knows the JS expression;
    the transport only knows the CDP method name) can catch precisely this
    case and add that context. Subclasses ProtocolException, so existing
    handlers keep working unchanged.
    """


class OwnershipProtocolError(ProtocolException, SessionError):
    """An extension refused an unowned target; input must never be replayed."""

    retryable = False

    def __init__(self, payload: dict):
        ProtocolException.__init__(self, payload)
        self.details = payload["data"]["adbOwnership"]
        state = self.details.get("state")
        self.error_code = {
            "closed": "target_closed",
            "replaced": "session_changed",
            "revoked": "auth_failed",
            "unavailable": "unsupported",
        }.get(state, "unsupported")
        self.hint = (
            "Control was refused before dispatch. Inspect details for redacted "
            "ownership history; if an owned page remains, cdp_send with method "
            "AiDevBrowser.debugState provides the current state. A replaced target may "
            "report a Chrome-proven successorTargetId; explicitly select its page "
            "after inspecting current state. Revoked debugger consent requires "
            "the user's permission; reconnect does not restore it. The stored reason "
            "and time describe a historical event, not necessarily this request. "
            "To authorize a fresh visible blank page in the same profile, ask the human "
            "to click the AI Dev Browser extension toolbar action (Extensions menu if "
            "unpinned), then call browser_connect --transport extension for its new "
            "session_id. This recovery requires the updated bundled extension. Do not replay "
            "the preceding click or submission, switch transport, or adopt "
            "another tab by matching its domain."
        )


class Transaction(asyncio.Future):
    """Wraps a CDP generator into a Future that resolves when response arrives.

    CDP methods return generators that:
    1. yield {"method": ..., "params": ...}  (the request)
    2. receive the response dict via .send()
    3. raise StopIteration with parsed result as .value
    """

    def __init__(self, cdp_obj: Generator):
        super().__init__()
        self.__cdp_obj__ = cdp_obj
        self.id: int | None = None
        # Optional CDP flat-session id. When set, the command is routed into
        # that session (a cross-origin OOPIF, say) instead of the top page. The
        # response still comes back keyed by `id`, so demux is unchanged.
        self.session_id: str | None = None
        self.method, *params = next(self.__cdp_obj__).values()
        self.params = params.pop() if params else {}

    @property
    def message(self) -> str:
        msg: dict[str, Any] = {
            "method": self.method,
            "params": self.params,
            "id": self.id,
        }
        if self.session_id:
            msg["sessionId"] = self.session_id
        return json.dumps(msg)

    def __call__(self, **response):  # type: ignore[override]
        """Process CDP response: feed to generator or set exception."""
        if "error" in response:
            error = response["error"]
            ownership = (
                (error.get("data") or {}).get("adbOwnership")
                if isinstance(error, dict)
                else None
            )
            exception = (
                OwnershipProtocolError(error)
                if isinstance(ownership, dict)
                else ProtocolException(error)
            )
            return self.set_exception(exception)
        try:
            self.__cdp_obj__.send(response.get("result", {}))  # type: ignore[arg-type]
        except StopIteration as e:
            self.set_result(e.value)
        except KeyError as e:
            raise KeyError(f"key '{e.args}' not found in response: {response}") from e


def _cdp_get_module(domain: str | types.ModuleType):
    """Get CDP domain module by name or module reference."""
    if isinstance(domain, types.ModuleType):
        return domain
    if domain == "input":
        domain = "input_"
    mod = getattr(cdp, domain, None)
    if mod:
        return mod
    return importlib.import_module(domain)


def _local_websocket_options(url: str) -> dict:
    """Keep loopback control direct on proxy-aware websockets versions."""
    if _is_loopback_host(urlsplit(url).hostname or "") and (
        "proxy" in inspect.signature(websockets.connect).parameters
    ):
        # websockets 15+ discovers environment proxies by default. Older
        # supported versions have no proxy parameter and connect directly.
        return {"proxy": None}
    return {}


class LocalEndpoint(Protocol):
    """An owned in-process endpoint. Never resolved from a URL or user input."""

    async def open(self) -> Any: ...


class CDPConnection:
    """Async WebSocket connection to a CDP endpoint.

    Handles sending CDP commands (generator protocol), receiving responses,
    and dispatching CDP events to registered handlers.
    """

    def __init__(self, websocket_url: str | LocalEndpoint):
        self.websocket_url = websocket_url
        self._websocket: websockets.asyncio.client.ClientConnection | None = None
        self._listener_task: asyncio.Task | None = None
        self._counter = itertools.count(0)
        self._pending: dict[int, Transaction] = {}
        self.handlers: dict[type, list[Callable]] = collections.defaultdict(list)
        self.enabled_domains: list = []

    @property
    def closed(self) -> bool:
        if not self._websocket:
            return True
        return bool(self._websocket.close_code)

    async def connect(self):
        """Open WebSocket and start listener."""
        if self._websocket and not self._websocket.close_code:
            return  # already connected
        if isinstance(self.websocket_url, str):
            self._websocket = await websockets.connect(
                self.websocket_url,
                ping_timeout=PING_TIMEOUT,
                max_size=MAX_SIZE,
                **_local_websocket_options(self.websocket_url),
            )
        else:
            self._websocket = await self.websocket_url.open()
        self._listener_task = asyncio.ensure_future(self._listener())
        await self._register_handlers()

    async def disconnect(self):
        """Close WebSocket and stop listener."""
        if self._listener_task:
            self._listener_task.cancel()
            self._listener_task = None
        if self._websocket:
            self.enabled_domains.clear()
            await self._websocket.close()

    async def send(
        self,
        cdp_obj: Generator[dict[str, Any], dict[str, Any], Any],
        _is_update: bool = False,
        *,
        timeout: float | None = None,
        session_id: str | None = None,
        reconnect: bool = True,
    ) -> Any:
        """Send a CDP command and await the response.

        Auto-reconnects if WebSocket is dead. On send failure, reconnects
        and raises (caller can retry with a fresh generator).

        Args:
            timeout: Per-call timeout in seconds. None uses COMMAND_TIMEOUT.
                Pass a larger value for commands known to take time
                (e.g. Runtime.evaluate with await_promise on a long fetch).
            session_id: CDP flat-session id to route the command into (a
                cross-origin iframe's target). None = the top page session.
            reconnect: Disable for commands bound to the current socket.
        """
        if self.closed:
            if not reconnect:
                raise ProtocolException("Original CDP connection is closed")
            await self.connect()
        if not _is_update:
            await self._register_handlers()
        tx = Transaction(cdp_obj)
        tx.id = next(self._counter)
        tx.session_id = session_id
        self._pending[tx.id] = tx
        try:
            await self._websocket.send(tx.message)
        except asyncio.CancelledError:
            self._pending.pop(tx.id, None)
            raise
        except Exception as e:
            self._pending.pop(tx.id, None)
            if reconnect:
                logger.debug("WebSocket send failed, forcing reconnect: %s", e)
                await self._force_reconnect()
            raise ProtocolException(f"WebSocket send failed: {e}")
        effective_timeout = timeout if timeout is not None else COMMAND_TIMEOUT
        try:
            return await asyncio.wait_for(tx, timeout=effective_timeout)
        except asyncio.TimeoutError:
            if reconnect:
                logger.debug("CDP command timed out (%s), forcing reconnect", tx.method)
                await self._force_reconnect()
            raise CommandTimeout(
                f"CDP command timed out after {effective_timeout}s: {tx.method}",
                method=tx.method,
                params=tx.params,
            )
        finally:
            self._pending.pop(tx.id, None)

    async def send_raw(self, method: str, params: dict) -> Any:
        """Send a raw CDP command and return the parsed result.

        Used for retries where the original CDP generator is consumed.
        Reconstructs a fresh generator from the CDP module to parse the
        response with the same typed protocol as normal send().
        """
        # Reconstruct the CDP generator from method name + params
        # e.g. "Page.captureScreenshot" → cdp.page.capture_screenshot(**params)
        domain_name, cmd_name = method.split(".")
        domain_mod = _cdp_get_module(domain_name.lower())
        cmd_func = getattr(domain_mod, camel_to_snake(cmd_name))

        snake_params = (
            {camel_to_snake(k): v for k, v in params.items()} if params else {}
        )

        # Fail fast with full context if cdp-python rejects a kwarg —
        # masking the TypeError and retrying with cmd_func() (the previous
        # behaviour) hid case-conversion bugs behind misleading "missing
        # required positional argument" errors from the empty retry.
        try:
            cdp_obj = cmd_func(**snake_params)
        except TypeError as e:
            raise TypeError(
                f"CDP {method}: cdp-python rejected kwargs {sorted(snake_params)} — {e}"
            ) from e

        return await self.send(cdp_obj, _is_update=True)

    async def _force_reconnect(self):
        """Disconnect and reconnect the WebSocket."""
        try:
            await self.disconnect()
        except Exception:
            pass
        await self.connect()

    def add_handler(
        self,
        event_type: type | types.ModuleType | list[type],
        handler: Callable,
    ):
        """Register an event handler.

        Args:
            event_type: CDP event class, module (registers all events in module),
                        or list of event classes.
            handler: Sync or async callback. Called with (event) or (event, connection).
        """
        if not isinstance(event_type, list):
            event_type = [event_type]  # type: ignore[assignment,list-item]
        for evt in event_type:
            if isinstance(evt, types.ModuleType):
                import inspect

                for name, obj in inspect.getmembers_static(evt):
                    if name.isupper() or not name[0].isupper():
                        continue
                    if type(obj) is type:
                        self.handlers[obj].append(handler)
            else:
                self.handlers[evt].append(handler)

    def remove_handler(
        self,
        event_type: type,
        handler: Callable,
    ) -> bool:
        """Unregister a previously-added event handler.

        Counterpart to add_handler for short-lived captures (e.g.
        `js_evaluate` subscribing to `Runtime.consoleAPICalled` for the
        duration of a single eval then detaching). Without this, each
        call leaks the handler closure and its captured state.

        Args:
            event_type: CDP event class the handler was registered on.
                        Only single-class removal is supported; to undo a
                        module-level add_handler, unregister per-class.
            handler: The exact callable passed to add_handler.

        Returns:
            True if removed, False if not found.
        """
        bucket = self.handlers.get(event_type)
        if not bucket:
            return False
        try:
            bucket.remove(handler)
            return True
        except ValueError:
            return False

    # Domains that should never be removed by _register_handlers cleanup.
    # These are either always-on (target, storage, input_) or essential
    # for core operations (page, dom) — enabled by Tab._ensure_connected().
    _PROTECTED_DOMAINS = None  # Populated lazily to avoid import-time issues

    @classmethod
    def _get_protected_domains(cls):
        if cls._PROTECTED_DOMAINS is None:
            cls._PROTECTED_DOMAINS = {
                cdp.target,
                cdp.storage,
                cdp.input_,
                cdp.page,
                cdp.dom,
            }
        return cls._PROTECTED_DOMAINS

    async def _register_handlers(self):
        """Auto-enable CDP domains for registered event handlers.

        Does NOT remove domains that were explicitly enabled (page, dom, etc.)
        even if they have no event handlers — those are needed for commands.
        """
        protected = self._get_protected_domains()
        enabled_copy = self.enabled_domains.copy()
        for event_type in list(self.handlers):
            if not self.handlers[event_type]:
                self.handlers.pop(event_type, None)
                continue
            if not isinstance(event_type, type):
                continue
            domain_mod = _cdp_get_module(event_type.__module__.rsplit(".", 1)[-1])
            if domain_mod in self.enabled_domains:
                if domain_mod in enabled_copy:
                    enabled_copy.remove(domain_mod)
                continue
            if domain_mod in protected:
                continue
            try:
                self.enabled_domains.append(domain_mod)
                await self.send(domain_mod.enable(), _is_update=True)
            except Exception:
                logger.debug("Failed to enable domain %s", domain_mod, exc_info=True)
                try:
                    self.enabled_domains.remove(domain_mod)
                except ValueError:
                    pass
        # Remove domains that no longer have handlers, EXCEPT protected ones
        for ed in enabled_copy:
            if ed in protected:
                continue
            try:
                self.enabled_domains.remove(ed)
            except ValueError:
                pass

    def _cancel_pending(self, reason: str = "connection closed"):
        """Cancel all pending transactions (e.g., when WebSocket closes)."""
        for tx_id, tx in list(self._pending.items()):
            if not tx.done():
                tx.set_exception(ProtocolException(reason))
        self._pending.clear()

    async def _listener(self):
        """Background task: receive messages, dispatch responses and events."""
        try:
            await self._listener_loop()
        finally:
            self._cancel_pending("WebSocket listener stopped")

    async def _listener_loop(self):
        while True:
            try:
                raw = await asyncio.wait_for(self._websocket.recv(), 0.05)
            except asyncio.TimeoutError:
                await asyncio.sleep(0.05)
                continue
            except websockets.exceptions.ConnectionClosedOK:
                break
            except websockets.exceptions.ConnectionClosed:
                break
            except Exception:
                logger.info("WebSocket recv error", exc_info=True)
                break

            message = json.loads(raw)
            if "id" in message:
                # Response to a command
                tx = self._pending.pop(message["id"], None)
                # wait_for may have cancelled the Future before the sending
                # task gets to remove it. Late replies belong to that caller
                # alone and must never terminate the shared reader.
                if tx is not None and not tx.done():
                    tx(**message)
            else:
                # CDP event
                try:
                    event = cdp.util.parse_json_event(message)
                except Exception:
                    continue
                callbacks = self.handlers.get(type(event))
                if not callbacks:
                    continue
                for callback in callbacks:
                    try:
                        if iscoroutinefunction(callback):
                            try:
                                asyncio.create_task(callback(event, self))
                            except TypeError:
                                asyncio.create_task(callback(event))
                        else:
                            try:
                                callback(event, self)
                            except TypeError:
                                callback(event)
                    except Exception:
                        logger.warning(
                            "Exception in handler for %s",
                            type(event).__name__,
                            exc_info=True,
                        )
