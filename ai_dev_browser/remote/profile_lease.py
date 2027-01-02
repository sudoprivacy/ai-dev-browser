"""Exclusive ownership of a host-managed persistent browser volume."""

import os
import pathlib
import stat
from contextlib import ExitStack, contextmanager

from ai_dev_browser.core._session import profile_processes

from .control import ControlError


@contextmanager
def _lock_file(root):
    with pathlib.Path(root).joinpath(".worker.lock").open("a+b") as file:
        yield file


class ProfileLease:
    """Hold a volume lock until Chrome exits, including across containers.

    The host supplies this directory; it never comes from an agent or viewer.
    All workers for the volume must acquire this lease before launching Chrome.
    The lock file stays in place so contenders always lock the same inode.
    """

    def __init__(self, root):
        self._resources = ExitStack()
        self.file = self._resources.enter_context(_lock_file(root))
        try:
            if os.name == "nt":
                import msvcrt

                if self.file.tell() == 0:
                    self.file.write(b"\0")
                    self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._resources.close()
            raise RuntimeError("managed_browser_profile_already_owned") from None

    def prepare(self, profile):
        """Recover Chrome's stale singleton links under exclusive ownership."""
        profile = pathlib.Path(profile)
        if profile_processes(profile):
            raise RuntimeError("managed_browser_profile_process_still_running")
        if os.name != "nt":
            for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                link = profile / name
                # Never follow the links or delete any profile data. Chrome's
                # links can name an old container hostname after a hard stop.
                if link.is_symlink():
                    link.unlink()

    def use_macos_keychain(self, profile, *, private_cdp, extra_args):
        """Choose storage under the lease, before Chrome preferences are seeded."""
        import pwd

        if self.file.closed:
            raise ControlError("managed_browser_profile_lease_required")
        profile = pathlib.Path(profile)
        marker = profile / ".adb-macos-keychain"
        try:
            entry = marker.lstat()
        except FileNotFoundError:
            # Existing managed profiles predate native storage. Changing how
            # Chrome opens one can make every remembered login unreadable.
            if not private_cdp or any(profile.iterdir()):
                return False
            entry = None
        else:
            if (
                not private_cdp
                or not stat.S_ISREG(entry.st_mode)
                or entry.st_size
                or entry.st_nlink != 1
                or entry.st_uid != os.geteuid()
            ):
                raise ControlError("browser_profile_keychain_mismatch")

        if any(
            arg.lstrip("-").partition("=")[0].lower() == "use-mock-keychain"
            for arg in extra_args
        ):
            raise ControlError("browser_profile_keychain_mismatch")
        home = os.environ.get("HOME")
        expected = pathlib.Path(pwd.getpwuid(os.geteuid()).pw_dir)
        if (
            not home
            or not os.path.isabs(home)
            or pathlib.Path(home).resolve() != expected.resolve()
        ):
            raise ControlError("browser_profile_home_mismatch")
        if entry is None:
            marker.touch(mode=0o600, exist_ok=False)
        return True

    def close(self):
        self._resources.close()
