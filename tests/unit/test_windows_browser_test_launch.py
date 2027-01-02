import concurrent.futures
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_dev_browser import _windows_tests as windows_tests
from ai_dev_browser.core import chrome, config, electron_testing

TEST_SID = "S-1-5-21-1-2-3-1004"


@pytest.fixture
def test_account(monkeypatch, tmp_path):
    base = tmp_path / "windows-tests"
    base.mkdir()
    monkeypatch.delenv(windows_tests.SCOPE_ENV, raising=False)
    monkeypatch.setattr(windows_tests, "_require_windows", lambda: None)
    monkeypatch.setattr(windows_tests, "_account_sid", lambda: TEST_SID)
    monkeypatch.setattr(windows_tests, "_bad_password_count", lambda: 0)
    monkeypatch.setattr(windows_tests, "_test_root", lambda: base)
    return base


def make_group(base, label):
    group = base / f"group-{label}"
    group.mkdir()
    (group / "test-account.sid").write_text(TEST_SID, encoding="ascii")
    (group / "failed-password-count").write_text("0", encoding="ascii")
    return group


def stub_test_command(monkeypatch, exit_code=0, *, start=None, wait=None):
    @contextmanager
    def popen(command, *, env):
        if start is not None:
            start(command, env)
        yield SimpleNamespace(
            wait=wait or (lambda **_: exit_code),
            kill=lambda: pytest.fail("The test command was unexpectedly killed"),
        )

    monkeypatch.setattr(windows_tests.subprocess, "Popen", popen)


@pytest.mark.parametrize("executable", ["chrome.exe", "msedge.exe"])
def test_final_browser_spawn_merges_every_disable_features_switch(
    monkeypatch, test_account, executable
):
    scope = make_group(test_account, executable)
    monkeypatch.setenv(windows_tests.SCOPE_ENV, str(scope))
    calls = []

    def popen(args, **_options):
        calls.append(args)
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(chrome.subprocess, "Popen", popen)
    chrome.launch_chrome(
        chrome_path=executable,
        headless=True,
        user_data_dir=scope / "profile",
        extra_args=[
            "--disable-features=Existing,CallerExtra",
            "/DISABLE-FEATURES=Other",
        ],
        override_default_args={
            "--disable-features": "Existing,AutofillAmbientAutofill"
        },
    )
    (args,) = calls
    switches = [
        arg for arg in args if arg.lstrip("-/").lower().startswith("disable-features")
    ]
    assert switches == [
        (
            "--disable-features=Existing,AutofillAmbientAutofill,CallerExtra,Other,"
            "AutofillAiWalletPrivatePasses"
        )
    ]
    assert "--headless=new" in args


def test_unscoped_browser_spawn_keeps_its_feature_switch(monkeypatch, test_account):
    spawn = []

    def popen(args, **_options):
        spawn.append(args)
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(chrome.subprocess, "Popen", popen)
    chrome.launch_chrome(
        chrome_path="chrome.exe",
        user_data_dir=test_account / "ordinary-profile",
        extra_args=["--disable-features=Existing"],
    )
    assert [arg for arg in spawn[0] if arg.startswith("--disable-features")] == [
        "--disable-features=Existing"
    ]
    assert not (test_account / "browser-starts.sqlite3").exists()


def test_foreign_and_overridden_profiles_are_refused_before_spawn(
    monkeypatch, test_account
):
    scope = make_group(test_account, "owned")
    foreign = make_group(test_account, "other")
    monkeypatch.setenv(windows_tests.SCOPE_ENV, str(scope))

    def popen(*_args, **_options):
        pytest.fail("A foreign browser profile reached subprocess.Popen")

    monkeypatch.setattr(chrome.subprocess, "Popen", popen)
    with pytest.raises(RuntimeError, match="inside the Windows test group"):
        chrome.launch_chrome(
            chrome_path="chrome.exe", headless=True, user_data_dir=foreign / "profile"
        )
    with pytest.raises(RuntimeError, match="inside the Windows test group"):
        chrome.launch_chrome(
            chrome_path="chrome.exe",
            headless=True,
            user_data_dir=scope / "profile",
            override_default_args={"--user-data-dir": str(foreign / "profile")},
        )
    assert not (foreign / "profile").exists()
    assert not (test_account / "browser-starts.sqlite3").exists()


