"""Exception types shared across core layers.

Lives in its own module because both `_tab.py` (Runtime.evaluate) and
`_element.py` (Runtime.callFunctionOn) raise `JsEvaluationError`, and
`_tab` already imports `_element` — a shared parent is the only import
order that avoids a cycle.
"""

from __future__ import annotations

# Expressions are frequently whole multi-line scripts. Error messages get
# read by an LLM in a terminal, so the snippet has to identify *which* eval
# failed without burying the actual error text under a wall of JS.
_SNIPPET_MAX = 120


class SessionError(Exception):
    """A lifecycle identity cannot be used for another browser or page state."""

    retryable = False

    def __init__(self, message: str, error_code: str = "session_changed"):
        super().__init__(message)
        self.error_code = error_code


class InputUnavailableError(SessionError):
    """A requested input was withheld because its page could not be made visible."""

    def __init__(self, message: str, *, details: dict | None = None):
        super().__init__(message, error_code="unsupported")
        self.details = details or {}
        self.hint = (
            "This input dispatch was not sent. Show the selected Chrome tab/window "
            "and inspect current state before resuming; earlier steps may have "
            "completed. focused is document focus; inspect tab_active and "
            "window_focused separately. If those are true but visibility stays "
            "hidden, ask the human to uncover/show that window on the current "
            "unlocked desktop. The browser APIs do not establish which native "
            "visibility condition prevented input. If the loaded "
            "extension version is unknown or differs from the bundle, arrange an "
            "ordinary update/reload in chrome://extensions; reloading can reset "
            "control, so inspect session ownership again afterwards. Do not replay "
            "earlier submissions, spoof visibility/focus, switch transport or use "
            "OS input to bypass the refusal."
        )


class RetainedElementError(SessionError):
    """The original retained DOM context, connection, or scope is unavailable."""


class RecordingError(Exception):
    """A recording cannot be used as evidence; repeating stop cannot repair it."""

    retryable = False

    def __init__(self, message: str, error_code: str = "recording_failed"):
        super().__init__(message)
        self.error_code = error_code


def js_snippet(expression: str | None) -> str | None:
    """Collapse an expression to a single-line, length-capped identifier."""
    if not expression:
        return None
    flat = " ".join(expression.split())
    if len(flat) > _SNIPPET_MAX:
        flat = flat[: _SNIPPET_MAX - 1] + "…"
    return flat


class JsEvaluationError(Exception):
    """JavaScript run in the page did not produce a Python value.

    Two causes, both of which mean the caller's expression did not do what
    it intended, and both of which used to be reported by *returning* a
    protocol object into the value channel instead of raising:

    - The expression threw (`throw new Error(...)`, TypeError, SyntaxError).
    - The expression produced a value that cannot cross the CDP boundary
      (DOM node, function, pending promise, ...).

    Attributes carry the full fidelity for Python callers; `str(exc)` is
    the flattened text the CLI failure envelope and LLM callers read.
    """

    def __init__(
        self,
        message: str,
        *,
        expression: str | None = None,
        stack: list[dict] | None = None,
        console: list[dict] | None = None,
    ):
        self.message = message
        self.expression = expression
        self.stack = stack or []
        self.console = console or []
        super().__init__(message)

    def __str__(self) -> str:
        parts = [self.message]
        snippet = js_snippet(self.expression)
        if snippet:
            parts.append(f"  expression: {snippet}")
        # Console output emitted before the throw is often the only record of
        # how the page got into the failing state — dropping it on the floor
        # is what makes a failed assertion take a dozen rounds to diagnose.
        for entry in self.console:
            parts.append(
                f"  console.{entry.get('level', 'log')}: {entry.get('text', '')}"
            )
        return "\n".join(parts)
