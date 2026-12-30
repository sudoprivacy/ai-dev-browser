import json
from pathlib import Path
import sys
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path.cwd() / "tests/unit"))
from test_worker_host_authorization import (
    BINDING,
    CONTROLLER,
    CurrentAccess,
    serving,
    with_page,
    worker_at,
)


def headers(worker):
    context = {
        "binding": BINDING,
        "controller": CONTROLLER,
        "controlEpoch": worker.control.epoch,
        "targetEpoch": worker.control.target_epoch,
    }
    return {
        "X-ADB-Browser-Context": quote(json.dumps(context)),
        "X-ADB-Browser-File-Name": "original-selection.txt",
    }


@pytest.mark.parametrize("session_type", ["personal", "closed", "managed"])
async def test_upload_stages_only_to_current_managed_browser_file_store(
    tmp_path, session_type
):
    worker, access = worker_at(tmp_path), CurrentAccess()
    await with_page(worker)
    if session_type == "personal":
        worker.personal_reference = {"sessionId": "personal", "profileId": "profile"}
    elif session_type == "closed":
        worker.session = None
        worker.browser = None
    else:
        worker.session.files = worker.files
    payload = b"original file selection"

    async with serving(worker, host_authorization=access) as (http, origin):
        async with http.post(
            origin + "/files/receive", data=payload, headers=headers(worker)
        ) as response:
            result = await response.json()
            if session_type == "managed":
                assert response.status == 200
                assert (
                    worker.files.path(result["file"]["id"], kind="upload").read_bytes()
                    == payload
                )
            else:
                assert (response.status, result) == (
                    409,
                    {"error": "browser_file_transfer_not_supported"},
                )
                assert not worker.files._index
                assert not list(worker.files.uploads.iterdir())
