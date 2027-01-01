"""A released port and a missing OS identity do not prove a tracked child exited."""

import subprocess
import sys

import pytest

from ai_dev_browser.core import browser


@pytest.mark.parametrize("sent", [True, False], ids=["graceful", "fallback"])
def test_stop_waits_for_owned_child_when_identity_disappears(monkeypatch, sent):
    async def send_close(*, port):
        return sent

    with subprocess.Popen(
        [sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        browser.remember_child(child)

        def exit_child():
            assert child.poll() is None
            child.stdin.close()
            assert child.wait(timeout=10) == 0

        port_checks = 0

        def port_released(*, port):
            nonlocal port_checks
            port_checks += 1
            # The first poll finds the port free while the child is still alive.
            if port_checks == 2:
                exit_child()
            return False

        def identity_gone(record):
            assert record["pid"] == child.pid
            if not sent:
                # The fallback must also reap an exit during its identity check.
                exit_child()
            return False

        monkeypatch.setattr(browser, "graceful_close_browser", send_close)
        monkeypatch.setattr(browser, "is_port_in_use", port_released)
        monkeypatch.setattr(browser._session, "process_info", lambda pid: {"pid": pid})
        monkeypatch.setattr(browser._session, "same_process", identity_gone)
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
            assert child.returncode == 0 and child.stderr.closed
        finally:
            child.stdin.close()
            browser.collect_child(child.pid, timeout=10)
