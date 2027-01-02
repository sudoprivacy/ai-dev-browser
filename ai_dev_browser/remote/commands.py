"""Existing checked replay forwarding shared with admitted page input."""

from collections.abc import Awaitable, Callable
from typing import Any

from .cdp import send_command

Assertion = Callable[[], Awaitable[None]]


class _Commands:
    """Typed-protocol forwarding over the SAME already selected page socket."""

    def __init__(self, page: Any, before_mutation: Assertion) -> None:
        self.page = page
        self.before_mutation = before_mutation
        self.release_pending = False

    async def call(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 20
    ) -> Any:
        params = params or {}
        mouse = method == "Input.dispatchMouseEvent"
        key = method == "Input.dispatchKeyEvent"
        phase = params.get("type")
        release = (mouse and phase == "mouseReleased") or (key and phase == "keyUp")
        if not release and method != "Runtime.releaseObject":
            await self.before_mutation()
        # A bounded page action holds at most one button or key. Only count a
        # press after authorization. A timeout can still mean Chrome acted.
        if (mouse and phase == "mousePressed") or (key and phase == "keyDown"):
            self.release_pending = True
        result = await self.page.call(method, params, timeout=timeout)
        if release:
            self.release_pending = False
        return result

    async def send(self, command: Any) -> Any:
        return await send_command(self.call, command)
