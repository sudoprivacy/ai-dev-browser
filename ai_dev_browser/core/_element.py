"""Element class and DOM tree utilities."""

from __future__ import annotations

import logging
import typing
from contextlib import asynccontextmanager
from uuid import uuid4

from ai_dev_browser.cdp import dom, input_ as cdp_input, overlay, page, runtime

from ._js import unwrap
from ._scope import settle
from ._transport import ProtocolException
from .errors import RetainedElementError

if typing.TYPE_CHECKING:
    from ._tab import Tab

logger = logging.getLogger(__name__)


# `get_element_by_ref` used to live here. It doesn't belong: a `ref` is an
# accessibility-tree name minted by snapshot.py, and this is the DOM layer that
# _tab.py sits on — the bottom of the stack has no business knowing the top's
# naming scheme. It also meant the ref grammar was parsed in two places, here
# and in ax._parse_ref. It now lives in ax.py, on top of the one parser.


# =============================================================================
# DOM tree utilities
# =============================================================================


def filter_recurse(doc, predicate):
    """Find first node in DOM tree matching predicate (depth-first, incl. shadow DOM)."""
    if not hasattr(doc, "children") or not doc.children:
        return None
    for child in doc.children:
        if predicate(child):
            return child
        if child.shadow_roots:
            result = filter_recurse(child.shadow_roots[0], predicate)
            if result:
                return result
        result = filter_recurse(child, predicate)
        if result:
            return result
    return None


def filter_recurse_all(doc, predicate):
    """Find all nodes in DOM tree matching predicate (depth-first, incl. shadow DOM)."""
    if not hasattr(doc, "children") or not doc.children:
        return []
    out = []
    for child in doc.children:
        if predicate(child):
            out.append(child)
        if child.shadow_roots:
            out.extend(filter_recurse_all(child.shadow_roots[0], predicate))
        out.extend(filter_recurse_all(child, predicate))
    return out


# =============================================================================
# Position
# =============================================================================


class Position:
    """Element position from content quads."""

    def __init__(self, points):
        (
            self.left,
            self.top,
            _right_top_x,
            _right_top_y,
            self.right,
            self.bottom,
            _left_bottom_x,
            _left_bottom_y,
        ) = points
        self.x = self.left
        self.y = self.top
        self.width = self.right - self.left
        self.height = self.bottom - self.top
        self.center = (
            self.left + self.width / 2,
            self.top + self.height / 2,
        )
        self.abs_x: float = 0
        self.abs_y: float = 0

    def __repr__(self):
        return f"<Position(x={self.left}, y={self.top}, width={self.width}, height={self.height})>"


# =============================================================================
# Element
# =============================================================================


def create(node: dom.Node, tab: Tab, tree: dom.Node | None = None) -> Element:
    """Factory for Element objects."""
    return Element(node, tab, tree)


async def _apply_to_object(
    send, object_id, js_function, *, return_by_value, await_promise, user_gesture
):
    remote_object, exception_details = await send(
        runtime.call_function_on(
            js_function,
            object_id=object_id,
            arguments=[runtime.CallArgument(object_id=object_id)],
            return_by_value=True,
            user_gesture=user_gesture,
            await_promise=True if await_promise else None,
        )
    )
    if not return_by_value and exception_details is None:
        return remote_object
    return unwrap(remote_object, exception_details, expression=js_function)


