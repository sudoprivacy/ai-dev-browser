"""Run one headless Chrome or Edge test group under a dedicated Windows account."""

from __future__ import annotations

import csv
import ctypes
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from ctypes import wintypes
from functools import cache
from pathlib import Path
from time import time

SCOPE_ENV = "AI_DEV_BROWSER_WINDOWS_TEST_SCOPE"
_ACCOUNT_FILE = "test-account.sid"
_PASSWORD_COUNT_FILE = "failed-password-count"
_PASSWORD_CHECK_FAILED = "failed-password-check"
_SID = re.compile(r"S-1-(?:\d+-)*\d+")
_DISABLE_FEATURES = ("AutofillAiWalletPrivatePasses", "AutofillAmbientAutofill")
_START_LIMIT = 3
_WINDOW_SECONDS = 600
_PASSWORD_SAMPLE_SECONDS = 1.0


def _require_windows() -> None:
    if os.name != "nt":
        raise RuntimeError("Use the Windows test entry on a Windows test account")


@cache
def _account_identity() -> tuple[str, str]:
    whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
    output = subprocess.check_output(
        [str(whoami), "/user", "/fo", "csv", "/nh"],
        text=True,
        errors="replace",
        timeout=5,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    account, sid = next(csv.reader(output.splitlines()))
    return account, sid


def _account_sid() -> str:
    return _account_identity()[1]


def _check_account(expected_sid: str) -> None:
    _require_windows()
    if not _SID.fullmatch(expected_sid) or _account_sid() != expected_sid:
        raise RuntimeError("Run this test group under its dedicated Windows test SID")


class _UserInfo11(ctypes.Structure):
    # USER_INFO_11 prefix through usri11_bad_pw_count. The string pointers are
    # padding for this query. Only the failed-password counter is read.
    _fields_ = [
        ("name", ctypes.c_void_p),
        ("comment", ctypes.c_void_p),
        ("user_comment", ctypes.c_void_p),
        ("full_name", ctypes.c_void_p),
        ("privilege", wintypes.DWORD),
        ("auth_flags", wintypes.DWORD),
        ("password_age", wintypes.DWORD),
        ("home_dir", ctypes.c_void_p),
        ("parameters", ctypes.c_void_p),
        ("last_logon", wintypes.DWORD),
        ("last_logoff", wintypes.DWORD),
        ("bad_password_count", wintypes.DWORD),
    ]


def _bad_password_count() -> int:
    account, _ = _account_identity()
    machine, _, username = account.rpartition("\\")
    # whoami uses the NetBIOS authority, which can differ from the DNS hostname.
    computer_name = ctypes.create_unicode_buffer(16)  # MAX_COMPUTERNAME_LENGTH + 1
    size = wintypes.DWORD(len(computer_name))
    get_name = ctypes.WinDLL("kernel32", use_last_error=True).GetComputerNameW
    get_name.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    get_name.restype = wintypes.BOOL
    if not get_name(computer_name, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    if machine.casefold() != computer_name.value.casefold() or not username:
        raise RuntimeError(
            "Use a local Windows test account for the failed-password check"
        )
    api = ctypes.WinDLL("netapi32")
    api.NetUserGetInfo.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    api.NetUserGetInfo.restype = wintypes.DWORD
    api.NetApiBufferFree.argtypes = [ctypes.c_void_p]
    api.NetApiBufferFree.restype = wintypes.DWORD
    buffer = ctypes.c_void_p()
    status = api.NetUserGetInfo(None, username, 11, ctypes.byref(buffer))
    try:
        if status or not buffer:
            raise RuntimeError(
                f"Could not read the Windows failed-password count (status {status})"
            )
        count = ctypes.cast(
            buffer, ctypes.POINTER(_UserInfo11)
        ).contents.bad_password_count
        if count == 0xFFFFFFFF:
            raise RuntimeError("Windows reported an unknown failed-password count")
        return count
    finally:
        if buffer:
            api.NetApiBufferFree(buffer)


def _check_group_password_count(root: Path, baseline: int) -> int:
    marker = root / _PASSWORD_CHECK_FAILED
    if marker.exists():
        raise RuntimeError(
            "The failed-password check already failed for this test group"
        )
    try:
        current = _bad_password_count()
        if current > baseline:
            raise RuntimeError(
                f"Windows test account failed-password count increased from {baseline} to {current}. "
                "Check the browser startup workaround before running more browser tests"
            )
        return current
    except (OSError, RuntimeError):
        try:
            marker.touch()
        except OSError as marker_error:
            print(
                f"Could not mark the Windows test group at {root}: {marker_error}",
                file=sys.stderr,
            )
        raise


def _test_root() -> Path:
    local_app_data = Path(os.environ["LOCALAPPDATA"]).resolve(strict=True)
    candidate = local_app_data / "ai-dev-browser" / "windows-tests"
    if candidate.resolve() != candidate:
        raise RuntimeError("Use a Windows test root inside the account's LocalAppData")
    return candidate


def active_scope() -> Path | None:
    """Return the verified group directory for an opted-in process."""
    value = os.environ.get(SCOPE_ENV)
    if value is None:
        return None
    _require_windows()
    root = Path(value).resolve(strict=True)
    if root.parent != _test_root() or not root.name.startswith("group-"):
        raise RuntimeError("Start the group with the ai-dev-browser Windows test entry")
    _check_account((root / _ACCOUNT_FILE).read_text(encoding="ascii").strip())
    return root


def require_group_profile(root: Path, profile: str | Path) -> None:
    directory = Path(profile).resolve()
    if directory == root or not directory.is_relative_to(root):
        raise RuntimeError(
            "Use a separate browser profile inside the Windows test group"
        )


def _reserve_start(database: Path) -> None:
    with closing(sqlite3.connect(database, timeout=5)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("CREATE TABLE IF NOT EXISTS starts (started REAL NOT NULL)")
        now = time()
        connection.execute(
            "DELETE FROM starts WHERE started <= ?", (now - _WINDOW_SECONDS,)
        )
        count, oldest = connection.execute(
            "SELECT count(*), min(started) FROM starts"
        ).fetchone()
        if count >= _START_LIMIT:
            remaining = math.ceil(oldest + _WINDOW_SECONDS - now)
            raise RuntimeError(
                f"Windows test browser start limit reached. Retry after {remaining} seconds"
            )
        connection.execute("INSERT INTO starts VALUES (?)", (now,))


def prepare_launch(root: Path, args: list[str]) -> list[str]:
    """Validate one test headless process, merge flags and reserve its start."""
    if Path(args[0]).name.lower() not in {"chrome.exe", "msedge.exe"}:
        raise RuntimeError("The Windows test entry supports headless Chrome and Edge")
    boundary = args.index("--") if "--" in args else len(args)
    switches = []
    for index, argument in enumerate(args[1:boundary], 1):
        if argument.startswith(("-", "/")):
            name, _, value = argument.lstrip("-/").partition("=")
            switches.append((index, name.lower(), value))
    headless = [value.lower() for _, name, value in switches if name == "headless"]
    if not headless or headless[-1] not in {"", "new"}:
        raise RuntimeError("Use unified headless mode in the Windows test entry")
    profiles = [value for _, name, value in switches if name == "user-data-dir"]
    if len(profiles) != 1 or not profiles[0]:
        raise RuntimeError("Specify one Windows test group browser profile")
    require_group_profile(root, profiles[0])

    features = [
        (index, value) for index, name, value in switches if name == "disable-features"
    ]
    merged = dict.fromkeys(
        feature.strip()
        for _, value in features
        for feature in value.split(",")
        if feature.strip()
    )
    merged.update(dict.fromkeys(_DISABLE_FEATURES))
    replaced = {index for index, _ in features}
    option = "--disable-features=" + ",".join(merged)
    effective = [
        args[0],
        option,
        *(arg for index, arg in enumerate(args[1:], 1) if index not in replaced),
    ]
    _check_group_password_count(
        root,
        int((root / _PASSWORD_COUNT_FILE).read_text(encoding="ascii")),
    )
    _reserve_start(root.parent / "browser-starts.sqlite3")
    return effective


def _run_test_command(
    command: list[str], env: dict[str, str], root: Path, baseline: int
) -> tuple[int, OSError | RuntimeError | None]:
    with subprocess.Popen(command, env=env) as child:
        try:
            while True:
                try:
                    code = child.wait(timeout=_PASSWORD_SAMPLE_SECONDS)
                except subprocess.TimeoutExpired:
                    code = None
                try:
                    baseline = _check_group_password_count(root, baseline)
                except (OSError, RuntimeError) as check_error:
                    if code is None:
                        code = child.wait()
                    return code, check_error
                if code is not None:
                    return code, None
        except KeyboardInterrupt:
            raise
        except BaseException:
            child.kill()
            raise


def run_group(expected_sid: str, command: list[str]) -> int:
    """Run the command with a fresh profile and the test account's shared budget."""
    _check_account(expected_sid)
    if SCOPE_ENV in os.environ:
        raise RuntimeError("Run each Windows browser test group from its own entry")
    baseline = _bad_password_count()
    base = _test_root()
    base.mkdir(parents=True, exist_ok=True)
    group = tempfile.TemporaryDirectory(prefix="group-", dir=base)
    root = Path(group.name)
    try:
        (root / _ACCOUNT_FILE).write_text(expected_sid, encoding="ascii")
        (root / _PASSWORD_COUNT_FILE).write_text(str(baseline), encoding="ascii")
        scratch = root / "temp"
        scratch.mkdir()
        env = {
            **os.environ,
            SCOPE_ENV: str(root),
            "TEMP": str(scratch),
            "TMP": str(scratch),
            "TMPDIR": str(scratch),
        }
        code, error = _run_test_command(command, env, root, baseline)
        if error is not None:
            print(f"{error}. Test command exit code: {code}", file=sys.stderr)
            return code or 1
        return code
    finally:
        try:
            group.cleanup()
        except OSError as error:
            print(
                f"Could not remove Windows test group directory {root}: {error}",
                file=sys.stderr,
            )
