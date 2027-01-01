"""Cross-platform process management utilities.

This module provides process inspection and termination:
- get_pid_on_port: Find which process is listening on a port
- _kill_process_tree: Terminate a process and all its children

Example:
    pid = get_pid_on_port(9350)
    if pid:
        _kill_process_tree(pid)
"""

import contextlib
import logging
import platform
import subprocess
import sys
import threading


logger = logging.getLogger(__name__)


_children: dict[int, subprocess.Popen] = {}
_children_lock = threading.Lock()


def _close_child_stderr(child: subprocess.Popen) -> None:
    if child.stderr is not None:
        child.stderr.close()


def remember_child(child: subprocess.Popen) -> None:
    """Retain owned Chrome handles after startup has finished reading stderr."""
    with _children_lock:
        for pid, previous in list(_children.items()):
            if previous.poll() is not None:
                del _children[pid]
                _close_child_stderr(previous)
        if child.poll() is None:
            _children[child.pid] = child
        else:
            _close_child_stderr(child)


def collect_child(pid: int, timeout: float = 0.0) -> bool:
    """Reap an owned child. Return false if the tracked child has not exited."""
    with _children_lock:
        child = _children.get(pid)
    if child is None:
        return True
    try:
        child.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return False
    with _children_lock:
        if _children.get(pid) is child:
            del _children[pid]
            _close_child_stderr(child)
    return True


def no_console_options() -> dict:
    """Keep background console programs from allocating a Windows terminal."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def detached_process_options() -> dict:
    """Outlive a CLI caller without giving a Windows venv child a console.

    Windows console executables need explicit console-free startup, including
    workers launched through a venv's executable. Keep the Unix session contract
    separate from the Windows console-allocation contract.
    """
    options = no_console_options()
    if sys.platform == "win32":
        options["creationflags"] |= subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    return options


def get_pid_on_port(port: int) -> int | None:
    """
    Get the PID of the process listening on a port.

    Cross-platform: uses lsof on Unix, netstat on Windows.

    Args:
        port: Port number to check

    Returns:
        PID if found, None otherwise.

    Example:
        pid = get_pid_on_port(9350)
        if pid:
            print(f"Chrome PID: {pid}")
    """
    system = platform.system()

    # Force UTF-8 + ignore decode errors on both branches: text=True alone
    # defers to the OS locale, which on Chinese Windows is GBK. netstat's
    # output contains characters that may not be GBK-decodable, raising
    # UnicodeDecodeError mid-decode and leaving result.stdout = None →
    # downstream `.split("\n")` blows up with AttributeError. Hard-coding
    # UTF-8 + errors="ignore" makes the decode non-fatal; we only need the
    # ASCII parts of the output (port numbers, PIDs, "LISTENING") so
    # dropping a few CJK bytes is harmless.
    if system == "Darwin" or system == "Linux":
        # Use lsof on Unix-like systems
        try:
            result = subprocess.run(
                ["lsof", "-i", f":{port}", "-t", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=5,
                **no_console_options(),
            )
            if result.returncode == 0 and (result.stdout or "").strip():
                # lsof -t returns just the PID
                return int(result.stdout.strip().split("\n")[0])
        except (
            subprocess.TimeoutExpired,
            ValueError,
            FileNotFoundError,
            UnicodeDecodeError,
        ):
            pass
    elif system == "Windows":
        # Use netstat on Windows (without -p TCP to include IPv6 listeners)
        try:
            result = subprocess.run(
                ["netstat", "-ano"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=5,
                **no_console_options(),
            )
            for line in (result.stdout or "").split("\n"):
                if f":{port}" in line and "LISTENING" in line and "TCP" in line:
                    parts = line.split()
                    if parts:
                        return int(parts[-1])
        except (
            subprocess.TimeoutExpired,
            ValueError,
            FileNotFoundError,
            UnicodeDecodeError,
        ):
            pass

    return None


def _kill_process_tree(pid: int) -> bool:
    """
    Kill a process and all its children (process tree).

    On Windows, Chrome spawns child processes that continue running even after
    the parent is killed. This function kills the entire process tree.

    Cross-platform: uses taskkill /T on Windows, SIGKILL on Unix.

    Args:
        pid: Process ID to kill (including all descendants)

    Returns:
        True if kill command was executed, False on error.

    Example:
        pid = get_pid_on_port(9350)
        if pid:
            _kill_process_tree(pid)
            print("Chrome terminated")
    """
    try:
        if platform.system() == "Windows":
            # Use taskkill /T to kill process tree on Windows
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
                **no_console_options(),
            )
        else:
            # On Unix-like systems, use SIGKILL
            import os
            import signal

            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(pid), signal.SIGKILL)  # type: ignore[attr-defined]
        collect_child(pid, timeout=0.5)
        return True
    except Exception as e:
        logger.warning(f"Failed to kill process tree for PID {pid}: {e}")
        return False
