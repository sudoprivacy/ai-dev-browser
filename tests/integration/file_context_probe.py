"""Observe the existing private file route and its original physical store."""

import hashlib
import json
from urllib.parse import quote


def file_tree(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


def file_headers(binding, controller, session, *, name=None, file_id=None):
    context = {
        "binding": binding,
        "controller": controller,
        **{key: session[key] for key in ("controlEpoch", "targetEpoch")},
    }
    if file_id is not None:
        context["fileId"] = file_id
    headers = {"X-ADB-Browser-Context": quote(json.dumps(context))}
    if name is not None:
        headers["X-ADB-Browser-File-Name"] = quote(name)
    return headers


async def refuse_upload(http, origin, token, binding, controller, reply, root, label):
    session = reply["session"]
    original = file_tree(root / "files")
    payload = ("must not stage into " + label).encode()
    async with http.post(
        origin + "/files/receive",
        headers={
            **file_headers(binding, controller, session, name=label + ".txt"),
            "Authorization": "Bearer " + token,
        },
        data=payload,
    ) as response:
        status, result = response.status, await response.json()
    after = file_tree(root / "files")
    evidence = {
        "context": label,
        "browserSessionId": session["browserSessionId"],
        "controlEpoch": session["controlEpoch"],
        "targetEpoch": session["targetEpoch"],
        "status": status,
        "result": result,
        "filesBefore": original,
        "filesAfter": after,
        "actualWorkerTcpAndFileStore": True,
        "principalsAreFixtures": True,
    }
    (root / (label + "-upload-context.json")).write_text(json.dumps(evidence, indent=2))
    assert (status, result) == (409, {"error": "browser_file_transfer_not_supported"})
    assert after == original
    return evidence
