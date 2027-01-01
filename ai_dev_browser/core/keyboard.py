"""Trusted key events for an existing tab. Use text entry for arbitrary text."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from ai_dev_browser.cdp import input_ as cdp_input

from .errors import InputUnavailableError, SessionError

if TYPE_CHECKING:
    from ._tab import Tab


logger = logging.getLogger(__name__)


_Key = tuple[str, str, int, str | None]

# DOM key, physical code, Windows virtual key code, and optional input text.
_NAMED_KEYS: dict[str, _Key] = {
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
_ALIASES = {
    "esc": "escape",
    "del": "delete",
    "return": "enter",
    "up": "arrowup",
    "down": "arrowdown",
    "left": "arrowleft",
    "right": "arrowright",
}
_SHIFTED_DIGITS = ")!@#$%^&*("
_PUNCTUATION = (
    ("-_", "Minus", 189),
    ("=+", "Equal", 187),
    ("[{", "BracketLeft", 219),
    ("]}", "BracketRight", 221),
    ("\\|", "Backslash", 220),
    (";:", "Semicolon", 186),
    ("'\"", "Quote", 222),
    ("`~", "Backquote", 192),
    (",<", "Comma", 188),
    (".>", "Period", 190),
    ("/?", "Slash", 191),
)
_MARKS = {
    char: (code, vk, bool(shifted))
    for pair, code, vk in _PUNCTUATION
    for shifted, char in enumerate(pair)
}


def _char_key_spec(char: str) -> tuple[str, str, int]:
    """Preserve per-character typing, including text without a physical key."""
    if "0" <= char <= "9":
        return (char, "Digit" + char, ord(char))
    if "A" <= char <= "Z" or "a" <= char <= "z":
        return (char, "Key" + char.upper(), ord(char.upper()))
    return (char, "", 0)


def _resolve_key(name: str, modifiers: int) -> tuple[_Key, int] | None:
    if name == " ":
        return _NAMED_KEYS["space"], modifiers
    if len(name) == 1:
        char, code, vk = _char_key_spec(name)
        shifted = "A" <= char <= "Z"
        if char in _SHIFTED_DIGITS:
            digit = str(_SHIFTED_DIGITS.index(char))
            code, vk, shifted = "Digit" + digit, ord(digit), True
        elif char in _MARKS:
            code, vk, shifted = _MARKS[char]
        if code:
            flags = modifiers | (8 if shifted else 0)
            text = None if flags & 7 else char
            return (char, code, vk, text), flags
    norm = name.lower().replace("_", "").replace("-", "").replace(" ", "").strip()
    key = _NAMED_KEYS.get(_ALIASES.get(norm, norm))
    return (key, modifiers) if key is not None else None


def _unknown_key(name: str) -> str:
    return (
        f"unknown key {name!r}; supported: printable US keyboard characters and "
        + ", ".join(sorted(_NAMED_KEYS))
    )


def _require_key(name: str, modifiers: int) -> tuple[_Key, int]:
    result = _resolve_key(name, modifiers)
    if result is None:
        raise ValueError(_unknown_key(name))
    return result


async def _key_event(tab: Tab, phase: str, spec: _Key, modifiers: int) -> None:
    key, code, vk, text = spec
    await tab.send(
        cdp_input.dispatch_key_event(
            phase,
            key=key,
            code=code,
            windows_virtual_key_code=vk,
            native_virtual_key_code=vk,
            modifiers=modifiers,
            text=text if phase == "keyDown" else None,
            unmodified_text=text if phase == "keyDown" else None,
        )
    )


async def _dispatch_key(
    tab: Tab,
    dom_key: str,
    code: str,
    vkey: int,
    modifiers: int = 0,
    text: str | None = None,
) -> None:
    spec = dom_key, code, vkey, text
    await _key_event(tab, "keyDown", spec, modifiers)
    await _key_event(tab, "keyUp", spec, modifiers)


async def key_down(tab: Tab, key: str, *, modifiers: int = 0) -> None:
    """Dispatch one keydown. Pair with key_up, or use hold_key for cleanup."""
    spec, flags = _require_key(key, modifiers)
    await _key_event(tab, "keyDown", spec, flags)


async def key_up(tab: Tab, key: str, *, modifiers: int = 0) -> None:
    """Release the key on the same tab without inserting text or refocusing."""
    spec, flags = _require_key(key, modifiers)
    await _key_event(tab, "keyUp", spec, flags)


async def _finish_key_up(tab: Tab, spec: _Key, flags: int) -> None:
    pending = asyncio.create_task(_key_event(tab, "keyUp", spec, flags))
    interrupted = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            interrupted = True
    pending.result()
    if interrupted:
        raise asyncio.CancelledError


@asynccontextmanager
async def hold_key(tab: Tab, key: str, *, modifiers: int = 0):
    """Hold a key while the caller awaits the app, then release it on the original tab.

    On error or cancellation, release once even if the keydown receipt was lost.
    An input refusal before dispatch does not trigger a release.
    """
    spec, flags = _require_key(key, modifiers)
    target = tab.target.target_id
    release = True
    failed = False
    try:
        try:
            await _key_event(tab, "keyDown", spec, flags)
        except InputUnavailableError:
            release = False
            raise
        yield
    except BaseException:
        failed = True
        raise
    finally:
        if release:
            try:
                if tab.target.target_id != target:
                    raise SessionError("Original key target changed before release")
                await _finish_key_up(tab, spec, flags)
            except Exception as error:
                if not failed:
                    raise
                logger.warning(
                    "Original key release could not be confirmed (%s)",
                    type(error).__name__,
                )
