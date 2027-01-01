"""Accessibility tree operations for element interaction."""

import asyncio
import json
import logging

from ai_dev_browser.cdp import dom, page
from ai_dev_browser.cdp import input_ as cdp_input

from . import human
from ._actionability import ACTIONABILITY_JS, click_refusal
from ._element import Element
from ._ref import node_id_of, parse_ref
from ._tab import Tab
from .errors import SessionError
from .snapshot import _get_snapshot

logger = logging.getLogger(__name__)


async def get_element_by_ref(tab: Tab, ref: str) -> Element:
    """Resolve a `ref` from `page_discover` into a DOM Element.

    The bridge between the two ways this library names an element: the
    accessibility tree's `ref` and the DOM's `Element`. It belongs in the ref
    layer, not the DOM layer — it used to live in `_element.py`, which put
    knowledge of an AX-tree naming scheme at the bottom of the DOM stack and
    re-implemented the ref grammar to do it. The grammar now lives once, in
    `_ref.py`.

    Args:
        tab: Tab instance
        ref: Element ref from page_discover (e.g., "5#214" or "FRAME_ABC:5#214")

    Returns:
        Element instance

    Raises:
        ValueError: If ref carries no node_id, or the node is gone.
    """
    _, _, node_id = parse_ref(ref)
    if node_id is None:
        raise ValueError(f"Invalid ref format (no node_id): {ref}")

    try:
        return await Element.from_backend_node(tab, node_id)
    except Exception as e:
        raise ValueError(f"Element not found for ref {ref}: {e}") from e


async def _get_frame_id_by_prefix(tab: Tab, prefix: str) -> str | None:
    """Find full frame ID by prefix (e.g., 'FRAME_ABC123' -> full frame ID)."""
    try:
        result = await tab.send(page.get_frame_tree())

        def find_frame(frame_tree):
            frame = frame_tree.frame
            if f"FRAME_{frame.id_[:8]}" == prefix:
                return frame.id_
            if frame_tree.child_frames:
                for child in frame_tree.child_frames:
                    found = find_frame(child)
                    if found:
                        return found
            return None

        return find_frame(result)
    except Exception:
        return None


# --- Robust click: resolve the real clickable target, click, verify, fall back.
# The failure this fixes: a text leaf (Google 2FA option label) is 0x0 or a thin
# sliver, so the AX-node box center is (0,0) or the wrong element and the click
# misses the handler-bearing container. `__pick` climbs to the nearest SIZED,
# clickable ancestor (role / jsaction / onclick / tabindex / cursor:pointer) —
# but keeps an already-clickable-and-sized node as-is, so it never climbs past a
# real target (e.g. a row that click_row_by_text already resolved).
_PICK_CLICKABLE = """
function __pick(el) {
  var ROLES = ['button','link','menuitem','menuitemcheckbox','menuitemradio',
    'option','tab','checkbox','radio','switch'];
  function clickable(n) {
    if (!n || n.nodeType !== 1) return false;
    var tag = n.tagName.toLowerCase();
    if (['a','button','summary','label','select'].indexOf(tag) >= 0) return true;
    var role = n.getAttribute && n.getAttribute('role');
    if (role && ROLES.indexOf(role) >= 0) return true;
    if (n.hasAttribute && (n.hasAttribute('onclick') || n.hasAttribute('jsaction')
      || n.hasAttribute('jsname'))) return true;
    if (typeof n.tabIndex === 'number' && n.tabIndex >= 0) return true;
    try { if (getComputedStyle(n).cursor === 'pointer') return true; } catch (e) {}
    return false;
  }
  function sized(n) {
    try { var r = n.getBoundingClientRect(); return r.width > 0 && r.height > 0; }
    catch (e) { return false; }
  }
  if (clickable(el) && sized(el)) return el;
  var n = el, i;
  for (i = 0; n && i < 10; i++, n = n.parentElement)
    if (clickable(n) && sized(n)) return n;
  for (n = el, i = 0; n && i < 10; i++, n = n.parentElement)
    if (sized(n)) return n;
  return el;
}
"""


async def _click_target(element, human_like, ancestor=True):
    """Validate the shared human offset before passing a point to the actuator."""

    def script(preferred=None):
        picked = "__pick(el)" if ancestor else "el"
        return (
            "(el)=>{"
            + _PICK_CLICKABLE
            + ACTIONABILITY_JS
            + "return __actionState(el,"
            + picked
            + ",true,false,"
            + json.dumps(preferred)
            + ");}"
        )

    target = await element.apply(script())
    if target.get("actionable") and human_like:
        dx, dy = human.calculate_click_offset(
            target["w"],
            target["h"],
            ratio=None if human._config.click_offset_enabled else 0,
        )
        target = await element.apply(
            script([0.5 + dx / target["w"], 0.5 + dy / target["h"]])
        )
    return target


# The dispatch-based rungs fire on the LOCATED element itself (coerced to an
# element if a text node was resolved), NOT __pick's clickable ancestor: the
# handler is often addEventListener'd on the element with no attribute, and
# `bubbles:true` still reaches an ancestor's handler. __pick is only for the
# trusted coordinate click (which needs a real box).
_SYNTH_JS = (
    "(el) => { var t = el && el.nodeType === 1 ? el : (el && el.parentElement);"
    " if (!t) return false;"
    " var r = t.getBoundingClientRect(); var cx = r.x + r.width/2, cy = r.y + r.height/2;"
    " var o = {bubbles:true, cancelable:true, composed:true, clientX:cx, clientY:cy,"
    " button:0, buttons:1};"
    " var seq = ['pointerover','pointerenter','pointerdown','mousedown','pointerup',"
    " 'mouseup','click'];"
    " for (var i=0;i<seq.length;i++){ var ty=seq[i];"
    " try { var E = ty.indexOf('pointer')===0 ? PointerEvent : MouseEvent;"
    " t.dispatchEvent(new E(ty, o)); }"
    " catch (e) { try { t.dispatchEvent(new MouseEvent(ty.replace('pointer','mouse'), o)); }"
    " catch (e2) {} } } return true; }"
)

_JSCLICK_JS = (
    "(el) => { var t = el && el.nodeType === 1 ? el : (el && el.parentElement);"
    " if (t && t.click) { t.click(); return true; } return false; }"
)

