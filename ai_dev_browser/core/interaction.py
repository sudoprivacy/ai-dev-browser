"""Strict test inputs aligned to one stable, reachable DOM node."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from ai_dev_browser.cdp import input_

from ._actionability import ACTIONABILITY_JS
from ._element import Element, RetainedElement
from ._scope import settle
from ._transport import CommandTimeout, ProtocolException
from .mouse import mouse_click, mouse_move

if TYPE_CHECKING:
    from ._tab import Tab

logger = logging.getLogger(__name__)
_Point = tuple[float, float]


class InputReadinessError(RuntimeError):
    """The original target could not be verified before the press or touch."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"Input withheld: {reason}")


_STABLE = """
    function snapshot() {
      if (!el.isConnected) return {reason:'detached'};
      const doc = el.ownerDocument;
      if (doc.hidden) return {reason:doc.hasFocus() ? 'focused_but_hidden' : 'hidden'};
      if (!doc.hasFocus()) return {reason:'unfocused'};
      if (el.matches(':disabled') || el.closest('[aria-disabled="true"]'))
        return {reason:'disabled'};
      if (selector !== null) {
        const matches = doc.querySelectorAll(selector);
        if (matches.length > 1) return {reason:'ambiguous_selector'};
        if (matches.length !== 1 || matches[0] !== el) return {reason:'selector_changed'};
      }
      const state = __actionState(el, el, false, false, null, exact);
      if (state.actionable) {
        const r = el.getBoundingClientRect(), a = __frameMap(el,r.left,r.top,true),
          b = __frameMap(el,r.right,r.bottom,true);
        if (!a || !b) return {reason:'frame_unreachable'};
        state.bounds = [a.x,a.y,b.x,b.y];
      }
      return state;
    }
    function frame() {
      const doc = el.ownerDocument, win = doc.defaultView;
      return new Promise(resolve => {
        function finish(reason) {
          win.clearTimeout(timer);
          win.cancelAnimationFrame(id);
          win.removeEventListener('blur', blur);
          doc.removeEventListener('visibilitychange', visibility);
          resolve(reason);
        }
        function blur() { finish('unfocused'); }
        function visibility() { finish('hidden'); }
        const id = win.requestAnimationFrame(() => finish(null));
        const timer = win.setTimeout(
          () => finish('not_painting'), Math.max(0, paintDeadline - performance.now())
        );
        win.addEventListener('blur', blur);
        doc.addEventListener('visibilitychange', visibility);
      });
    }
    let current = snapshot();
    if (!current.actionable) return current;
    let reason = await frame();
    if (reason) return {reason};
    const first = snapshot();
    if (!first.actionable) return first;
    reason = await frame();
    if (reason) return {reason};
    current = snapshot();
    if (!current.actionable) return current;
    if (JSON.stringify(first.bounds) !== JSON.stringify(current.bounds) ||
        first.point.x !== current.point.x || first.point.y !== current.point.y)
      return {reason:'moving'};
    return current;
"""


async def _sample(
    original: RetainedElement,
    deadline: float,
    selector: str | None,
    exact: _Point | None,
):
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise InputReadinessError("deadline")
    point = None if exact is None else {"x": exact[0], "y": exact[1]}
    # Both paints share the caller's remaining budget. A slow frame after
    # hover must not force another pointer move or skip the second sample.
    budget_ms = int(min(remaining * 1000, 2**31 - 1))
    script = (
        "async el => {"
        + ACTIONABILITY_JS
        + f"const selector = {json.dumps(selector)}, exact = {json.dumps(point)};"
        + f"const paintDeadline = performance.now() + {budget_ms};"
        + _STABLE
        + "}"
    )
    try:
        return await original.apply(script, await_promise=True, timeout=remaining)
    except CommandTimeout:
        raise InputReadinessError("target_not_painting") from None


