"""Read back the same managed recording around its guarded switch request."""

import json

from tests.integration.personal_recording_disconnect import disconnect_snapshot


def record_switch(tmp_path, worker, before, result, writer_calls, **details):
    row = {
        "before": before,
        "after": disconnect_snapshot(worker),
        "result": result,
        "terminalWriterCalls": list(writer_calls),
        "actualWorkerHttpAndChrome": True,
        "hostAuthorizationAndWriterAreFixtures": True,
        **details,
    }
    file = tmp_path / "managed-switch-recording-observations.json"
    previous = json.loads(file.read_text()) if file.exists() else []
    file.write_text(json.dumps([*previous, row], indent=2) + "\n")


async def require_switch_refused(invoke, worker, tmp_path, writer_calls, code):
    session, browser = worker.session, worker.browser
    recording = session._recording
    before = disconnect_snapshot(worker)
    journal = worker.journal.read_bytes()
    reply = None
    try:
        reply = await invoke({"kind": "close-managed-for-switch"}, status=409)
        assert reply == {"error": code}
        assert disconnect_snapshot(worker) == before
        assert worker.session is session and worker.browser is browser
        assert session._recording is recording
        assert worker.journal.read_bytes() == journal
    finally:
        record_switch(tmp_path, worker, before, reply, writer_calls)