_SIG_JS = (
    "(() => ({ url: location.href, title: document.title,"
    " active: (document.activeElement && (document.activeElement.id ||"
    " document.activeElement.tagName)) || '',"
    " len: document.body ? document.body.innerHTML.length : 0 }))()"
)


# Maps the target's viewport centre to SCREEN coordinates for a real OS click:
# window top-left on screen + top-chrome height (tab strip + toolbar) + the
# element's viewport centre — all in CSS/logical pixels (`devicePixelRatio`
# returned too, for a HiDPI adjustment if a platform needs physical px).
_SCREEN_PT_JS = (
    "(el) => { var t = el && el.nodeType === 1 ? el : (el && el.parentElement);"
    " if (!t) return null; var r = t.getBoundingClientRect();"
    " return { cx: r.x + r.width/2, cy: r.y + r.height/2,"
    " screenX: window.screenX, screenY: window.screenY,"
    " top: (window.outerHeight - window.innerHeight),"
    " dpr: window.devicePixelRatio || 1 }; }"
)


def _pyautogui_available() -> bool:
    try:
        import pyautogui  # noqa: F401

        return True
    except Exception:
        return False


async def _os_click(tab: Tab, element: Element) -> bool:
    """Move the REAL OS cursor onto `element` and click it (pyautogui). Returns
    True if the click was dispatched — NOT whether it had an effect; the caller
    verifies. Best-effort: needs the `osinput` extra + a visible, focused window
    (it hijacks the real mouse), and the viewport→screen mapping is approximate
    on HiDPI / multi-monitor. Off unless the caller opted in."""
    try:
        import pyautogui
    except Exception:
        return False
    pt = await element.apply(_SCREEN_PT_JS)
    if not isinstance(pt, dict):
        return False
    try:
        await tab.activate()  # bring the tab/window forward so the click lands
    except Exception:
        pass
    x = pt["screenX"] + pt["cx"]
    y = pt["screenY"] + pt["top"] + pt["cy"]

    def _do():
        pyautogui.moveTo(x, y, duration=0.12)
        pyautogui.click()

    try:
        await asyncio.get_running_loop().run_in_executor(None, _do)
        return True
    except Exception:
        return False


async def _click_changed(tab: Tab, before: dict) -> bool:
    """Did the page observably change since `before` (a `_SIG_JS` snapshot)?
    Lenient (any url/title/activeElement/DOM-length delta) — a false negative
    would trigger a fallback DOUBLE click, which is worse than a false positive."""
    try:
        after = await tab.evaluate(_SIG_JS)
    except Exception:
        return False
    if not isinstance(after, dict) or not isinstance(before, dict):
        return False
    return any(after.get(k) != before.get(k) for k in ("url", "title", "active", "len"))


async def _rung_landed(tab: Tab, before: dict, action) -> bool:
    """Run one click-ladder rung (`action` returns the awaitable that actuates
    it) and report whether the page changed. A rung that RAISES — e.g. a Chrome
    build where `Input.dispatchMouseEvent` times out instead of no-op'ing — is
    swallowed so the ladder falls through to the next rung, which is the whole
    point of having a ladder. Without this, one hanging trusted-click dispatch
    aborted the entire ladder before the dispatch-based rungs (which don't touch
    CDP mouse input) ever ran."""
    try:
        await action()
    except SessionError:
        raise
    except Exception:
        logger.debug("click rung raised; falling through to the next", exc_info=True)
        return False
    await asyncio.sleep(0.35)
    return await _click_changed(tab, before)


async def _click_by_node_id(
    tab: Tab,
    node_id: int,
    human_like: bool = True,
    robust: bool = False,
    os_click: bool = False,
) -> dict:
    """Click element by backend node ID via CDP.

    Args:
        tab: Tab instance
        node_id: Backend DOM node ID
        human_like: Route through the shared human-like actuator (gaussian
            approach path + in-bounds random offset). Same default and same
            meaning as `click_by_text`'s `human_like` — an element is named
            differently by each `*_by_*` tool, but clicked the same way.
        robust: Resolve the nearest sized clickable ancestor (for 0x0/thin text
            leaves), verify a change, and fall back trusted → synthetic pointer
            sequence → JS click. On (adds `verified`, `method`). Off for callers
            that already resolved their exact target (click_row_by_text).

    Returns:
        dict with clicked status (+ `verified`, `method` when robust).
    """
    prepare_input = getattr(tab, "_prepare_input", None)
    if prepare_input:
        await prepare_input()
    try:
        backend_node_id = dom.BackendNodeId(node_id)

        if robust:
            robust_result = await _robust_click(
                tab, backend_node_id, node_id, human_like, os_click=os_click
            )
            if robust_result is not None:
                return robust_result
            # else: no clickable target resolved — fall through to box-model click

        element = await Element.from_backend_node(tab, node_id)
        target = await _click_target(element, human_like, ancestor=False)
        if not target.get("actionable"):
            return {**click_refusal(target), "node_id": node_id}
        x, y = target["point"]["x"], target["point"]["y"]

        if human_like:
            await human.click_box(
                tab, (x, y), target["w"], target["h"], use_offset=False
            )
        else:
            await tab.send(
                cdp_input.dispatch_mouse_event(
                    type_="mousePressed",
                    x=x,
                    y=y,
                    button=cdp_input.MouseButton.LEFT,
                    click_count=1,
                )
            )
            await tab.send(
                cdp_input.dispatch_mouse_event(
                    type_="mouseReleased",
                    x=x,
                    y=y,
                    button=cdp_input.MouseButton.LEFT,
                    click_count=1,
                )
            )
        return {"clicked": True, "node_id": node_id}
    except SessionError:
        raise
    except Exception as e:
        return {"clicked": False, "error": str(e)}