class RetainedElement:
    """A single original DOM object's lifetime within its page and connection."""

    def __init__(self, tab: Tab):
        self._tab = tab
        self._target_id = tab.target.target_id
        self._connection = tab._connection
        self._socket = self._connection._websocket
        self._group = "adb-element-" + uuid4().hex
        self._object_id: runtime.RemoteObjectId | None = None
        self._closed = False

    def _same_connection(self) -> bool:
        return (
            self._tab.target.target_id == self._target_id
            and self._tab._connection is self._connection
            and self._connection._websocket is self._socket
            and not self._connection.closed
        )

    def _require_connection(self) -> None:
        if not self._same_connection():
            raise RetainedElementError(
                "Original element connection is no longer available",
                "element_connection_lost",
            )

    async def _send_original(self, command, *, timeout: float | None = None):
        self._require_connection()
        try:
            result = await self._connection.send(
                command, _is_update=True, timeout=timeout, reconnect=False
            )
        except ProtocolException as error:
            self._require_connection()
            if (
                self._object_id
                and error.code == -32000
                and error.message
                in {
                    "Cannot find context with specified id",
                    "Execution context was destroyed.",
                    "Could not find object with given id",
                    "Cannot find object with given id",
                }
            ):
                raise RetainedElementError(
                    "Original JavaScript context is no longer available",
                    "element_context_destroyed",
                ) from error
            raise
        self._require_connection()
        return result

    async def _resolve(self, backend_node_id: dom.BackendNodeId) -> None:
        remote = await settle(
            self._send_original(
                dom.resolve_node(
                    backend_node_id=backend_node_id, object_group=self._group
                )
            )
        )
        self._object_id = remote.object_id
        if not self._object_id:
            raise RetainedElementError(
                "Original node has no JavaScript object", "element_context_destroyed"
            )

    async def apply(
        self,
        js_function: str,
        *,
        await_promise: bool = False,
        timeout: float | None = None,
    ):
        """Run against the original object, even after it is removed from the DOM."""
        if self._closed:
            raise RetainedElementError(
                "Original element scope has ended", "element_handle_closed"
            )

        async def send(command):
            return await self._send_original(command, timeout=timeout)

        return await settle(
            _apply_to_object(
                send,
                self._object_id,
                js_function,
                return_by_value=True,
                await_promise=await_promise,
                user_gesture=False,
            )
        )

    async def is_connected(self) -> bool:
        """True while the original node is in a document, including disabled nodes."""
        result = await self.apply("(node) => node.isConnected")
        if type(result) is not bool:
            raise RetainedElementError(
                "Original node did not report whether it is connected",
                "element_context_destroyed",
            )
        return result

    async def _close(self) -> None:
        self._closed = True
        if self._same_connection():
            await settle(self._send_original(runtime.release_object_group(self._group)))