def test_named_profiles_cannot_escape_the_test_group(monkeypatch, test_account):
    scope = make_group(test_account, "names")
    monkeypatch.setattr(config, "_WINDOWS_TEST_SCOPE", scope)
    monkeypatch.setattr(config, "DEFAULT_PROFILE_DIR", scope / "adb-data" / "profiles")
    assert config.get_workspace_profile_dir("first").is_relative_to(scope)
    with pytest.raises(RuntimeError, match="inside the Windows test group"):
        config.get_workspace_profile_dir(str(test_account / "existing-profile"))


def test_rate_limit_is_shared_between_parallel_groups(monkeypatch, test_account):
    monkeypatch.setattr(windows_tests, "time", lambda: 1000)
    groups = [make_group(test_account, str(index)) for index in range(6)]

    def admit(root):
        try:
            windows_tests.prepare_launch(
                root,
                ["chrome.exe", "--headless=new", f"--user-data-dir={root / 'profile'}"],
            )
        except RuntimeError as error:
            assert "Retry after 600 seconds" in str(error)
            return False
        return True

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(groups)) as pool:
        assert sum(pool.map(admit, groups)) == 3
    monkeypatch.setattr(windows_tests, "time", lambda: 1600)
    assert admit(groups[0])


def test_failed_spawn_consumes_slot(monkeypatch, test_account):
    scope = make_group(test_account, "failed")
    monkeypatch.setenv(windows_tests.SCOPE_ENV, str(scope))
    launches = []

    def popen(*_args, **_options):
        launches.append(1)
        raise OSError("Controlled process creation failure")

    monkeypatch.setattr(chrome.subprocess, "Popen", popen)
    args = ["chrome.exe", "--headless=new", f"--user-data-dir={scope / 'profile'}"]
    for _ in range(3):
        with pytest.raises(RuntimeError, match="Controlled process creation failure"):
            chrome._spawn_chrome(args)
    with pytest.raises(RuntimeError, match="start limit reached"):
        chrome._spawn_chrome(args)
    assert len(launches) == 3


def test_run_group_launches_child_with_fresh_scope_and_checks_sid(
    monkeypatch, test_account
):
    children = []

    def start(command, env):
        scope = Path(env[windows_tests.SCOPE_ENV])
        assert (scope / "test-account.sid").read_text(encoding="ascii") == TEST_SID
        assert (scope / "failed-password-count").read_text(encoding="ascii") == "0"
        assert Path(env["TEMP"]).is_relative_to(scope)
        assert env["TEMP"] == env["TMP"] == env["TMPDIR"]
        children.append((command, scope))

    stub_test_command(monkeypatch, start=start)
    with pytest.raises(RuntimeError, match="dedicated Windows test SID"):
        windows_tests.run_group("S-1-5-99", ["unwanted"])
    assert windows_tests.run_group(TEST_SID, ["first"]) == 0
    assert windows_tests.run_group(TEST_SID, ["second"]) == 0
    assert [command for command, _ in children] == [["first"], ["second"]]
    first, second = [scope for _, scope in children]
    assert first != second
    assert not first.exists() and not second.exists()


@pytest.mark.parametrize("exit_code", [0, 7])
def test_cleanup_failure_reports_leftover_group_without_changing_exit_code(
    monkeypatch, test_account, capsys, exit_code
):
    group = test_account / "group-locked"
    group.mkdir()

    class LockedGroup:
        name = str(group)

        def cleanup(self):
            raise PermissionError("Profile is still in use")

    monkeypatch.setattr(
        windows_tests.tempfile, "TemporaryDirectory", lambda **_: LockedGroup()
    )
    stub_test_command(monkeypatch, exit_code)
    assert windows_tests.run_group(TEST_SID, ["test"]) == exit_code
    assert group.is_dir()
    warning = capsys.readouterr().err
    assert "Could not remove Windows test group directory" in warning
    assert str(group) in warning


@pytest.mark.parametrize(("exit_code", "expected"), [(0, 1), (7, 7)])
def test_account_failure_count_increase_fails_a_passing_group(
    monkeypatch, test_account, capsys, exit_code, expected
):
    counts = iter([2, 3])
    monkeypatch.setattr(windows_tests, "_bad_password_count", lambda: next(counts))
    stub_test_command(monkeypatch, exit_code)
    assert windows_tests.run_group(TEST_SID, ["test"]) == expected
    error = capsys.readouterr().err
    assert "failed-password count increased from 2 to 3" in error
    assert f"Test command exit code: {exit_code}" in error
    assert list(test_account.iterdir()) == []