async def _robust_click(
    tab, backend_node_id, node_id, human_like, os_click: bool = False
) -> dict | None:
    """Resolve the real clickable target, click it, verify, and fall through a
    ladder of methods. None ONLY if the element can't be resolved at all (caller
    then tries a plain box-model click).

    A located element must have a visible, reachable hit point before any rung.
    A sized target does not need role/jsaction/onclick attributes: handlers may
    be addEventListener'd. Hidden or covered targets are refused without input.
    `verified` reports an observed change; `method` identifies the rung."""
    try:
        node_info = await tab.send(
            dom.describe_node(backend_node_id=backend_node_id, depth=0)
        )
        element = Element(node_info, tab)
    except SessionError:
        raise
    except Exception:
        return None  # can't resolve the element — caller falls back

    target = await _click_target(element, human_like)
    if not target.get("actionable"):
        return {
            **click_refusal(target),
            "node_id": node_id,
            "target": target.get("tag"),
        }
    have_coords = bool(target.get("found") and target.get("w") and target.get("h"))
    before = await tab.evaluate(_SIG_JS)

    method = None
    # Each rung is guarded (see _rung_landed): a rung that RAISES falls through
    # to the next instead of aborting the ladder, so a broken/hanging
    # Input.dispatchMouseEvent (Chrome builds where it times out) still lands the
    # click via the dispatch-based rungs, which don't touch CDP mouse input.
    # 1) trusted CDP click at the target's centre — the full trusted pointer+
    #    mouse sequence Chrome generates from a real press/release. Only when we
    #    have a verified visible hit point; unusable targets returned above.
    if have_coords:
        cx = target["point"]["x"]
        cy = target["point"]["y"]
        if await _rung_landed(
            tab,
            before,
            lambda: human.click_box(
                tab, (cx, cy), target["w"], target["h"], use_offset=False
            )
            if human_like
            else tab.mouse_click(cx, cy),
        ):
            method = "trusted"
    # 2) full synthetic pointer+mouse sequence dispatched on the element.
    if method is None and await _rung_landed(
        tab, before, lambda: element.apply(_SYNTH_JS)
    ):
        method = "synthetic"
    # 3) plain JS .click() — last resort within CDP.
    if method is None and await _rung_landed(
        tab, before, lambda: element.apply(_JSCLICK_JS)
    ):
        method = "js_click"

    # 4) OS-level real-cursor click — opt-in, for elements even a trusted CDP
    #    click can't drive (some Google SSO options, reCAPTCHA). Moves the real
    #    mouse; needs a visible focused window + the `osinput` extra. _os_click
    #    is itself best-effort (returns False on any failure), so it fits the
    #    same "dispatch, then verify a change" shape.
    if method is None and os_click:
        if await _rung_landed(tab, before, lambda: _os_click(tab, element)):
            method = "os"

    result = {
        "clicked": True,  # a located element always gets a full click attempt
        "verified": method is not None,
        "method": method,
        "node_id": node_id,
        "target": target.get("tag"),
    }
    # Only when nothing worked (OS was the last hope) AND its dependency is the
    # missing piece — never on a click that already succeeded via CDP.
    if os_click and method is None and not _pyautogui_available():
        result["hint"] = (
            "OS-level click needs the osinput extra: "
            "pip install 'ai-dev-browser[osinput]'."
        )
    return result


async def _wait_for_ax_element(
    tab: Tab,
    wait_for_role: str | None = None,
    wait_for_name: str | None = None,
    timeout: float = 5.0,
    interval: float = 0.3,
) -> dict:
    """Wait for an element to appear in the accessibility tree.

    Args:
        tab: Tab instance
        wait_for_role: Role to wait for (e.g., "button", "menu")
        wait_for_name: Name to wait for (substring match)
        timeout: Max wait time in seconds
        interval: Poll interval in seconds

    Returns:
        dict with found status and element info
    """
    if not wait_for_role and not wait_for_name:
        return {"found": True, "skipped": True}

    elapsed = 0.0
    while elapsed < timeout:
        await asyncio.sleep(interval)
        elapsed += interval

        try:
            elements = await _get_snapshot(tab)
            for el in elements:
                role_match = wait_for_role is None or el.get("role") == wait_for_role
                name_match = wait_for_name is None or wait_for_name in el.get(
                    "name", ""
                )
                if role_match and name_match:
                    return {
                        "found": True,
                        "element": {
                            "role": el.get("role"),
                            "name": el.get("name"),
                            "ref": el.get("ref"),
                        },
                    }
        except Exception:
            pass  # Keep trying

    return {"found": False, "timeout": True}


async def _click_ax_element(
    tab: Tab,
    ref: str | None = None,
    node_id: int | None = None,
    wait_for_role: str | None = None,
    wait_for_name: str | None = None,
    wait_timeout: float = 5.0,
    wait_interval: float = 0.3,
    human_like: bool = True,
    os_click: bool = False,
) -> dict:
    """Click element by accessibility tree ref or node_id.

    Use ax_tree (get_accessibility_tree) to get element refs, then this function
    to click them. For stable clicks, pass node_id directly.

    Supports iframe elements with prefixed refs like "FRAME_ABC123:5".

    Args:
        tab: Tab instance
        ref: Element ref from ax_tree (e.g., "5" or "FRAME_ABC123:5" or "5#214")
        node_id: Backend node ID - direct click, no re-fetch needed
        wait_for_role: After click, wait for element with this role
        wait_for_name: After click, wait for element with this name
        wait_timeout: Max time to wait in seconds
        wait_interval: Poll interval in seconds

    Returns:
        dict with clicked status, element info, and optional wait result
    """
    # Must specify at least one of ref or node_id
    if ref is None and node_id is None:
        return {"error": "Must specify ref or node_id"}

    # If node_id provided directly, use it (stable, no re-fetch)
    if node_id is not None:
        result = await _click_by_node_id(
            tab, node_id, human_like=human_like, robust=True, os_click=os_click
        )
        if result.get("clicked") and (wait_for_role or wait_for_name):
            waited = await _wait_for_ax_element(
                tab, wait_for_role, wait_for_name, wait_timeout, wait_interval
            )
            if waited.get("found") and not waited.get("skipped"):
                result["waited_for"] = waited.get("element")
            elif waited.get("timeout"):
                result["wait_timeout"] = True
        return result

    # Parse ref to extract frame prefix, local ref, and embedded node_id
    frame_prefix, local_ref, embedded_node_id = parse_ref(ref)

    # If ref contains embedded node_id, use it directly (most reliable)
    if embedded_node_id is not None:
        result = await _click_by_node_id(
            tab, embedded_node_id, human_like=human_like, robust=True, os_click=os_click
        )
        if result.get("clicked"):
            result["ref"] = ref
            if wait_for_role or wait_for_name:
                waited = await _wait_for_ax_element(
                    tab, wait_for_role, wait_for_name, wait_timeout, wait_interval
                )
                if waited.get("found") and not waited.get("skipped"):
                    result["waited_for"] = waited.get("element")
                elif waited.get("timeout"):
                    result["wait_timeout"] = True
        return result

    # Fallback: re-fetch snapshot and find by ref (less reliable)
    # Get frame ID if this is an iframe ref
    frame_id = None
    if frame_prefix:
        frame_id = await _get_frame_id_by_prefix(tab, frame_prefix)
        if not frame_id:
            return {"error": f"Frame '{frame_prefix}' not found"}

    # Get accessibility tree for the appropriate frame
    elements = await _get_snapshot(tab, frame_id=frame_id)

    # Find element by local ref (without frame prefix or node_id suffix).
    # The caller's ref may be a bare "9" while a freshly-taken snapshot mints
    # "9#214", so compare on the index part.
    target = None
    for el in elements:
        _, el_index, _ = parse_ref(el.get("ref", ""))
        if el_index == local_ref:
            target = el
            break

    if not target:
        return {"error": f"Element with ref '{ref}' not found"}

    target_node_id = node_id_of(target.get("ref", ""))
    if not target_node_id:
        return {"error": f"Element ref '{ref}' has no nodeId"}

    # Click the element
    result = await _click_by_node_id(
        tab, target_node_id, human_like=human_like, robust=True, os_click=os_click
    )
    if result.get("clicked"):
        result["ref"] = ref
        result["element"] = {
            "role": target.get("role"),
            "name": target.get("name"),
        }
        if wait_for_role or wait_for_name:
            waited = await _wait_for_ax_element(
                tab, wait_for_role, wait_for_name, wait_timeout, wait_interval
            )
            if waited.get("found") and not waited.get("skipped"):
                result["waited_for"] = waited.get("element")
            elif waited.get("timeout"):
                result["wait_timeout"] = True

    return result