class Element:
    """Wraps a CDP DOM node with convenience methods.

    Only implements methods used by ai-dev-browser core/:
    click, send_keys, clear_input, get_position, scroll_into_view,
    apply, focus, text, text_all.
    """

    def __init__(self, node: dom.Node, tab: Tab, tree: dom.Node | None = None):
        if not node:
            raise ValueError("node cannot be None")
        self._tab = tab
        self._node = node
        self._tree = tree
        self._remote_object: runtime.RemoteObject | None = None

    @classmethod
    async def from_backend_node(cls, tab: Tab, node_id: int) -> Element:
        node = await tab.send(
            dom.describe_node(backend_node_id=dom.BackendNodeId(node_id), depth=0)
        )
        return cls(node, tab)

    async def release(self):
        """Release a temporary JS handle without removing the DOM node."""
        if self._remote_object and self._remote_object.object_id:
            await self._tab.send(runtime.release_object(self._remote_object.object_id))
            self._remote_object = None

    @property
    def node(self) -> dom.Node:
        return self._node

    @property
    def tab(self) -> Tab:
        return self._tab

    @property
    def backend_node_id(self) -> dom.BackendNodeId:
        return self._node.backend_node_id

    @property
    def node_name(self) -> str:
        return self._node.node_name or ""

    @property
    def node_type(self) -> int:
        return self._node.node_type

    @property
    def remote_object(self) -> runtime.RemoteObject | None:
        return self._remote_object

    @property
    def object_id(self) -> runtime.RemoteObjectId | None:
        if self._remote_object:
            return self._remote_object.object_id
        return None

    @property
    def text(self) -> str:
        """Get text content of this element (first text node)."""
        text_node = filter_recurse(self._node, lambda n: n.node_type == 3)
        if text_node:
            return text_node.node_value or ""
        return ""

    @property
    def text_all(self) -> str:
        """Get concatenated text of this element and all children."""
        text_nodes = filter_recurse_all(self._node, lambda n: n.node_type == 3)
        return " ".join(n.node_value for n in text_nodes if n.node_value)

    async def _resolve(self) -> runtime.RemoteObject:
        """Resolve node to RemoteObject for JS operations."""
        self._remote_object = await self._tab.send(
            dom.resolve_node(backend_node_id=self.backend_node_id)
        )
        return self._remote_object

    @asynccontextmanager
    async def retain(self) -> typing.AsyncIterator[RetainedElement]:
        """Keep this exact node alive across actions until the scope exits."""
        await self._tab._ensure_connected()
        retained = RetainedElement(self._tab)
        failed = False
        try:
            await retained._resolve(self.backend_node_id)
            yield retained
        except BaseException:
            failed = True
            raise
        finally:
            try:
                await retained._close()
            except Exception as error:
                if not failed:
                    raise
                logger.warning(
                    "Original element cleanup could not be confirmed (%s)",
                    type(error).__name__,
                )

    async def apply(
        self,
        js_function: str,
        return_by_value: bool = True,
        *,
        await_promise: bool = False,
    ):
        """Execute JS function on this element and return a plain Python value.

        Args:
            js_function: JS function that receives this element as parameter.
                         e.g. '(el) => el.value' or 'function(el) { el.click() }'
            return_by_value: If True, return the JS value. If False, return RemoteObject.
            await_promise: Wait for a promise returned by the function.

        Raises:
            JsEvaluationError: the function threw. Same contract as
                `Tab.evaluate` — both run page-side JS, so both report a
                page-side throw the same way.
        """
        original = await self._resolve()
        return await _apply_to_object(
            self._tab.send,
            original.object_id,
            js_function,
            return_by_value=return_by_value,
            await_promise=await_promise,
            user_gesture=True,
        )

    async def click(self):
        """Click element via JS el.click()."""
        await self._resolve()
        await self._tab.send(
            runtime.call_function_on(
                "(el) => el.click()",
                object_id=self._remote_object.object_id,
                arguments=[
                    runtime.CallArgument(object_id=self._remote_object.object_id)
                ],
                await_promise=True,
                user_gesture=True,
                return_by_value=True,
            )
        )

    async def mouse_click(self, button: str = "left", modifiers: int = 0):
        """Click element via CDP mouse events (isTrusted=true).

        Automatically scrolls element into view and gets fresh viewport
        coordinates before clicking. More reliable than click() for UI
        frameworks (React, etc.) that depend on real mouse events.

        Args:
            button: "left", "right", or "middle"
            modifiers: Modifier keys bitmask (1=Alt, 2=Ctrl, 4=Meta, 8=Shift)
        """
        await self.scroll_into_view()
        # Re-resolve to get fresh viewport coordinates after scroll
        await self._resolve()
        pos = await self.get_position()
        x, y = pos.center
        await self._tab.mouse_click(x, y, button=button, modifiers=modifiers)

    async def send_keys(self, text: str):
        """Send keystrokes to this element."""
        await self.apply("(elem) => elem.focus()")
        for char in text:
            await self._tab.send(cdp_input.dispatch_key_event("char", text=char))

    async def clear_input(self):
        """Clear an input field."""
        await self.apply('function (element) { element.value = "" }')

    async def get_position(self) -> Position:
        """Get element position in viewport coordinates.

        Always re-resolves the node to get fresh coordinates
        (stale object_id returns stale quads after scroll).
        """
        await self._resolve()
        quads = await self._tab.send(
            dom.get_content_quads(object_id=self._remote_object.object_id)
        )
        if not quads:
            raise Exception(f"Could not find position for {self}")
        return Position(quads[0])

    async def scroll_into_view(self):
        """Scroll element into view if needed."""
        try:
            await self._tab.send(
                dom.scroll_into_view_if_needed(backend_node_id=self.backend_node_id)
            )
        except Exception as e:
            logger.debug("Could not scroll into view: %s", e)

    async def focus(self):
        """Focus this element."""
        await self.apply("(element) => element.focus()")

    async def update(self, _node=None):
        """Re-fetch DOM and update node reference + remote_object."""
        if _node:
            doc = _node
        else:
            doc = await self._tab.send(dom.get_document(-1, True))
        updated = filter_recurse(
            doc, lambda n: n.backend_node_id == self._node.backend_node_id
        )
        if updated:
            self._node = updated
        self._tree = doc
        self._remote_object = await self._tab.send(
            dom.resolve_node(backend_node_id=self._node.backend_node_id)
        )
        return self

    async def mouse_move(self):
        """Move mouse to element center (hover). Scrolls into view first."""
        await self.scroll_into_view()
        await self._resolve()
        pos = await self.get_position()
        x, y = pos.center
        await self._tab.mouse_move(x, y)

    async def get_html(self) -> str:
        """Get element's outerHTML."""
        await self._resolve()
        return await self._tab.send(
            dom.get_outer_html(backend_node_id=self.backend_node_id)
        )

    async def select_option(self) -> dict:
        """Select an enabled native option and read back the original selection."""
        return await self.apply(
            """async (option) => {
                if (!option.isConnected || option.localName !== 'option')
                    return {selected: false, reason: 'expected a connected native option'};
                const select = option.closest('select');
                if (!select)
                    return {selected: false, reason: 'expected a connected native option'};
                if (select.matches(':disabled') || option.matches(':disabled'))
                    return {selected: false, reason: 'native select or option is disabled'};
                if (option.selected) return {selected: true};

                option.selected = true;
                select.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
                select.dispatchEvent(new Event('change', {bubbles: true}));
                await Promise.resolve();

                if (option.isConnected && option.closest('select') === select && option.selected)
                    return {selected: true};
                return {selected: false, reason: 'selection did not persist on the original option'};
            }""",
            await_promise=True,
        )

    async def send_file(self, *paths: str):
        """Set file paths on a file input element."""
        await self._tab.send(
            dom.set_file_input_files(list(paths), backend_node_id=self.backend_node_id)
        )

    async def query_selector(self, selector: str):
        """Find a child element by CSS selector."""
        doc = self._tree or await self._tab.send(dom.get_document(-1, True))
        node_id = await self._tab.send(dom.query_selector(self._node.node_id, selector))
        if not node_id:
            return None
        node = filter_recurse(doc, lambda n: n.node_id == node_id)
        return create(node, self._tab, doc) if node else None

    async def query_selector_all(self, selector: str):
        """Find all child elements by CSS selector."""
        doc = self._tree or await self._tab.send(dom.get_document(-1, True))
        node_ids = await self._tab.send(
            dom.query_selector_all(self._node.node_id, selector)
        )
        if not node_ids:
            return []
        return [
            create(node, self._tab, doc)
            for nid in node_ids
            if (node := filter_recurse(doc, lambda n: n.node_id == nid))
        ]

    async def mouse_drag(self, dest_x: float, dest_y: float, steps: int = 10):
        """Drag from this element to destination. Scrolls into view first.

        Args:
            dest_x: Destination X coordinate
            dest_y: Destination Y coordinate
            steps: Number of intermediate mouse move steps
        """
        await self.scroll_into_view()
        await self._resolve()
        pos = await self.get_position()
        x, y = pos.center
        await self._tab.mouse_drag((x, y), (dest_x, dest_y), steps=steps)

    async def save_screenshot(self, filename: str, format: str = "png") -> str:
        """Take a screenshot of just this element's region.

        Args:
            filename: Path to save screenshot
            format: Image format ("png" or "jpeg")

        Returns:
            File path of saved screenshot
        """
        import base64
        import pathlib

        pos = await self.get_position()
        clip = page.Viewport(
            x=pos.left, y=pos.top, width=pos.width, height=pos.height, scale=1
        )
        format_ = "jpeg" if format.lower() in ("jpg", "jpeg") else "png"
        data = await self._tab.send(page.capture_screenshot(format_=format_, clip=clip))
        pathlib.Path(filename).write_bytes(base64.b64decode(data))
        return filename

    async def highlight_overlay(self, color_r=255, color_g=0, color_b=0, duration=2.0):
        """Highlight this element with a colored overlay (for debugging).

        Args:
            color_r: Red component (0-255)
            color_g: Green component (0-255)
            color_b: Blue component (0-255)
            duration: How long to show highlight in seconds
        """
        import asyncio

        highlight_config = overlay.HighlightConfig(
            content_color=dom.RGBA(r=color_r, g=color_g, b=color_b, a=0.3),
            border_color=dom.RGBA(r=color_r, g=color_g, b=color_b, a=0.8),
        )
        await self._tab.send(
            overlay.highlight_node(
                highlight_config=highlight_config,
                backend_node_id=self.backend_node_id,
            )
        )
        if duration > 0:
            await asyncio.sleep(duration)
            await self._tab.send(overlay.hide_highlight())

    def __repr__(self):
        name = self.node_name
        text = self.text[:30] if self.text else ""
        return f"<Element({name}, text={text!r})>"
