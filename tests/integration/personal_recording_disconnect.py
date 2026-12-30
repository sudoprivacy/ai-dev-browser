"""Recording/disconnect oracles for the existing real Worker workflow."""

import asyncio
import copy
import hashlib
import json


def disconnect_snapshot(worker):
    recording = worker.session._recording if worker.session else None
    return {
        "control": worker.control.snapshot(),
        "recordingId": recording.capture.recording_id if recording else None,
        "phase": recording.phase if recording else None,
        "personalReference": copy.deepcopy(worker.personal_reference),
        "browserSessionId": (worker.browser or {}).get("session_id"),
    }


def checkpoint_rows(path):
    # A concurrent append may not have flushed its last complete row yet.
    return [json.loads(line) for line in path.read_bytes().split(b"\n")[:-1]]


async def require_checkpointed_input(path, value):
    async def ready():
        while True:
            rows = checkpoint_rows(path) if path.exists() else []
            if any(e.get("kind") == "click" for e in rows) and any(
                e.get("value") == value for e in rows
            ):
                return rows
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(ready(), 10)


def record_disconnect_observation(tmp_path, private, worker, before, status, calls):
    identity = before["recordingId"]
    terminal = private / (identity + ".json") if identity else None
    payload = (
        json.loads(terminal.read_bytes()) if terminal and terminal.exists() else {}
    )
    journal = private / (identity + ".events.jsonl") if identity else None
    rows = checkpoint_rows(journal) if journal and journal.exists() else []
    observation = {
        "before": before,
        "after": disconnect_snapshot(worker),
        "httpStatus": status,
        "terminalStatus": payload.get("status"),
        "terminalError": payload.get("error"),
        "checkpointEventCount": len(rows),
        "checkpointHasClick": any(e.get("kind") == "click" for e in rows),
        "checkpointHasInput": any("value" in e for e in rows),
        "checkpointSha256": hashlib.sha256(journal.read_bytes()).hexdigest()
        if journal and journal.exists()
        else None,
        "terminalWriterCalls": list(calls),
        "actualChromeAndWorkerHttp": True,
        "hostAuthorityAndWriterAreFixtures": True,
        "productOrProductionAcceptance": False,
    }
    path = tmp_path / "personal-recording-disconnect-observations.json"
    previous = json.loads(path.read_text()) if path.exists() else []
    path.write_text(json.dumps([*previous, observation], indent=2) + "\n")


async def require_recording_disconnect_refused(invoke, worker, code):
    original_session, original_browser = worker.session, worker.browser
    recording = original_session._recording
    before = disconnect_snapshot(worker)
    journal = worker.journal.read_bytes()
    reply = await invoke({"kind": "disconnect-existing-extension"}, status=409)
    assert reply == {"error": code}
    assert disconnect_snapshot(worker) == before
    assert worker.session is original_session and worker.browser is original_browser
    assert worker.session._recording is recording
    assert worker.journal.read_bytes() == journal
