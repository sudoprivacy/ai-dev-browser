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
