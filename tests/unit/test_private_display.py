"""A filesystem-only X display is exclusive even across worker processes."""

import os
import subprocess
import sys

import pytest

from ai_dev_browser.remote.window import _reserve_private_display

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Private X11 on Linux")


def test_display_excludes_live_sockets_and_other_workers(tmp_path):
    (tmp_path / ".X100-lock").touch()
    (tmp_path / ".X11-unix").mkdir()
    (tmp_path / ".X11-unix" / "X101").touch()
    (tmp_path / ".adb-X102").symlink_to(tmp_path)
    number, fd = _reserve_private_display(tmp_path)
    try:
        assert number == 103
        script = """
from pathlib import Path
import sys
from ai_dev_browser.remote.window import _reserve_private_display
number, fd = _reserve_private_display(Path(sys.argv[1]))
print(number)
"""
        other = subprocess.check_output([sys.executable, "-c", script, str(tmp_path)])
        assert int(other) == 104
        # Process exit releases the lease without a persistent owner record.
        next_number, other_fd = _reserve_private_display(tmp_path)
        os.close(other_fd)
        assert next_number == 104
    finally:
        os.close(fd)
    reused, fd = _reserve_private_display(tmp_path)
    os.close(fd)
    assert reused == number


def test_reuse_only_a_stopped_private_server(tmp_path):
    import socket

    from ai_dev_browser.remote.window import _record_private_socket

    folder = tmp_path / ".X11-unix"
    folder.mkdir()
    endpoint = folder / "X100"

    def reserve(expected):
        number, fd = _reserve_private_display(tmp_path)
        os.close(fd)
        assert number == expected

    with socket.socket(socket.AF_UNIX) as server:
        number, owner = _reserve_private_display(tmp_path)
        assert number == 100
        server.bind(str(endpoint))
        server.listen()
        _record_private_socket(number, owner, tmp_path)
        os.close(owner)  # the parent exited, Xvfb is still accepting connections
        reserve(101)
    reserve(100)
    assert endpoint.is_socket()

    # A replacement at the same path has no association with the old server.
    endpoint.unlink()
    with socket.socket(socket.AF_UNIX) as unrelated:
        unrelated.bind(str(endpoint))
    reserve(101)
    assert endpoint.is_socket()


def test_empty_private_display_volume_is_ready_before_xvfb(tmp_path):
    number, fd = _reserve_private_display(tmp_path)
    os.close(fd)
    assert number == 100
    directory = tmp_path / ".X11-unix"
    assert directory.is_dir()
    directory.rmdir()
    another = tmp_path / "other"
    another.mkdir()
    directory.symlink_to(another)
    with pytest.raises(RuntimeError, match="socket directory"):
        _reserve_private_display(tmp_path)
    assert not list(another.iterdir())