async def click_by_ref(
    tab: Tab,
    ref: str,
    human_like: bool = True,
    os_click: bool | None = None,
) -> dict:
    """Use when: you already called `page_discover()` / `find_by_text`
    and have a ref (there was no natural id / xpath / text locator, or
    the target is inside an iframe that `click_by_text` can't reach).
    Atomic click + navigation feedback.

    Returns `{clicked, verified, method, ref, role, name, url_before,
    url_after, title_after, navigated}`. `verified` means a page change was
    observed after a click on a usable visible hit target; `navigated` reports
    a URL change separately. Neither asserts an application transaction.
    Screenshot when you need visual state these fields cannot express.

    Robust actuation (shared with `click_by_text`): resolves the nearest SIZED
    clickable ancestor so a 0x0 / thin text leaf is clicked on its handler-
    bearing container, then verifies and falls back trusted → synthetic pointer
    sequence → JS click (`method` reports which; None if nothing changed).
    Hidden, clipped, disabled or covered targets are refused before input and
    never enter the fallback ladder. Expand/show the control first.

    If you know the element's html id / xpath / unique text, skip
    `page_discover` and go directly to `click_by_html_id` /
    `click_by_xpath` / `click_by_text` (one call vs two).

    Args:
        tab: Tab instance
        ref: Element ref from page_discover() (e.g., "5#214" or "FRAME_ABC123:5#214")
        human_like: Use the human-like actuator — gaussian approach path and a
            random in-bounds offset instead of a dead-centre click. Default
            True, same as `click_by_text`: how you *name* an element should not
            change how it gets *clicked*.
        os_click: Allow a REAL OS-level cursor click as the final fallback when
            even a trusted CDP click can't drive the element (some Google SSO
            options, reCAPTCHA). None → the `AI_DEV_BROWSER_OS_CLICK` env
            (default off). It moves the real mouse and needs a visible, focused
            window + the `osinput` extra (`pip install 'ai-dev-browser[osinput]'`).

    Returns:
        dict with clicked status, element info, and navigation feedback:
        `{clicked, verified, method, ref, role, name, url_before, url_after,
        title_after, navigated}`. `navigated=True` means the top-level URL changed
        after the click
        (SPA route change or full page load).

    Failure:
        A missing visible hit target returns `clicked:false`, `verified:false`,
        `input_sent:false`, `retryable:false`. Expand or show the control and
        remove overlays before another click; changing locator cannot fix it.
        Ref is stale (page navigated or element was removed between
        the `page_discover` / `find_by_text` call that returned it
        and this click). Re-run `page_discover` or `find_by_text` to
        get a fresh ref, or use a stable locator — `click_by_html_id`
        / `click_by_xpath` / `click_by_text`.

    Example:
        # First page_discover elements
        result = page_discover()
        # Then click by ref
        click_by_ref("5#214")
    """
    # Import lazily to avoid a circular dependency with elements.py, which
    # imports from this module.
    from .config import resolve_os_click
    from .elements import _capture_page_state, _with_nav_feedback

    url_before_state = await _capture_page_state(tab)
    result = await _click_ax_element(
        tab, ref=ref, human_like=human_like, os_click=resolve_os_click(os_click)
    )
    result["url_before"] = url_before_state.get("url", "")
    if not result.get("clicked"):
        result.update(
            {
                "navigated": False,
                "url_after": result["url_before"],
                "title_after": "",
            }
        )
        return result
    return await _with_nav_feedback(tab, result)


async def focus_by_ref(
    tab: Tab,
    ref: str,
) -> dict:
    """Use when: you want an input focused but NOT clicked (to avoid firing
    click handlers / dropdowns). Prereq: a `ref` from `page_discover()`.
    Returns `{focused, ref}` — follow with `type_by_ref` to enter text.

    Args:
        tab: Tab instance
        ref: Element ref from page_discover() (e.g., "5#214")

    Returns:
        dict with focused status

    Example:
        focus_by_ref("5#214")

    Failure:
        Refresh page_discover and use a current input ref on the same page.
        Check document.activeElement with js_evaluate before sending keys to an
        uncertain target.
    """
    # Parse ref to extract node_id
    _, _, node_id = parse_ref(ref)

    if node_id is None:
        return {"focused": False, "error": f"Invalid ref format: {ref}"}

    try:
        backend_node_id = dom.BackendNodeId(node_id)
        await tab.send(dom.focus(backend_node_id=backend_node_id))
        return {"focused": True, "ref": ref}
    except Exception as e:
        return {"focused": False, "error": str(e)}


