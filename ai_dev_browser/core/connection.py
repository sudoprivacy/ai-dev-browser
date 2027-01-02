"""Browser connection utilities.

Provides BrowserClient (CDP client), CookieJar, connect_browser, get_active_tab.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import pickle
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from ai_dev_browser.cdp import (
    browser as cdp_browser,
)
from ai_dev_browser.cdp import (
    network as cdp_network,
)
from ai_dev_browser.cdp import (
    storage,
)
from ai_dev_browser.cdp import (
    target as cdp_target,
)

from ._scope import settle
from ._tab import Tab
from ._transport import CDPConnection, LocalEndpoint
from .config import (
    DEFAULT_DEBUG_HOST,
    DEFAULT_DEBUG_PORT,
    DESKTOP_MIN_WIDTH,
    TAB_URL_ENV,
    resolve_dialog_policy,
    resolve_viewport,
)

logger = logging.getLogger(__name__)


# =============================================================================
# CookieJar
# =============================================================================


class CookieJar:
    """Cookie management via CDP storage commands.

    Cookie management via CDP storage commands.
    """

    def __init__(self, browser: BrowserClient):
        self._browser = browser

    def _get_connection(self) -> CDPConnection:
        """Get a working connection for cookie operations.

        Uses the browser-level connection (which is always connected).
        Tab connections may not be established yet.
        """
        return self._browser.connection

    async def get_all(self) -> list:
        """Get all browser cookies."""
        conn = self._get_connection()
        return await conn.send(storage.get_cookies(), _is_update=True)

    async def save(self, file: str = ".session.dat", pattern: str = ".*"):
        """Save cookies to file (JSON format).

        Args:
            file: Path to save cookies.
            pattern: Regex pattern to filter cookies.
        """
        cookies = await self.get_all()
        if not cookies:
            return

        pat = re.compile(pattern)
        matched = []
        for cookie in cookies:
            cookie_dict = (
                cookie.to_json() if hasattr(cookie, "to_json") else str(cookie)
            )
            if pat.search(str(cookie_dict)):
                matched.append(cookie_dict)

        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(matched, fh, indent=2)
        logger.debug("Saved %d cookies to %s", len(matched), path)

    async def load(self, file: str = ".session.dat", pattern: str = ".*"):
        """Load cookies from file (JSON format, with pickle fallback).

        Args:
            file: Path to cookie file.
            pattern: Regex pattern to filter cookies on load.
        """
        path = Path(file)
        if not path.exists():
            logger.debug("Cookie file not found: %s", path)
            return

        # Try JSON first, fall back to pickle for old files
        cookies = None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            # Convert JSON dicts back to Cookie objects
            cookies = [cdp_network.Cookie.from_json(c) for c in raw]
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError):
            # Fall back to legacy pickle format
            try:
                with open(path, "rb") as fh:
                    cookies = pickle.load(fh)
                logger.debug("Loaded legacy pickle cookies from %s", path)
            except Exception as e:
                logger.warning("Failed to load cookies from %s: %s", path, e)
                return

        if not cookies:
            return

        pat = re.compile(pattern)
        matched = []
        for cookie in cookies:
            cookie_dict = (
                cookie.to_json() if hasattr(cookie, "to_json") else str(cookie)
            )
            if pat.search(str(cookie_dict)):
                matched.append(cookie)

        if matched:
            conn = self._get_connection()
            await conn.send(storage.set_cookies(matched), _is_update=True)  # type: ignore[arg-type]
            logger.debug("Loaded %d cookies from %s", len(matched), path)

    async def clear(self):
        """Clear all browser cookies."""
        conn = self._get_connection()
        await conn.send(storage.clear_cookies(), _is_update=True)


# =============================================================================
# BrowserClient
# =============================================================================


class BrowserClient:
    """CDP browser client.

    Manages the browser-level WebSocket connection, target discovery,
    tab lifecycle, and cookies.
    """

    # A WebSocket and its listener belong to the event loop that opened them.
    _instances: dict[tuple[asyncio.AbstractEventLoop, str, int], "BrowserClient"] = {}

    @staticmethod
    def _cache_key(host: str, port: int) -> tuple[asyncio.AbstractEventLoop, str, int]:
        return asyncio.get_running_loop(), host, port

    @classmethod
    def _retire_closed_loop_clients(cls) -> None:
        for key in tuple(cls._instances):
            if key[0].is_closed():
                cls._instances.pop(key, None)

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.targets: list[Tab] = []
        self.connection: CDPConnection | None = None
        self._cookies: CookieJar | None = None
        # "extension" when driving the user's real browser via the bridge (set by
        # connect_extension); None for a normal CDP Chrome. get_active_tab reads
        # it to skip page-only setup that's meaningless against a real browser.
        self.transport: str | None = None
        self._session_query = ""
        self._automation_target_id: str | None = None

    @classmethod
    async def connect(
        cls, host: str, port: int, ws_url: str | None = None
    ) -> BrowserClient:
        """Connect to an existing Chrome instance via CDP.

        Reuses a live connection for the same host and port on this event loop.

        `ws_url` overrides the browser-level WebSocket URL and skips the
        `http://host:port/json/version` discovery — the extension bridge speaks
        CDP but serves no HTTP endpoint, so it passes its fixed browser-level URL
        directly. Everything downstream (per-tab connections, Target discovery)
        is identical to a real CDP Chrome.
        """
        key = cls._cache_key(host, port)
        cls._retire_closed_loop_clients()

        # Reuse existing connection if alive
        existing = cls._instances.get(key)
        requested_session = (
            "?session=" + ws_url.split("?session=", 1)[1]
            if ws_url and "?session=" in ws_url
            else ""
        )
        if (
            existing
            and existing.connection
            and not existing.connection.closed
            and existing._session_query == requested_session
        ):
            # Refresh target list
            await existing.update_targets()
            return existing

        # Close stale instance if any
        if existing:
            await existing.close()

        instance = cls(host, port)
        if ws_url and "?session=" in ws_url:
            instance._session_query = "?session=" + ws_url.split("?session=", 1)[1]

        # 1. Get WebSocket URL (or use the caller-supplied one, e.g. the bridge)
        ws_url = ws_url or await instance._get_ws_url()

        # 2. Connect browser-level WebSocket
        instance.connection = CDPConnection(ws_url)
        await instance.connection.connect()

        # 3. Set up target discovery and get initial targets
        await instance.connection.send(
            cdp_target.set_discover_targets(discover=True), _is_update=True
        )
        await instance.update_targets()

        cls._instances[key] = instance
        return instance

    async def close(self):
        """Close all WebSocket connections (browser + tabs)."""
        # Close tab connections
        for tab in self.targets:
            if not tab._connection.closed:
                await tab._connection.disconnect()
        self.targets.clear()

        # Close browser-level connection
        if self.connection and not self.connection.closed:
            await self.connection.disconnect()

        # Remove from cache
        key = self._cache_key(self.host, self.port)
        if BrowserClient._instances.get(key) is self:
            del BrowserClient._instances[key]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.close()

    async def _get_ws_url(self) -> str:
        """Discover WebSocket URL via Chrome HTTP debug API."""
        url = f"http://{self.host}:{self.port}/json/version"
        loop = asyncio.get_running_loop()

        for attempt in range(5):
            try:
                from .port import _open_chrome_http

                resp = await loop.run_in_executor(
                    None, _open_chrome_http, url, self.host, 2
                )
                info = json.loads(resp.read())
                return info["webSocketDebuggerUrl"]
            except Exception:
                if attempt == 4:
                    raise
                await asyncio.sleep(0.5)
        raise ConnectionError(f"Failed to get WebSocket URL from {url}")

    @property
    def tabs(self) -> list[Tab]:
        """Page-type targets only."""
        return [t for t in self.targets if getattr(t._target, "type_", "") == "page"]

    @property
    def main_tab(self) -> Tab | None:
        """First tab."""
        tabs = self.tabs
        return tabs[0] if tabs else None

    @property
    def cookies(self) -> CookieJar:
        if not self._cookies:
            self._cookies = CookieJar(self)
        return self._cookies

    async def get(
        self, url: str = "about:blank", tab_new: bool = False, new_window: bool = False
    ) -> Tab:
        """Open URL in new tab or navigate existing tab."""
        target_id = await self.connection.send(
            cdp_target.create_target(url, new_window=new_window)
        )
        await asyncio.sleep(0.5)
        await self.update_targets()
        # Find the newly created tab
        for t in self.targets:
            if t._target.target_id == target_id:
                return t
        # Fallback: return last tab
        return self.targets[-1] if self.targets else None

    def _page_endpoint(self, tid: str) -> str | LocalEndpoint:
        return f"ws://{self.host}:{self.port}/devtools/page/{tid}{self._session_query}"

    def _add_tab(self, info: cdp_target.TargetInfo) -> Tab:
        tab = Tab(self._page_endpoint(info.target_id), target=info, browser=self)
        self.targets.append(tab)
        return tab

    @asynccontextmanager
    async def isolated_tab(
        self, url: str = "about:blank", *, new_window: bool = True
    ) -> AsyncIterator[Tab]:
        """Create a fresh Chrome context and yield its exact initial tab.

        The scope owns a separate browser connection so Chrome can dispose of
        the context if creation loses its receipt or the connection drops.
        The caller's existing connection and pages are preserved.
        Wait for the initial document or application state before using it
        when a URL is supplied. Chrome can report the target during navigation.
        """
        if (
            self.transport == "extension"
            or not self.connection
            or self.connection.closed
        ):
            raise ValueError(
                "isolated_tab requires an existing direct Chrome connection"
            )
        owner = CDPConnection(self.connection.websocket_url)
        context_id = None
        socket = None
        failed = False
        try:
            await settle(owner.connect())
            socket = owner._websocket

            async def create_context():
                nonlocal context_id
                context_id = await owner.send(
                    cdp_target.create_browser_context(dispose_on_detach=True)
                )

            await settle(create_context())
            target_id = await settle(
                owner.send(
                    cdp_target.create_target(
                        url, browser_context_id=context_id, new_window=new_window
                    )
                )
            )
            info = await settle(owner.send(cdp_target.get_target_info(target_id)))
            if (
                info.target_id != target_id
                or info.browser_context_id != context_id
                or info.type_ != "page"
            ):
                raise RuntimeError("Chrome did not confirm the isolated page target")
            tab = next((t for t in self.targets if t.target_id == target_id), None)
            yield self._add_tab(info) if tab is None else tab
        except BaseException:
            failed = True
            raise
        finally:

            async def dispose():
                try:
                    if (
                        context_id is not None
                        and owner._websocket is socket
                        and not owner.closed
                    ):
                        await owner.send(cdp_target.dispose_browser_context(context_id))
                finally:
                    await owner.disconnect()
                    if context_id is not None:
                        for tab in tuple(self.targets):
                            if tab.target.browser_context_id == context_id:
                                self.targets.remove(tab)
                                await tab.close()

            try:
                await settle(dispose())
            except Exception:
                if not failed:
                    raise
                logger.warning("Could not confirm disposal of the isolated context")

    async def update_targets(self):
        """Sync target list with Chrome."""
        result = await self.connection.send(cdp_target.get_targets())
        # result is list[TargetInfo]
        target_infos = result if isinstance(result, list) else [result]
        existing = {t.target_id: t for t in self.targets}
        for info in target_infos:
            if info.target_id in existing:
                existing[info.target_id]._target = info
            else:
                self._add_tab(info)

        # Remove targets that no longer exist (and close their WebSockets)
        current_ids = {info.target_id for info in target_infos}
        kept = []
        for t in self.targets:
            if t._target.target_id in current_ids:
                kept.append(t)
            elif not t._connection.closed:
                await t._connection.disconnect()
        self.targets = kept


# =============================================================================
# Public API (same signatures as before)
# =============================================================================


def _resolve_port(port: int | None) -> int:
    """Resolve a Chrome debug port using the same precedence as CLI tools.

    Order: explicit arg → `AI_DEV_BROWSER_PORT` env var → workspace scan
    (find_workspace_chromes) → DEFAULT_DEBUG_PORT as last resort.

    Mirrors `_cli.py` resolution so Python callers that do
    `connect_browser()` without an argument behave the same as
    `python -m ai_dev_browser.tools.<name>` without `--port`.
    """
    if port is not None:
        return port

    import os as _os

    env = _os.environ.get("AI_DEV_BROWSER_PORT")
    if env:
        try:
            return int(env)
        except ValueError:
            pass

    from .port import find_workspace_chromes

    for candidate, _pid in find_workspace_chromes():
        return candidate

    return DEFAULT_DEBUG_PORT


async def connect_browser(
    host: str = DEFAULT_DEBUG_HOST,
    port: int | None = None,
    session_id: str | None = None,
) -> BrowserClient:
    """Connect to an existing Chrome instance.

    Reuses the existing connection for the same host:port if alive.
    Supports context manager: `async with connect_browser() as browser: ...`.

    When `port` is omitted, resolves via the same precedence as CLI
    tools (explicit → `AI_DEV_BROWSER_PORT` env → workspace Chrome
    scan → default). Lets Python scripts start with `browser = await
    connect_browser()` without hard-coding a port — matches the
    zero-arg CLI invocation.

    Args:
        host: Chrome debugging host.
        port: Chrome debugging port. None → auto-detect.
        session_id: Bind to a lifecycle identity from browser_start/connect;
            refuses a replaced browser or closed original page before input.

    Returns:
        BrowserClient instance (also usable as async context manager).

    Raises:
        ConnectionError: If unable to connect.
    """
    expected = None
    if session_id:
        from . import _session
        from .errors import SessionError
        from .port import _query_chrome_guid

        expected = _session.read(session_id)
        if expected["transport"] != "cdp" or (
            port is not None and port != expected["port"]
        ):
            raise ValueError("CDP port/transport does not match session_id")
        port = expected["port"]
        if (
            host != DEFAULT_DEBUG_HOST
            or "cdp-" + (_query_chrome_guid(port) or "") != session_id
        ):
            raise SessionError(
                "The original CDP browser is gone or replaced; no input replayed"
            )
    resolved_port = _resolve_port(port)
    try:
        browser = await BrowserClient.connect(host=host, port=resolved_port)
        browser._automation_target_id = (expected or {}).get("automation_target_id")
        if (
            expected
            and expected.get("automation_target_id")
            and expected["automation_target_id"]
            not in {str(t._target.target_id) for t in browser.tabs}
        ):
            await browser.close()
            raise SessionError(
                "Original page target is closed; inspect current state", "target_closed"
            )
        return browser
    except Exception as e:
        if getattr(e, "error_code", None):
            raise
        raise ConnectionError(
            f"Failed to connect to Chrome on {host}:{resolved_port}: {e}"
        ) from e


async def get_active_tab(
    browser: BrowserClient | None = None,
    url_contains: str | None = None,
) -> Tab:
    """Get the tab to act on.

    When `browser` is omitted, auto-connects via `connect_browser()`
    (which itself auto-detects a workspace Chrome port). Lets Python
    scripts collapse `browser = await connect_browser(); tab = await
    get_active_tab(browser)` into a single `tab = await
    get_active_tab()` when they don't need to hold the browser handle.

    A browser bound by session_id selects its original automation target by
    default. An explicit url_contains selects another page, including an OAuth
    child. A closed original target raises SessionError before input.

    **There is no "active tab" in CDP.** Nothing in the protocol reports which
    window has focus, so with more than one page target the choice is a guess:
    the first one whose URL isn't `about:*`, in whatever order the browser
    listed them. On a plain Chrome with one tab that guess is always right. On a
    browser with several page targets — an Electron app with background or
    hidden windows, a Chrome with many tabs — it can land anywhere, and every
    tool in this library then silently acts on the wrong page.

    `url_contains` replaces the guess with a statement. Give it a substring of
    the URL you mean (`":5173"`, `"/checkout"`) and the tab is chosen, not
    inferred. Set `AI_DEV_BROWSER_TAB_URL` to apply it to every call in a
    process without threading the argument through, and every CLI tool takes
    `--tab-url` for the same reason.

    Args:
        browser: BrowserClient instance. None → auto-connect.
        url_contains: Substring the target tab's URL must contain. Falls back to
            `$AI_DEV_BROWSER_TAB_URL`. When it matches nothing, that's an error
            rather than a silent fall-through to the guess — you asked for a
            specific tab, so acting on a different one is never what you wanted.

    Returns:
        The selected tab, or a fresh blank one if the browser has no page target.

    Raises:
        ValueError: `url_contains` was given and no page target matched.
    """
    if browser is None:
        browser = await connect_browser()

    async def _prepared(tab: Tab) -> Tab:
        # Auto-handle JS dialogs FIRST: an open alert/confirm/prompt blocks the
        # render thread, so it would hang the viewport probe below (and every
        # later renderer command). Register the handler for dialogs that open
        # during this session, then clear any that's already showing — the
        # handle command works even while the renderer is blocked. SSOT: the
        # policy lives in resolve_dialog_policy(); None = the consumer opted out
        # (AI_DEV_BROWSER_DIALOG=off) to drive dialogs via dialog_respond.
        from .dialog import _handle_dialog, _setup_auto_dialog_handler

        dialog_policy = resolve_dialog_policy()
        if dialog_policy is not None:
            accept = dialog_policy == "accept"
            try:
                await _setup_auto_dialog_handler(tab, accept=accept)
                await _handle_dialog(tab, accept=accept)
            except Exception:
                pass  # best-effort; never block tab acquisition on dialog setup

        # Re-assert the proxy-consistent identity (timezone / geolocation /
        # explicit locale) recorded at browser_start. Emulation.* overrides are
        # per-session and every tool call is a fresh session, so re-applying here
        # — like the viewport below — is what makes them survive new session /
        # new tab / navigation (the three places a one-shot cdp_send override
        # died). A launch with no proxy / no overrides stores no identity → skip.
        from . import registry
        from .identity import apply_identity

        try:
            port = getattr(browser, "port", None)
            identity = registry.read_identity(port) if port is not None else None
            if identity:
                await apply_identity(tab, identity)
        except Exception:
            pass  # best-effort; never block tab acquisition on identity setup

        # Skip the render-viewport override entirely in EXTENSION transport: it
        # drives the user's REAL browser, where forcing a render viewport on
        # their tab is both undesirable and unroutable — setDeviceMetricsOverride
        # returns "no target" when no tab is attached, and this one unwrapped
        # step (unlike the best-effort dialog/identity steps above) took down
        # EVERY tool through get_active_tab, including tab_list / cookies that
        # need no page target at all.
        if getattr(browser, "transport", None) == "extension":
            return tab

        # An explicit window_set is recorded per instance and re-asserted here
        # every call — so an intentional narrow/mobile viewport persists instead
        # of being clobbered by the desktop default below (a tab below the
        # desktop threshold would otherwise be forced wide on the next call,
        # which made mobile-layout testing impossible). Idempotent: only re-set
        # when the width actually differs. Best-effort — a viewport that can't be
        # applied must never fail the whole acquisition (see extension note).
        try:
            recorded_vp = registry.read_viewport(port) if port is not None else None
        except Exception:
            recorded_vp = None
        if recorded_vp:
            try:
                current = await tab.evaluate("window.innerWidth", return_by_value=True)
                if (
                    not isinstance(current, (int, float))
                    or int(current) != recorded_vp[0]
                ):
                    await tab.set_viewport(*recorded_vp)
            except Exception:
                pass  # best-effort; never block tab acquisition on the viewport
            return tab

        # Otherwise give every tab a desktop render viewport so responsive apps
        # don't collapse to mobile layout. SSOT: the size lives in
        # resolve_viewport(); None means the consumer opted out
        # (AI_DEV_BROWSER_VIEWPORT=native).
        #
        # Only *establish* it when the tab is currently mobile-width — an
        # already-desktop viewport (our default from a prior command) is left
        # as-is. That keeps the default idempotent and avoids re-laying-out a
        # heavy page on every call.
        viewport = resolve_viewport()
        if viewport is None:
            return tab
        try:
            current = await tab.evaluate("window.innerWidth", return_by_value=True)
            if not isinstance(current, (int, float)) or current < DESKTOP_MIN_WIDTH:
                await tab.set_viewport(*viewport)
        except Exception:
            pass  # best-effort; never block tab acquisition on the viewport
        return tab

    page_targets = [
        t for t in browser.targets if getattr(t._target, "type_", "") == "page"
    ]

    def _url(tab: Tab) -> str:
        return getattr(tab._target, "url", "") or ""

    def _path_part(u: str) -> str:
        # scheme + host + path, without ?query / #fragment
        return u.split("#", 1)[0].split("?", 1)[0]

    wanted = url_contains or os.environ.get(TAB_URL_ENV) or ""

    async def ownership_missing(target_id=None):
        if browser.transport != "extension":
            return
        from ._transport import OwnershipProtocolError
        from .cdp import _get_cdp_command

        if target_id:
            # The extension knows whether the original target closed, was
            # replaced, or had its consent revoked; never guess from URL alone.
            await browser.connection.send(
                cdp_target.get_target_info(cdp_target.TargetID(target_id))
            )
        state = await browser.connection.send(
            _get_cdp_command("AiDevBrowser.debugState", {})
        )
        if not wanted and state.get("mainTabId") is not None:
            await browser.connection.send(
                cdp_target.get_target_info(cdp_target.TargetID(str(state["mainTabId"])))
            )
        error = OwnershipProtocolError(
            {
                "message": "No owned page matches the selection; inspect ownership history before further input",
                "data": {
                    "adbOwnership": {
                        "state": "unowned",
                        "requested_url": _path_part(wanted),
                        "target_states": state.get("targetStates", []),
                        "ownership_log": state.get("ownershipLog", []),
                        "open_targets": [
                            {"target_id": str(t.target_id), "url": _path_part(_url(t))}
                            for t in page_targets
                        ],
                    }
                },
            }
        )
        error.error_code = "not_found"
        raise error

    if not wanted and browser._automation_target_id:
        from .errors import SessionError

        for target in page_targets:
            if str(target._target.target_id) == browser._automation_target_id:
                return await _prepared(target)
        await ownership_missing(browser._automation_target_id)
        raise SessionError(
            "Original page target is closed; inspect current state", "target_closed"
        )
    if wanted:
        # Prefer a match in the URL's scheme+host+path over one that only hits
        # the query string. Otherwise a substring buried in an OAuth
        # `redirect_uri=` (or any `?...=<target-url>` param) silently hijacks
        # the selection to the login/redirect tab instead of the real page.
        for tab in page_targets:
            if wanted in _path_part(_url(tab)):
                return await _prepared(tab)
        # Fall back to a full-URL substring match so an intentional
        # query-param selector still works when nothing matches the path.
        for tab in page_targets:
            if wanted in _url(tab):
                return await _prepared(tab)
        await ownership_missing()
        raise ValueError(
            f"No tab whose URL contains {wanted!r}. Open page targets: "
            f"{[_url(t) for t in page_targets] or 'none'}"
        )

    for tab in page_targets:
        url = _url(tab)
        if url and not url.startswith("about:"):
            return await _prepared(tab)

    if page_targets:
        return await _prepared(page_targets[0])

    # An extension must never replace revoked consent with a new implicit tab.
    await ownership_missing()
    # CDP's caller-owned browser can create its first page.
    return await _prepared(await browser.get("about:blank"))


async def _require_extension_page(browser: BrowserClient, target_id: str | None):
    """Check the selected identity without creating or adopting a page."""
    if target_id and target_id in {str(tab.target_id) for tab in browser.tabs}:
        return
    from ._transport import OwnershipProtocolError
    from .cdp import _get_cdp_command

    if target_id:
        # Preserve Chrome's authoritative revoked/replaced/closed distinction.
        await browser.connection.send(
            cdp_target.get_target_info(cdp_target.TargetID(target_id))
        )
    state = await browser.connection.send(
        _get_cdp_command("AiDevBrowser.debugState", {})
    )
    main = state.get("mainTabId")
    if main is not None:
        await browser.connection.send(
            cdp_target.get_target_info(cdp_target.TargetID(str(main)))
        )
    raise OwnershipProtocolError(
        {
            "message": "The original automation page is unavailable; inspect state before starting a new session",
            "data": {
                "adbOwnership": {
                    "state": "closed",
                    "target_id": target_id,
                    "target_states": state.get("targetStates", []),
                    "ownership_log": state.get("ownershipLog", []),
                }
            },
        }
    )


async def connect_extension(session_id: str | None = None) -> BrowserClient:
    """Attach to the user's REAL browser via the bridge extension.

    Ensures the local bridge daemon is running and an extension has dialed in,
    then returns a `BrowserClient` wired to the bridge. The bridge is a CDP
    multiplexer, so this is a *real* BrowserClient — every ordinary tab tool
    (`tab_list` / `tab_switch` / `get_active_tab`) and the cookie store work
    exactly as they do on a `--remote-debugging-port` Chrome, no extension-
    specific code path. Drives your live profile: a dedicated automation tab, no
    viewport override, and it follows popups/new tabs your automation opens (an
    OAuth account-chooser, a magic-link tab) while never touching your own tabs.

    Before initial workflow input, call browser_connect(transport="extension")
    and resolve any extension_warning about the actual loaded version. Bind its
    returned session_id here; an ordinary extension reload can replace the session.

    Pair with `get_active_tab(browser, url_contains=...)` to pick the tab, same
    as CDP mode.

    Raises:
        ConnectionError: the bridge won't start, or the extension isn't loaded /
            connected — the message carries the exact "Load unpacked" steps.
    """
    from .ext_bridge import (
        EXTENSION_BRIDGE_PORT,
        ensure_bridge_running,
        wait_for_extension,
    )
    from .extension import extension_load_instructions

    if not ensure_bridge_running():
        raise ConnectionError(
            f"Could not start the extension bridge on port {EXTENSION_BRIDGE_PORT}."
        )
    # Wait for the extension to dial in (auto-started daemon; a just-reloaded
    # extension reconnects within a few seconds). Fail with honest guidance —
    # "no extension connected" — rather than a cryptic first-command error.
    status = await wait_for_extension(timeout=6.0)
    if not status:
        raise ConnectionError(
            "Extension transport isn't ready — no extension has connected to the "
            "bridge. Load/enable the ai-dev-browser extension in a running Chrome "
            "(if you just reloaded it, wait a moment and retry).\n\n"
            + extension_load_instructions()
        )
    if session_id:
        from . import _session
        from .errors import SessionError

        expected = _session.read(session_id)
        if expected["transport"] != "extension":
            raise ValueError("session_id does not belong to extension transport")
        if "extension-" + (status.get("session_id") or "") != session_id or status.get(
            "profile_id"
        ) != expected.get("profile_id"):
            raise SessionError(
                "Connected Chrome/profile differs from the requested session; no input replayed"
            )
    try:
        # The bridge serves no HTTP; hand BrowserClient the fixed browser-level
        # WS URL so it skips /json/version discovery. Everything else is the
        # normal CDP path.
        browser = await BrowserClient.connect(
            host="127.0.0.1",
            port=EXTENSION_BRIDGE_PORT,
            ws_url=f"ws://127.0.0.1:{EXTENSION_BRIDGE_PORT}/devtools/browser"
            + (f"?session={status['session_id']}" if status.get("session_id") else ""),
        )
        # Mark the transport so get_active_tab can skip page-only setup (the
        # render-viewport override) that is meaningless / unroutable against the
        # user's real browser — see _prepared.
        browser.transport = "extension"
        browser._automation_target_id = (
            expected.get("automation_target_id") if session_id else None
        )
        if session_id:
            try:
                await _require_extension_page(
                    browser, expected.get("automation_target_id")
                )
                if expected.get("automation_target_id") != status.get(
                    "automation_target_id"
                ):
                    raise SessionError(
                        "Original automation page changed; inspect current state",
                        "target_closed",
                    )
            except Exception:
                await browser.close()
                raise
        return browser
    except Exception as e:
        if getattr(e, "error_code", None):
            raise
        raise ConnectionError(
            "Extension transport isn't ready (the bridge extension isn't "
            f"connected): {e}\n\n{extension_load_instructions()}"
        ) from e


async def graceful_close_browser(
    host: str = DEFAULT_DEBUG_HOST,
    port: int = DEFAULT_DEBUG_PORT,
) -> bool:
    """Send CDP Browser.close() to gracefully shut down Chrome.

    This flushes cookies and other profile data to disk before exiting.
    Creates a temporary connection just for the close command.

    Args:
        host: Chrome debugging host
        port: Chrome debugging port

    Returns:
        True if close command was sent successfully, False on error.
    """
    try:
        # Get WebSocket URL
        url = f"http://{host}:{port}/json/version"
        loop = asyncio.get_running_loop()
        from .port import _open_chrome_http

        resp = await loop.run_in_executor(None, _open_chrome_http, url, host, 2)
        info = json.loads(resp.read())
        ws_url = info["webSocketDebuggerUrl"]

        # Connect and send Browser.close
        conn = CDPConnection(ws_url)
        await conn.connect()
        try:
            await conn.send(cdp_browser.close(), _is_update=True)
        except Exception:
            # Connection may close before we get a response — that's expected
            pass
        finally:
            if not conn.closed:
                await conn.disconnect()

        # Remove cached BrowserClient for this port
        key = BrowserClient._cache_key(host, port)
        existing = BrowserClient._instances.pop(key, None)
        if existing:
            existing.connection = None  # Already closed
            existing.targets.clear()

        return True
    except Exception as e:
        logger.debug("graceful_close_browser failed for %s:%d: %s", host, port, e)
        return False