@asynccontextmanager
async def _ready_element(
    tab: Tab, target: Element | str, deadline: float, exact: _Point | None = None
) -> AsyncIterator[tuple[RetainedElement, dict]]:
    if getattr(tab.browser, "transport", None) == "extension":
        raise InputReadinessError("direct_test_page_required")
    selector = target if isinstance(target, str) else None
    if isinstance(target, Element) and target.tab is not tab:
        raise InputReadinessError("original_tab_changed")
    reason = "missing"
    loop = asyncio.get_running_loop()
    while loop.time() < deadline:
        admitted = False
        if isinstance(target, str):
            matches = await tab.query_selector_all(target)
            if len(matches) > 1:
                raise InputReadinessError("ambiguous_selector")
            if not matches:
                await asyncio.sleep(0.025)
                continue
            element = matches[0]
        else:
            element = target
        try:
            async with element.retain() as original:
                while loop.time() < deadline:
                    state = await _sample(original, deadline, selector, exact)
                    if state.get("actionable"):
                        if loop.time() >= deadline:
                            raise InputReadinessError("deadline")
                        admitted = True
                        yield original, state
                        return
                    reason = state["reason"]
                    if reason in {"detached", "selector_changed"}:
                        if selector is None:
                            raise InputReadinessError(reason)
                        break
                    if reason == "ambiguous_selector":
                        raise InputReadinessError(reason)
                    await asyncio.sleep(0.025)
                if loop.time() >= deadline:
                    raise InputReadinessError(reason)
        except ProtocolException as exc:
            if (
                admitted
                or exc.code != -32000
                or exc.message != "No node with given id found"
            ):
                raise
            if selector is None:
                raise InputReadinessError("detached") from None
            reason = "detached"
        await asyncio.sleep(0.025)
    raise InputReadinessError(reason)


async def click_once(tab: Tab, target: Element | str, *, timeout: float = 5) -> None:
    """Dispatch one trusted click after a stable original target survives hover.

    Pass an Element to require its identity or a unique CSS selector to allow
    the node to be found again before positioning the pointer.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    async with _ready_element(tab, target, deadline) as (original, before):
        p = before["point"]
        await mouse_move(tab, p["x"], p["y"], steps=1, human_like=False)
        after = await _sample(
            original, deadline, target if isinstance(target, str) else None, None
        )
        if not after.get("actionable"):
            raise InputReadinessError(after["reason"])
        if after["point"] != p or after["bounds"] != before["bounds"]:
            raise InputReadinessError("target_moved_after_hover")
        if asyncio.get_running_loop().time() >= deadline:
            raise InputReadinessError("deadline")
        await settle(mouse_click(tab, p["x"], p["y"], human_like=False, move=False))


async def touch_once(
    tab: Tab,
    target: Element,
    start: _Point,
    *,
    moves: Sequence[_Point] = (),
    timeout: float = 5,
) -> None:
    """Dispatch one gesture from an exact CSS viewport point on the original node."""
    if not isinstance(target, Element):
        raise TypeError("touch_once needs the original Element")
    path = [tuple(point) for point in (start, *moves)]
    if any(
        len(point) != 2 or not all(math.isfinite(v) for v in point) for point in path
    ):
        raise ValueError("Touch points must contain two finite coordinates")
    deadline = asyncio.get_running_loop().time() + timeout
    initial = path[0][0], path[0][1]
    async with _ready_element(tab, target, deadline, initial):
        target_id = tab.target_id

        async def dispatch(phase, points):
            if tab.target_id != target_id:
                raise InputReadinessError("original_tab_changed")
            await settle(tab.send(input_.dispatch_touch_event(phase, points)))

        ending = False
        try:
            await dispatch("touchStart", [input_.TouchPoint(*initial)])
            for x, y in path[1:]:
                await dispatch("touchMove", [input_.TouchPoint(x, y)])
            ending = True
            await dispatch("touchEnd", [])
        except BaseException:
            if not ending and tab.target_id == target_id:
                try:
                    await dispatch("touchCancel", [])
                except Exception:  # noqa: BLE001 - preserve the original input failure
                    logger.warning(
                        "Could not confirm cancellation of the original touch"
                    )
            raise