# Keyboard keys — real CDP key events carrying the fields heavy / legacy
# frameworks actually read. `type_by_ref` types via `Input.insertText` (an
# IME-style commit): it lands text reliably but dispatches NO key events, so
# "press Enter to submit" has no path. A naive `Input.dispatchKeyEvent(Enter)`
# also commonly fails on ERP-grade UIs: they gate Enter on `event.keyCode === 13`
# (which only exists when `windowsVirtualKeyCode` is set) and some listen on
# `keypress` (which only fires when the key carries `text`). Each spec sets both
# plus the DOM `key`/`code`, so the event is indistinguishable from a real press.
#
#   name -> (dom key, dom code, virtual key code, text | None)
_KEY_SPECS: dict[str, tuple[str, str, int, str | None]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, None),
    "escape": ("Escape", "Escape", 27, None),
    "backspace": ("Backspace", "Backspace", 8, None),
    "delete": ("Delete", "Delete", 46, None),
    "space": (" ", "Space", 32, " "),
    "arrowup": ("ArrowUp", "ArrowUp", 38, None),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, None),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, None),
    "arrowright": ("ArrowRight", "ArrowRight", 39, None),
    "home": ("Home", "Home", 36, None),
    "end": ("End", "End", 35, None),
    "pageup": ("PageUp", "PageUp", 33, None),
    "pagedown": ("PageDown", "PageDown", 34, None),
}

# Aliases the LLM is likely to pass for the same key.
_KEY_ALIASES = {
    "esc": "escape",
    "del": "delete",
    "return": "enter",
    "up": "arrowup",
    "down": "arrowdown",
    "left": "arrowleft",
    "right": "arrowright",
}


def _resolve_key(name: str) -> tuple[str, str, int, str | None] | None:
    norm = name.strip().lower().replace("_", "").replace("-", "").replace(" ", "")
    norm = _KEY_ALIASES.get(norm, norm)
    return _KEY_SPECS.get(norm)


async def _dispatch_key(
    tab: Tab,
    dom_key: str,
    code: str,
    vkey: int,
    modifiers: int = 0,
    text: str | None = None,
) -> None:
    """The one key-dispatch path: send a real keyDown + keyUp via CDP.

    Both `press_key` and `type_by_ref`'s select-all/backspace clear route
    through here so the event shape can't drift between them — in particular
    `windowsVirtualKeyCode` is always set, so `event.keyCode` is populated
    (legacy frameworks gate on it). `text` on the keyDown is what makes Blink
    also fire `keypress` (and, in an editable, `beforeinput`/`input`); it is
    None for non-text keys and keyUp never carries it.
    """
    await tab.send(
        cdp_input.dispatch_key_event(
            "keyDown",
            key=dom_key,
            code=code,
            windows_virtual_key_code=vkey,
            native_virtual_key_code=vkey,
            modifiers=modifiers,
            text=text,
            unmodified_text=text,
        )
    )
    await tab.send(
        cdp_input.dispatch_key_event(
            "keyUp",
            key=dom_key,
            code=code,
            windows_virtual_key_code=vkey,
            native_virtual_key_code=vkey,
            modifiers=modifiers,
        )
    )


async def press_key(
    tab: Tab,
    key: str,
    ref: str | None = None,
    modifiers: int = 0,
) -> dict:
    """Use when: text is already in a field (via `type_by_ref` /
    `type_by_text`) and you need to *submit* or navigate with a real key —
    most often **Enter** to fire a search / form, or Tab / Escape / arrows.

    Sends a genuine CDP key event (isTrusted=true) to the focused element
    with the `keyCode` and `keypress` that heavy / legacy frameworks (ERP,
    jQuery-era widgets) require — a synthetic `KeyboardEvent`, or a bare
    `dispatchKeyEvent` without a virtual key code, does NOT trigger those.

    Pass `ref` to focus that element first (from `page_discover` /
    `find_by_*`); omit it to press on whatever is currently focused — e.g.
    right after `type_by_ref`, which leaves the field focused. For the common
    "type then Enter", prefer `type_by_ref(..., enter=True)` (one call).

    Returns once the key is dispatched, not when the app reacts — an Enter
    that kicks off a search resolves before the dropdown renders. Poll for
    the result with `page_wait_element` / `page_discover`, don't screenshot.

    Args:
        tab: Tab instance
        key: Key name — Enter, Tab, Escape, Backspace, Delete, Space,
            ArrowUp/Down/Left/Right, Home, End, PageUp, PageDown
            (case-insensitive; aliases: esc, del, return, up/down/left/right)
        ref: Optional element ref to focus before pressing
        modifiers: Modifier bitmask (Alt=1, Ctrl=2, Meta=4, Shift=8)

    Returns:
        dict `{pressed: True, key, ref}` on success, or
        `{pressed: False, reason}` for an unknown key / invalid ref.

    Failure:
        If a heavy framework still ignores Enter, confirm the field is
        focused — press with no `ref` right after `type_by_ref`, which leaves
        focus on it — and that the text actually landed. A stale `ref`:
        re-run `page_discover` / `find_by_*`. (An unknown key name comes back
        inline with the supported list.)
    """
    spec = _resolve_key(key)
    if spec is None:
        return {
            "pressed": False,
            "reason": f"unknown key {key!r}; supported: "
            + ", ".join(sorted(_KEY_SPECS)),
        }
    dom_key, code, vkey, text = spec

    if ref is not None:
        _, _, node_id = parse_ref(ref)
        if node_id is None:
            return {"pressed": False, "reason": f"invalid ref (no node id): {ref!r}"}
        try:
            await tab.send(dom.focus(backend_node_id=dom.BackendNodeId(node_id)))
        except Exception as e:
            return {"pressed": False, "reason": f"could not focus {ref!r}: {e}"}

    await _dispatch_key(tab, dom_key, code, vkey, modifiers=modifiers or 0, text=text)
    return {"pressed": True, "key": dom_key, "ref": ref}


def _char_key_spec(ch: str) -> tuple[str, str, int]:
    """(domKey, code, windowsVirtualKeyCode) for a printable char.

    Populates `event.code` (e.g. "Digit5", "KeyA") and `event.keyCode` (0x30-39
    for digits, 0x41-5A for letters) that some fields gate on — a digit code box
    (Google `#idvPin`) can ignore a keydown whose keyCode is 0. Falls back to
    ('', 0) for other chars; the char's `text` still drives keypress/input."""
    if ch in "0123456789":
        return (ch, "Digit" + ch, 0x30 + int(ch))
    o = ord(ch)
    if 65 <= o <= 90:  # A-Z
        return (ch, "Key" + ch, o)
    if 97 <= o <= 122:  # a-z
        return (ch, "Key" + ch.upper(), o - 32)  # keyCode is the uppercase VK
    return (ch, "", 0)


