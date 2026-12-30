"""Private transport failure evidence; no protocol parameters or error text."""

import asyncio
from contextlib import suppress
import json
import traceback

import aiohttp
from aiohttp import web
import psutil


def transport_diagnostics(worker, path):
    def report(error, started):
        frames, method = [], None
        for frame, line in traceback.walk_tb(error.__traceback__):
            module = frame.f_globals.get("__name__", "")
            function = frame.f_code.co_name
            frames.append({"module": module, "function": function, "line": line})
            if module == "ai_dev_browser.remote.cdp" and function == "call":
                method = frame.f_locals.get("method")
        record = worker.browser or {}
        pid = record.get("pid")
        try:
            process = psutil.Process(pid) if pid else None
            alive = process.is_running() if process else False
            memory = process.memory_info().rss if process else None
        except psutil.Error:
            alive, memory = False, None
        page = worker.session._page if worker.session else None
        reader = getattr(page, "reader", None)
        data = {
            "exceptionType": type(error).__name__,
            "elapsedSeconds": asyncio.get_running_loop().time() - started,
            "failedProtocolMethod": method,
            "frames": frames,
            "transport": record.get("transport"),
            "ownedChromeAlive": alive,
            "ownedChromeRssBytes": memory,
            "availableMemoryBytes": psutil.virtual_memory().available,
            "controlEpoch": worker.control.epoch,
            "targetEpoch": worker.control.target_epoch,
            "pageSocketAllocated": page is not None,
            "pageDisconnected": page.disconnected if page else None,
            "pageReaderDone": reader.done() if reader else None,
            "httpSessionClosed": worker.http.closed if worker.http else None,
            "actionRetryOrReconnectPerformed": False,
            "protocolParametersAndExceptionTextRecorded": False,
            "exclusiveCauseEstablished": False,
        }
        path.write_text(json.dumps(data, indent=2) + "\n")

    @web.middleware
    async def observe(request, handler):
        started = asyncio.get_running_loop().time()
        try:
            return await handler(request)
        except (aiohttp.ClientError, ConnectionError, TimeoutError) as error:
            # Diagnostics must never replace the original HTTP exception.
            with suppress(Exception):
                report(error, started)
            raise

    return observe
