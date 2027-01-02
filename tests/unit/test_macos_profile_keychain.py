"""Exercise the host -> worker -> private pipe -> actual Chrome arguments."""

import os
from types import SimpleNamespace

import pytest

from ai_dev_browser.core import chrome
from ai_dev_browser.remote import worker
from ai_dev_browser.remote.control import ControlError
from ai_dev_browser.remote.launch import LaunchOptions

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.name != "posix", reason="Aqua uses a POSIX pipe"),
]


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    import pwd

    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path))
    )
    args = []

    def capture(command, *a, **kw):
        args.append(command)
        raise RuntimeError("stop before spawning Chrome")

    monkeypatch.setattr(chrome, "_spawn_chrome", capture)
    return args


class Private(worker.Worker):
    def launch_options(self, action):
        return LaunchOptions(private_cdp=True)


async def attempt(root, *, flags=(), error="browser_start_failed", impl=Private):
    host = impl(root, "host", "agent", chrome_args=flags, chrome_path="test-chrome")
    try:
        host.bind({"orgId": "org", "userId": "owner", "sessionId": "one"})
        with pytest.raises(ControlError, match=error):
            await host.start({"isHeadless": True, "transport": "cdp"}, "owner")
    finally:
        await host.close()


async def test_private_profile_keeps_mode_under_new_session_roots(tmp_path, desktop):
    saved = tmp_path / "agent"
    saved.mkdir()
    for name in ("first", "resumed"):
        root = tmp_path / name
        root.mkdir()
        (root / "chrome").symlink_to(saved, target_is_directory=True)
        await attempt(root)
        assert (saved / "Default" / "Preferences").is_file()
        assert "--use-mock-keychain" not in desktop[-1]
        assert "--remote-debugging-pipe" in desktop[-1]
    assert len(desktop) == 2


async def test_preexisting_profile_keeps_its_mode(tmp_path, desktop):
    profile = tmp_path / "chrome"
    profile.mkdir()
    state = profile / "Local State"
    state.write_text("{}")
    for _ in range(2):
        await attempt(tmp_path)
        assert desktop[-1].count("--use-mock-keychain") == 1
        assert state.read_text() == "{}"
    assert not (profile / ".adb-macos-keychain").exists()


async def test_redirected_home_does_not_seed_the_wrong_mode(
    tmp_path, desktop, monkeypatch
):
    with monkeypatch.context() as patch:
        patch.setenv("HOME", str(tmp_path / "testing"))
        await attempt(tmp_path, error="browser_profile_home_mismatch")
    assert not desktop and not list((tmp_path / "chrome").iterdir())
    await attempt(tmp_path)
    assert "--use-mock-keychain" not in desktop[0]


async def test_no_downgrade_or_following_marker_links(tmp_path, desktop):
    await attempt(tmp_path)
    for flag in ("--use-mock-keychain", "--use-mock-keychain=false"):
        await attempt(
            tmp_path, flags=(flag,), error="browser_profile_keychain_mismatch"
        )
    await attempt(
        tmp_path, impl=worker.Worker, error="browser_profile_keychain_mismatch"
    )
    marker = tmp_path / "chrome" / ".adb-macos-keychain"
    marker.write_text("broken")
    await attempt(tmp_path, error="browser_profile_keychain_mismatch")
    marker.unlink()
    marker.symlink_to(tmp_path / "missing")
    await attempt(tmp_path, error="browser_profile_keychain_mismatch")
    assert not (tmp_path / "missing").exists()
    assert len(desktop) == 1


async def test_private_flags_cannot_redirect_another_profile(tmp_path, desktop):
    await attempt(
        tmp_path,
        flags=("--user-data-dir=other",),
        error="managed_browser_profile_override",
    )
    assert not desktop
    assert not (tmp_path / "chrome").exists()


async def test_other_platform_keeps_its_existing_launch(tmp_path, desktop, monkeypatch):
    monkeypatch.setattr(worker, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setenv("HOME", str(tmp_path / "testing"))
    await attempt(tmp_path)
    assert not (tmp_path / "chrome" / ".adb-macos-keychain").exists()
    assert len(desktop) == 1