async def _type_keystrokes(tab: Tab, text: str) -> None:
    """Type `text` into the focused element via real per-character key events
    (keydown/keypress/input/keyup) — the same dispatch path as `press_key`, now
    with per-char `code`+`keyCode` so keyCode-gated fields accept it. For inputs
    whose handlers fire on keydown/keyup (live filters, autocomplete, a digit
    code box) and ignore a bulk value change. Shared by the *_by_ref/_by_text
    typing tools."""
    for ch in text:
        dom_key, code, vkey = _char_key_spec(ch)
        await _dispatch_key(tab, dom_key, code, vkey, text=ch)


# --- Verified fill: type, read the value back, fall back until it lands -------
# The failure this fixes: type_by_* used to return typed:True unconditionally,
# so a field that silently rejected the input (Google's 0x0 `#idvPin`) reported
# success while empty. This types, reads `el.value` back (comparing IN JS so a
# secret code never returns to Python), and falls through insertText -> real
# per-char keys -> native value setter until the field actually holds the text.


async def _focus_el(element: Element) -> None:
    try:
        await element.focus()  # CDP DOM.focus
    except SessionError:
        raise
    except Exception:
        pass
    try:
        await element.apply("(el) => { if (el && el.focus) el.focus(); }")
    except SessionError:
        raise
    except Exception:
        pass


async def _clear_el(tab: Tab, element: Element) -> None:
    try:
        await element.apply(
            "(el) => { if (!el) return; if (el.focus) el.focus();"
            " if ('value' in el && el.value !== '') { el.value = '';"
            " el.dispatchEvent(new Event('input', {bubbles: true})); }"
            " else if (el.isContentEditable) { el.textContent = ''; } }"
        )
    except SessionError:
        raise
    except Exception:
        pass


async def _field_state(element: Element, text: str) -> dict:
    """{matches, empty, length} for the field vs `text`, compared in-page so the
    (possibly secret) value never crosses back into Python."""
    val_js = json.dumps(text)
    js = (
        "(el) => { var v = (el && el.value != null) ? el.value"
        " : (el ? (el.textContent || '') : '');"
        " return { matches: v === " + val_js + ", empty: v.length === 0,"
        " length: v.length }; }"
    )
    try:
        st = await element.apply(js)
        return (
            st
            if isinstance(st, dict)
            else {"matches": False, "empty": True, "length": 0}
        )
    except SessionError:
        raise
    except Exception:
        return {"matches": False, "empty": True, "length": 0}


async def _native_set(element: Element, text: str) -> None:
    val_js = json.dumps(text)
    await element.apply(
        "(el) => { if (!el) return;"
        " var proto = (window.HTMLTextAreaElement && el instanceof HTMLTextAreaElement)"
        " ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
        " var d = Object.getOwnPropertyDescriptor(proto, 'value');"
        " if (d && d.set) { d.set.call(el, " + val_js + "); }"
        " else { try { el.value = " + val_js + "; } catch (e) {} }"
        " el.dispatchEvent(new Event('input', {bubbles: true}));"
        " el.dispatchEvent(new Event('change', {bubbles: true})); }"
    )


async def _fill_verified(
    tab: Tab, element: Element, text: str, prefer: str | None = None
) -> dict:
    """Type `text` into `element`, verifying `el.value === text` and falling
    through methods until it lands. `prefer` biases the FIRST method
    ("keys" / "human"), then still falls back. Returns
    `{typed, verified, method, methods_tried}` — `typed` reflects reality (False
    if the field stayed empty). Always targets value===text (clears first), so
    verification is meaningful."""
    from ._demo import session
    from ._editable import editor_state, is_text_entry, typing_refusal

    prepare_input = getattr(tab, "_prepare_input", None)
    if prepare_input:
        await prepare_input()
    editor = await editor_state(element)
    if editor.get("kind") != "plain":
        if not editor.get("supported"):
            return {
                "typed": False,
                "verified": False,
                "method": None,
                "methods_tried": [],
                "input_sent": False,
                "error_code": "unsupported",
                "retryable": False,
                "error": "The editor's editable full document is unavailable. Its textarea is an input proxy; no replacement or Enter was sent. Use the editor's documented full-document API and verify its model before submitting.",
            }
        return await _fill_editor(tab, element, text, editor)

    if not await is_text_entry(element):
        return typing_refusal("not_editable")

    if prefer is None and session(tab):
        prefer = "human"
    order = ["insertText", "keys", "native"]
    if prefer == "keys":
        order = ["keys", "insertText", "native"]
    elif prefer == "human":
        order = ["human", "keys", "native"]

    tried: list[str] = []
    st: dict | None = None
    for i, method in enumerate(order):
        prepare_input = getattr(tab, "_prepare_input", None)
        if prepare_input:
            # This precedes even clearing/focusing: a hidden-page or ownership
            # refusal must not turn into a value setter on a later rung.
            await prepare_input()
        await _clear_el(tab, element)
        await _focus_el(element)
        tried.append(method)
        try:
            if method == "insertText":
                await tab.send(cdp_input.insert_text(text=text))
            elif method == "keys":
                await _type_keystrokes(tab, text)
            elif method == "human":
                await human.type_text(tab, text, element, humanize=True)
            elif method == "native":
                await _native_set(element, text)
        except SessionError:
            raise
        except Exception:
            continue
        st = await _field_state(element, text)
        if st.get("matches"):
            return {
                "typed": True,
                "verified": True,
                "method": method,
                "methods_tried": tried,
            }

    empty = st is None or st.get("empty", True)
    return {
        "typed": not empty,
        "verified": False,
        "method": None,
        "methods_tried": tried,
    }


async def _fill_editor(tab: Tab, element: Element, text: str, before: dict) -> dict:
    """Replace a pinned Monaco model once; never retry its proxy textarea."""
    from ._editable import replace_editor_document

    await tab._prepare_input()
    after = await replace_editor_document(element, text, before)
    applied = bool(after.get("applied"))
    matched = bool(applied and after.get("matches"))
    result = {
        "typed": applied,
        "verified": matched,
        "verification": "editor_model",
        "method": "editor" if matched else None,
        "methods_tried": ["editor"] if applied else [],
        "input_sent": applied,
    }
    if not matched:
        result.update(
            error_code="conflict",
            retryable=False,
            error="The editor document changed or did not match after one replacement. Inspect its full model; no retry or Enter was sent.",
        )
    return result


