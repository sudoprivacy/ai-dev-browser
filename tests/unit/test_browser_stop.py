"""Chrome can exit between a child poll and the OS process identity check."""

import subprocess
import sys

import pytest

from ai_dev_browser.core import browser


@pytest.mark.parametrize("sent", [True, False], ids=["graceful", "fallback"])
def test_stop_collects_child_exiting_during_identity_check(monkeypatch, sent):
    async def send_close(*, port):
        return sent

    with subprocess.Popen(
        [sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        browser.remember_child(child)

        def exited_during_check(record):
            assert record["pid"] == child.pid and child.poll() is None
            child.stdin.close()
            assert child.wait(timeout=10) == 0
            return False

        monkeypatch.setattr(browser, "graceful_close_browser", send_close)
        monkeypatch.setattr(browser, "is_port_in_use", lambda *, port: False)
        monkeypatch.setattr(browser._session, "process_info", lambda pid: {"pid": pid})
        monkeypatch.setattr(browser._session, "same_process", exited_during_check)
        monkeypatch.setattr(browser, "_cleanup_temp_profile", lambda port: None)
        monkeypatch.setattr(browser.registry, "unregister_instance", lambda port: None)
        monkeypatch.setattr(
            browser,
            "_kill_process_tree",
            lambda pid: pytest.fail("child already exited"),
        )
        try:
            result = browser._graceful_stop(12345, child.pid)
            assert result["method"] == ("graceful" if sent else "force")
            assert child.stderr.closed
        finally:
            child.stdin.close()
            browser.collect_child(child.pid, timeout=10)
