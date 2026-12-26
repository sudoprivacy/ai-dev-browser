import subprocess
import sys

import pytest

from ai_dev_browser.core.process import collect_child, remember_child
from ai_dev_browser.remote.launch import LaunchOptions
from ai_dev_browser.remote.worker import Worker


def test_fresh_worker_keeps_policy_without_copying_session(tmp_path):
    class HostWorker(Worker):
        def launch_options(self, action):
            return LaunchOptions(size=(1440, 960), locale="de")

    parent = HostWorker(
        tmp_path / "main",
        "host",
        "agent",
        chrome_args=["--foo"],
        existing_extension_root=tmp_path / "leases",
        require_agent_authorization=True,
        require_host_authorization=True,
    )
    parent.bind({"orgId": "org", "userId": "owner", "sessionId": "first"})
    parent.http = object()
    with pytest.raises(ValueError):
        parent.isolated(parent.root)
    child = parent.isolated(tmp_path / "second")
    assert child.launch_options({}).size == (1440, 960)
    assert child.require_agent_authorization and child.require_host_authorization
    assert child.existing_extension.root == parent.existing_extension.root
    assert child.profile_lease is not parent.profile_lease
    assert child.control is not parent.control and child.files is not parent.files
    assert child.http is parent.http and child.binding is None
    child.chrome_args.append("--bar")
    assert parent.chrome_args == ["--foo"]


def test_managed_launch_defaults():
    options = LaunchOptions()
    assert options.size == (1280, 900)
    assert not options.stealth
    assert options.locale is None and options.timezone is None
    for size in [(319, 900), (1000, 8193), (500, 500.0)]:
        with pytest.raises(ValueError):
            LaunchOptions(size=size)


def test_collect_only_owned_child():
    with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
        remember_child(child)
        collect_child(child.pid, timeout=10)
        assert child.returncode == 0
        collect_child(child.pid)