async def type_by_ref(
    tab: Tab,
    ref: str,
    text: str,
    clear: bool = False,
    enter: bool = False,
    keystrokes: bool = False,
    human_like: bool = False,
) -> dict:
    """Use when: you have a `ref` from `page_discover()` and want to type
    into that specific input. Returns `{typed, verified, method, ref, text}`
    (plus `entered` when `enter=True`) — `verified` already tells you the value
    actually landed, so don't screenshot or re-read the field to check.

    The ref must identify an actual text field or supported editor proxy.
    Noneditable containers are refused before input; type_by_text can resolve
    a unique field from its label or wrapper instead.

    In extension mode, hidden-page or ownership refusals stop the operation
    before clearing; input fallbacks never override these refusals.

    If you can identify the input by its visible label / placeholder, skip
    `page_discover` and use `type_by_text` directly.

    Set `enter=True` to press Enter after typing — the atomic "type into the
    search box and submit" for heavy JS UIs (ERP smart-search, etc.) where the
    dropdown only appears on a real Enter. For other submit keys use
    `press_key` separately.

    Typing is VERIFIED with automatic fallback: it types, reads `el.value` back,
    and falls through `insertText` → real per-char keys (with `code`/`keyCode`)
    → native value setter until the field holds the text — so a field that
    silently rejects a bulk change (a 0x0/framework code box like Google's
    `#idvPin`) still gets filled, and if NOTHING lands you get `typed:false`
    instead of a false success. `method` reports which one worked.
    - `keystrokes=True` tries real per-char keys FIRST (live filters /
      autocomplete, ERP "快捷过滤").
    - `human_like=True` types with human timing first — for anti-bot pages.
    Both still fall back if the preferred method doesn't land.

    Monaco proxies use one full-document editor edit (`method="editor"`) and
    compare the complete, pinned model. If its public model API is unavailable,
    or a rich editor has no supported document adapter, return `unsupported`
    before editing. Editor mismatches never retry against the proxy textarea.
    Editor fills use one bulk edit regardless of human/keystroke preferences.
    `enter=True` sends Enter only after successful verification.

    Args:
        tab: Tab instance
        ref: Element ref from page_discover() (e.g., "5#214")
        text: Text to type into the element
        clear: Kept for compatibility. The verified fill always targets
            `value===text`, so the field is cleared as needed regardless.
        enter: If True, press Enter after typing (submits the field)
        keystrokes: If True, try real per-character key events FIRST (for live
            filters / autocomplete); still falls back if they don't land
        human_like: If True, type with human timing first (for anti-bot pages)

    Returns:
        dict with `typed` (the value actually landed), `verified` (value===text),
        `method` (`insertText`/`keys`/`native`/`editor`, or None if nothing landed),
        `methods_tried`, `ref`, `text`; `entered` when `enter=True`.

    Failure:
        `unsupported` on an editor means its full document cannot be verified;
        no edit or Enter was sent. Use its documented full-document API through
        js_evaluate and verify the complete model before submitting. A model
        conflict or `verified:false` after editing requires inspection, not a
        repeated insertion. Enter is withheld on every unverified fill.
        For ordinary fields, re-check the ref points at the real
        `<input>/<textarea>/[contenteditable]`; for a masked/overlay field find
        the true input via `page_discover` / `find_by_html_id`.
        A noneditable ref returns `validation` with `input_sent:false` before
        clearing or typing. Use page_discover to choose the actual text field,
        or type_by_text with its unique label; a ref never redirects to a child.

    Example:
        type_by_ref("5#214", "myusername")
        type_by_ref("5#214", "widget", enter=True)          # type + submit
        type_by_ref("5#214", "FIN", keystrokes=True)        # trigger a live filter
    """
    element = await get_element_by_ref(tab, ref)
    if element is None:
        return {"typed": False, "verified": False, "error": "element not found"}

    # Verified fill: type, read the value back, and fall through methods until
    # it lands. `keystrokes`/`human_like` bias the first method; the fallback
    # still runs so a silently-rejecting field (0x0 code box) can't report a
    # false success. `clear` is subsumed — the fill always targets value===text.
    prefer = "keys" if keystrokes else ("human" if human_like else None)
    result = await _fill_verified(tab, element, text, prefer=prefer)
    result["ref"] = ref
    result["text"] = text
    if enter and result.get("verified"):
        # Re-focus the same ref before Enter so the key lands on this field
        # even if a framework moved focus during the fill.
        pressed = await press_key(tab, "Enter", ref=ref)
        result["entered"] = bool(pressed.get("pressed"))
    return result


# ---------------------------------------------------------------------------
# Element tools (by ref) — all use get_element_by_ref helper
# ---------------------------------------------------------------------------


async def hover_by_ref(
    tab: Tab,
    ref: str,
) -> dict:
    """Use when: you need to trigger a hover-only UI (hover menus, tooltips,
    dropdown previews) without clicking. Prereq: `ref` from `page_discover()`.
    Returns `{hovered, ref}`. Typical next step: `page_discover` again to
    see the newly-revealed elements, or `click_by_text` on the hover-shown
    item.

    Args:
        tab: Tab instance
        ref: Element ref from page_discover()

    Returns:
        dict with hovered status

    Failure:
        Refresh page_discover and use a current visible ref. Inspect the
        menu/tooltip state before deciding whether another hover or click is
        needed.
    """
    element = await get_element_by_ref(tab, ref)
    await element.mouse_move()
    return {"hovered": True, "ref": ref}


async def highlight_by_ref(
    tab: Tab,
    ref: str,
    duration: float = 2.0,
) -> dict:
    """Use when: you want visual confirmation that a `ref` resolves to the
    element you think it does (debugging / verifying before an action).
    Draws a colored overlay on the page for `duration` seconds. Returns
    `{highlighted, ref}`. Follow with `page_screenshot` to capture the
    overlay.

    Args:
        tab: Tab instance
        ref: Element ref from page_discover()
        duration: How long to show highlight in seconds

    Returns:
        dict with highlighted status

    Failure:
        Refresh page_discover and select a current ref. Highlighting is only a
        visual aid; use the element's returned ref for the intended action.
    """
    element = await get_element_by_ref(tab, ref)
    await element.highlight_overlay(duration=duration)
    return {"highlighted": True, "ref": ref}