def test_observed_increase_survives_later_count_reset(
    monkeypatch, test_account, capsys
):
    count = 2
    waits = 0
    scope = None

    def start(_command, env):
        nonlocal scope
        scope = Path(env[windows_tests.SCOPE_ENV])

    def wait(timeout=None):
        nonlocal count, waits
        waits += 1
        if timeout is not None:
            # First observe a reset of the initial count, then a new failure.
            count = waits - 1
            raise subprocess.TimeoutExpired("test", timeout)
        count = 0
        args = ["chrome.exe", "--headless=new", f"--user-data-dir={scope / 'profile'}"]
        with pytest.raises(RuntimeError, match="already failed for this test group"):
            windows_tests.prepare_launch(scope, args)
        assert not (test_account / "browser-starts.sqlite3").exists()
        return 0

    monkeypatch.setattr(windows_tests, "_bad_password_count", lambda: count)
    stub_test_command(monkeypatch, start=start, wait=wait)
    assert windows_tests.run_group(TEST_SID, ["test"]) == 1
    assert waits == 3
    assert "failed-password count increased from 0 to 1" in capsys.readouterr().err
    assert list(test_account.iterdir()) == []


def test_unavailable_counter_stops_before_starting_group(monkeypatch, test_account):
    def unavailable():
        raise RuntimeError("Windows reported an unknown failed-password count")

    def run(*_args, **_kwargs):
        pytest.fail("The test command started with an unknown failed-password count")

    monkeypatch.setattr(windows_tests, "_bad_password_count", unavailable)
    monkeypatch.setattr(windows_tests.subprocess, "Popen", run)
    with pytest.raises(RuntimeError, match="unknown failed-password count"):
        windows_tests.run_group(TEST_SID, ["test"])
    assert list(test_account.iterdir()) == []


def test_after_check_error_preserves_nonzero_exit_and_still_cleans_group(
    monkeypatch, test_account, capsys
):
    counts = iter([0])

    def read_count():
        count = next(counts, None)
        if count is None:
            raise OSError("Counter unavailable at group exit")
        return count

    monkeypatch.setattr(windows_tests, "_bad_password_count", read_count)
    stub_test_command(monkeypatch, 7)
    assert windows_tests.run_group(TEST_SID, ["test"]) == 7
    assert "Counter unavailable at group exit" in capsys.readouterr().err
    assert list(test_account.iterdir()) == []


def test_increased_counter_blocks_more_browser_starts_before_reserving(
    monkeypatch,
    test_account,
):
    scope = make_group(test_account, "failed-logon")
    monkeypatch.setenv(windows_tests.SCOPE_ENV, str(scope))
    monkeypatch.setattr(windows_tests, "_bad_password_count", lambda: 1)

    def popen(*_args, **_kwargs):
        pytest.fail("A browser started after the account's count increased")

    monkeypatch.setattr(chrome.subprocess, "Popen", popen)
    args = ["chrome.exe", "--headless=new", f"--user-data-dir={scope / 'profile'}"]
    with pytest.raises(
        RuntimeError, match="failed-password count increased from 0 to 1"
    ):
        chrome._spawn_chrome(args)
    monkeypatch.setattr(windows_tests, "_bad_password_count", lambda: 0)
    with pytest.raises(RuntimeError, match="already failed for this test group"):
        chrome._spawn_chrome(args)
    assert not (test_account / "browser-starts.sqlite3").exists()


async def test_interactive_browsers_are_refused_in_headless_scope(
    monkeypatch,
    test_account,
):
    scope = make_group(test_account, "headless")
    monkeypatch.setenv(windows_tests.SCOPE_ENV, str(scope))
    with pytest.raises(RuntimeError, match="unified headless"):
        chrome._spawn_chrome(["chrome.exe", f"--user-data-dir={scope / 'profile'}"])
    with pytest.raises(
        electron_testing.ElectronTestError, match="interactive Windows test"
    ):
        async with electron_testing.launch_electron_test(__file__):
            pytest.fail("An interactive app entered the headless test scope")
    assert not (test_account / "browser-starts.sqlite3").exists()
