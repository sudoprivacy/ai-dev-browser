"""Bounded protocol work that must settle before its scope can be released."""

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

_T = TypeVar("_T")


async def settle(operation: Coroutine[Any, Any, _T]) -> _T:
    """Preserve cancellation after the original operation reaches a result."""
    pending = asyncio.create_task(operation)
    interrupted = False
    try:
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                interrupted = True
        result = pending.result()
    except Exception as error:
        if interrupted:
            raise asyncio.CancelledError from error
        raise
    if interrupted:
        raise asyncio.CancelledError
    return result