async def html_by_ref(
    tab: Tab,
    ref: str,
) -> dict:
    """Use when: you have a `ref` and want just that element's outerHTML
    (smaller payload than `page_html`'s whole-document dump). Useful for
    inspecting attributes / nested structure that `page_discover`'s
    summary doesn't show. Prereq: `ref` from `page_discover()`.
    Returns `{html}`.

    Args:
        tab: Tab instance
        ref: Element ref from page_discover()

    Returns:
        dict with html content

    Failure:
        Refresh page_discover and use a current ref. Use page_html when the
        element was replaced and you need whole-document context.
    """
    element = await get_element_by_ref(tab, ref)
    html = await element.get_html()
    return {"html": html, "ref": ref}


async def screenshot_by_ref(
    tab: Tab,
    ref: str,
    path: str | None = None,
    image_cap: dict | None = None,
) -> dict:
    """Use when: you need just one element's pixels (not the whole page) —
    smaller file, tighter crop for LLM vision. Prereq: `ref` from
    `page_discover()`. Returns `{path, size, ref, width, height}`
    (plus `format` and `capped` when `image_cap` is provided).

    Args:
        tab: Tab instance
        ref: Element ref from page_discover()
        path: File path to save. When omitted, defaults to
              `$AI_DEV_BROWSER_OUTPUT_DIR/{timestamp}_element.png` if the env
              var is set, otherwise `./output/{timestamp}_element.png`
              relative to cwd — same resolution as `page_screenshot`.
        image_cap: Per-call cap the caller wants the screenshot to
                   fit. Same shape and semantics as `page_screenshot`'s
                   `image_cap`: `{"max_bytes": int, "max_dimension": int}`
                   — both optional. `max_bytes` switches output to JPEG
                   with a quality-step search (PNG → JPG extension
                   change). Falls back to `AI_DEV_BROWSER_IMAGE_CAP_MAX_BYTES`
                   / `AI_DEV_BROWSER_IMAGE_CAP_MAX_DIMENSION` env vars
                   when omitted. Precedence: per-call arg > env > None.

    Returns:
        dict with path, size, ref, width, height. With `image_cap`,
        also includes format ('PNG'|'JPEG') and capped (bool).

    Failure:
        Refresh page_discover for a current visible ref and check the output
        path is writable. Use page_screenshot when the element has no visible
        box or you need surrounding context.
    """
    import datetime
    from pathlib import Path

    from .config import resolve_output_dir

    if path is None:
        out_dir = resolve_output_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        path = str(out_dir / f"{ts}_element.png")

    element = await get_element_by_ref(tab, ref)
    saved = await element.save_screenshot(path)

    # Resolve image_cap: per-call arg wins, else env var, else None.
    from . import _image_cap as _img_cap

    image_cap = _img_cap.resolve_cap(image_cap)

    if image_cap:
        cap_result = _img_cap.apply_image_cap(saved, image_cap)
        return {
            "path": cap_result["final_path"],
            "size": cap_result["final_bytes"],
            "ref": ref,
            "width": cap_result["final_width"],
            "height": cap_result["final_height"],
            "format": cap_result["format"],
            "capped": cap_result["capped"],
        }

    file_size = Path(saved).stat().st_size
    # Report dims even on the no-cap path so the return shape is stable
    # across with/without image_cap callers. PIL is optional; fall back
    # to (0, 0) if it isn't installed.
    try:
        from PIL import Image

        with Image.open(saved) as img:
            width, height = img.size
    except Exception:
        width = height = 0
    return {
        "path": saved,
        "size": file_size,
        "ref": ref,
        "width": width,
        "height": height,
    }


async def select_by_ref(
    tab: Tab,
    ref: str,
) -> dict:
    """Use when: you're picking an option inside a native `<select>`.
    Prereq: `page_discover()` → find the `<option>`'s ref → pass it here.
    Changes an enabled native option once, sends input/change on its select
    with regular DOM events, and checks that the selection stayed set.
    Returns `{selected, ref}` and a reason when refused or rolled back.
    When the site requires trusted keyboard events, focus the select and use
    `press_key` instead.
    Don't use this for custom JS dropdowns
    (those aren't `<option>` elements — use `click_by_text` instead).

    Args:
        tab: Tab instance
        ref: Element ref of the <option> to select

    Returns:
        dict with selected status

    Failure:
        Use a current option ref from page_discover for a native select. For a
        custom dropdown use click_by_text/ref; inspect the selected value
        before repeating an uncertain selection.
    """
    element = await get_element_by_ref(tab, ref)
    return {**await element.select_option(), "ref": ref}


async def upload_by_ref(
    tab: Tab,
    ref: str,
    paths: str,
) -> dict:
    """Use when: you're filling a native `<input type="file">`. Prereq:
    `page_discover()` → find the file input's ref → pass it here with
    comma-separated absolute paths. Returns `{uploaded, ref, files}`.
    Don't use this for drag-and-drop upload zones (those aren't file
    inputs — use `mouse_drag` or a click + native dialog pattern).

    Args:
        tab: Tab instance
        ref: Element ref of the <input type="file">
        paths: Comma-separated file paths to upload

    Returns:
        dict with uploaded status and file count

    Failure:
        Use a current ref for a native file input and existing readable
        absolute paths. Check the input's files and page/server upload result
        before repeating an uncertain upload.
    """
    element = await get_element_by_ref(tab, ref)
    file_list = [p.strip() for p in paths.split(",")]
    await element.send_file(*file_list)
    return {"uploaded": True, "ref": ref, "files": len(file_list)}


async def drag_by_ref(
    tab: Tab,
    ref: str,
    to_x: float,
    to_y: float,
    steps: int = 10,
) -> dict:
    """Use when: you need to reorder a list item, drag-drop a file onto a
    zone, or move a draggable. Prereq: `ref` of the source element +
    destination coordinates. Returns `{dragged, ref}`. For arbitrary
    coord-to-coord drags (no source element), use `mouse_drag`.

    Args:
        tab: Tab instance
        ref: Element ref to drag from
        to_x: Destination X coordinate
        to_y: Destination Y coordinate
        steps: Number of intermediate steps

    Returns:
        dict with dragged status

    Failure:
        Refresh page_discover after a changed DOM and inspect the destination
        coordinates. Check the current drop result before dragging again; the
        first drag may already have changed state.
    """
    element = await get_element_by_ref(tab, ref)
    await element.mouse_drag(to_x, to_y, steps=steps)
    return {"dragged": True, "ref": ref}
