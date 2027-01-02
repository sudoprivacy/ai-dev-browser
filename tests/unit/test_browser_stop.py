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


@pytest.mark.parametrize("all_browsers", [False, True])
def test_stop_preserves_profile_until_owned_process_exits(monkeypatch, all_browsers):
    port = 31976
    cleaned = []

    async def disconnected(**_):
        return False

    with subprocess.Popen(
        [sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        browser.remember_child(child)
        # Chrome has already closed its debugging endpoint. Its process
        # identity is unavailable during the final profile flush.
        monkeypatch.setattr(browser, "graceful_close_browser", disconnected)
        monkeypatch.setattr(browser._session, "process_info", lambda _: None)
        monkeypatch.setattr(browser, "_query_chrome_guid", lambda _: "owned")
        monkeypatch.setattr(browser.registry, "lookup", lambda *_: True)
        monkeypatch.setattr(browser.registry, "registered_ports", lambda: {port})
        monkeypatch.setattr(browser, "get_pid_on_port", lambda _: child.pid)
        monkeypatch.setattr(
            browser, "find_debug_chromes", lambda: [(port, child.pid, None)]
        )
        monkeypatch.setattr(browser, "_cleanup_temp_profile", cleaned.append)
        monkeypatch.setattr(browser.registry, "unregister_instance", cleaned.append)
        stop = browser._graceful_stop
        monkeypatch.setattr(
            browser, "_graceful_stop", lambda p, pid: stop(p, pid, timeout=0.05)
        )
        options = {"stop_all": True} if all_browsers else {"port": port}
        try:
            result = browser.browser_stop(**options)
            assert result["stopped"] is False and result["count"] == 0
            assert result["error_code"] == "transient" and result["retryable"]
            assert not cleaned and child.poll() is None and not child.stderr.closed
            child.stdin.close()
            assert child.wait(timeout=5) == 0
            result = browser.browser_stop(**options)
            assert result["stopped"] is True and result["count"] == 1
            assert cleaned == [port, port] and child.stderr.closed
        finally:
            child.stdin.close()
            browser.collect_child(child.pid, timeout=5)


def test_disconnected_close_waits_for_late_child_exit(monkeypatch):
    async def disconnected(**_):
        return False

    with subprocess.Popen(
        [sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        browser.remember_child(child)
        collect = browser.collect_child

        def final_poll(pid, timeout=0):
            assert child.poll() is None and pid == child.pid
            child.stdin.close()
            return collect(pid, timeout=timeout)

        monkeypatch.setattr(browser, "graceful_close_browser", disconnected)
        monkeypatch.setattr(browser._session, "process_info", lambda _: None)
        monkeypatch.setattr(browser, "collect_child", final_poll)
        monkeypatch.setattr(browser, "_cleanup_temp_profile", lambda _: None)
        monkeypatch.setattr(browser.registry, "unregister_instance", lambda _: None)
        try:
            browser._graceful_stop(31977, child.pid)
            assert child.returncode == 0 and child.stderr.closed
        finally:
            child.stdin.close()
            collect(child.pid, timeout=5)


@pytest.mark.parametrize("late_exit", [True, False], ids=["delayed", "timeout"])
def test_stop_waits_for_chrome_started_by_another_cli(monkeypatch, late_exit):
    """The stopping CLI has no Popen handle, even for an owned browser."""
    actions = []

    async def disconnected(**_):
        return False

    with subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            "import sys; print(1, flush=True); sys.stdin.read()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        assert child.stdout.readline().strip() == b"1"

        # Deliberately omit remember_child, as in the separate browser_stop CLI.
        def terminate(pid):
            assert pid == child.pid
            actions.append("signal")
            return True

        same_process = browser._session.same_process

        def still_running(record):
            live = same_process(record)
            if actions and live:
                actions.append("pending")
                if late_exit:
                    child.stdin.close()
                    assert child.wait(timeout=10) == 0
            return live

        monkeypatch.setattr(browser, "graceful_close_browser", disconnected)
        monkeypatch.setattr(browser, "_kill_process_tree", terminate)
        monkeypatch.setattr(browser._session, "same_process", still_running)
        monkeypatch.setattr(
            browser, "_cleanup_temp_profile", lambda _: actions.append("cleanup")
        )
        monkeypatch.setattr(
            browser.registry,
            "unregister_instance",
            lambda _: actions.append("unregister"),
        )
        try:
            if late_exit:
                result = browser._graceful_stop(31978, child.pid, timeout=2)
                assert result["method"] == "force"
                assert actions == ["signal", "pending", "cleanup", "unregister"]
            else:
                with pytest.raises(TimeoutError):
                    browser._graceful_stop(31978, child.pid, timeout=0.05)
                assert actions[:2] == ["signal", "pending"]
                assert not {"cleanup", "unregister"}.intersection(actions)
                assert child.poll() is None
        finally:
            child.stdin.close()
            child.wait(timeout=10)
