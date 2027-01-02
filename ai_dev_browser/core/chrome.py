"""Chrome executable detection and launching.

This module provides cross-platform Chrome management:
- find_chrome: Detect Chrome installation path
- launch_chrome: Start Chrome with remote debugging

Example:
    chrome_path = find_chrome()
    if chrome_path:
        process = launch_chrome()
"""

import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from .._windows_tests import active_scope, prepare_launch, require_group_profile
from .config import DEFAULT_DEBUG_PORT, DEFAULT_PROFILE_PREFIX, resolve_viewport

logger = logging.getLogger(__name__)


def find_chrome() -> str | None:
    """
    Find Chrome executable path based on platform.

    Resolution order:
      1. `AI_DEV_BROWSER_CHROME` env var — absolute path to a Chrome
         executable. Use when Chrome lives in a non-default location,
         e.g. CI environments where actions like
         `browser-actions/setup-chrome` drop the binary into
         `/opt/hostedtoolcache/setup-chrome/<version>/x64/chrome`. If
         your workflow already exports `CHROME_PATH` (Puppeteer /
         Playwright convention), bridge it with one line:
         `AI_DEV_BROWSER_CHROME=$CHROME_PATH` — we deliberately keep
         a single canonical env name here.
      2. Known per-platform install paths (Darwin/Windows/Linux).
      3. `which`/`shutil.which` for common command names on Unix.

    Returns:
        Path to Chrome executable, or None if not found.

    Example:
        chrome = find_chrome()
        if chrome:
            print(f"Chrome at: {chrome}")
        else:
            print("Chrome not found")
    """
    # 1. Env override — highest priority. Single canonical name; users
    # who already export CHROME_PATH for Puppeteer/Playwright bridge it
    # in their workflow rather than us silently accepting both.
    env_path = os.environ.get("AI_DEV_BROWSER_CHROME")
    if env_path and Path(env_path).is_file():
        return env_path

    system = platform.system()

    if system == "Darwin":  # macOS
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            str(
                Path.home()
                / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
            ),
        ]
    elif system == "Windows":
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            str(Path.home() / r"AppData\Local\Google\Chrome\Application\chrome.exe"),
        ]
    else:  # Linux
        candidates = [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/snap/bin/chromium",
        ]

    # Check known paths
    for candidate in candidates:
        if Path(candidate).exists():
            return candidate

    # Try to find via 'which' on Unix-like systems
    if system != "Windows":
        for cmd in [
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
        ]:
            result = shutil.which(cmd)
            if result:
                return result

    return None


def _ensure_no_session_restore(user_data_dir: Path) -> None:
    """Ensure Chrome won't restore previous session on startup.

    Sets restore_on_startup=5 in Preferences file, which tells Chrome
    to open a new tab page instead of restoring previous tabs.

    Args:
        user_data_dir: Chrome user data directory path
    """
    import json

    default_dir = user_data_dir / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)

    prefs_file = default_dir / "Preferences"

    # Load existing preferences or start fresh
    prefs = {}
    if prefs_file.exists():
        try:
            prefs = json.loads(prefs_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prefs = {}

    # Set restore_on_startup to 5 (open new tab page)
    if "session" not in prefs:
        prefs["session"] = {}
    prefs["session"]["restore_on_startup"] = 5

    # Write back
    try:
        prefs_file.write_text(json.dumps(prefs), encoding="utf-8")
        logger.debug(f"Set restore_on_startup=5 in {prefs_file}")
    except OSError as e:
        logger.warning(f"Failed to write Preferences: {e}")


def launch_chrome(
    port: int = DEFAULT_DEBUG_PORT,
    headless: bool | str = False,
    user_data_dir: str | Path | None = None,
    profile_prefix: str = DEFAULT_PROFILE_PREFIX,
    extra_args: list[str] | None = None,
    override_default_args: dict[str, str | None] | None = None,
    silent_stderr: bool = False,
    start_url: str = "about:blank",
    disable_session_restore: bool = True,
    disable_session_crashed_bubble: bool = True,
    hide_crash_restore_bubble: bool = True,
    stealth: bool = True,
    chrome_path: str | None = None,
    display: str | None = None,
    debug_socket: int | None = None,
) -> subprocess.Popen:
    """
    Launch Chrome with remote debugging enabled.

    Creates an isolated Chrome instance with its own profile directory,
    suitable for browser automation without affecting user's Chrome.

    Args:
        chrome_path: Explicit Chrome executable; otherwise use find_chrome.
        port: Remote debugging port (default: DEFAULT_DEBUG_PORT)
        debug_socket: Owned POSIX socket descriptor for private CDP. Disables TCP.
        headless: Run in headless mode. Accepts:
            - `False` (default): windowed Chrome with a visible UI.
            - `True` / `"new"`: Chrome's new headless mode
              (`--headless=new`). Full Chrome architecture, supports
              automation flags and extensions.
            - `"old"`: legacy headless mode (`--headless`). Use when
              the new mode rejects launch with "Multiple targets are
              not supported in headless mode" — happens in some CI
              setups (older Chrome builds + `--enable-automation`).
        user_data_dir: Custom user data directory. If None, creates a temp directory.
        profile_prefix: Prefix for temp profile directory name
        extra_args: Additional Chrome command-line arguments appended after defaults.
        silent_stderr: If True, route Chrome's stderr to `subprocess.DEVNULL`
            instead of `subprocess.PIPE`. Default False preserves current
            behavior — `browser_start` captures Chrome's exit-time stderr
            to surface in the "Chrome exited unexpectedly" error.

            Set True in long-running multi-instance / multi-agent scenarios
            where you don't need the diagnostic and want to avoid PIPE
            buffer pressure from Chrome's GPU / Crashpad / V8 subsystems
            (these subsystems ignore `--disable-logging` and emit
            unconditional stderr). Trade-off: on a Chrome-exit-on-startup,
            the error message falls back to the generic "Chrome exited
            silently" wording with no captured detail.
        override_default_args: Override or remove default Chrome flags.
            Dict mapping flag name to new value, or None to remove.
            Examples: `{"--disable-extensions": None}` removes the flag;
            `{"--remote-allow-origins": "localhost"}` replaces its value.
            Flag matching is prefix-based (`--flag` matches `--flag=value`).

            Load-bearing defaults (removing breaks ai-dev-browser):
              `--remote-debugging-port`, `--user-data-dir`,
              `--remote-allow-origins`, `--enable-automation`.
        start_url: Initial URL to open (default: "about:blank" for clean state)
        disable_session_restore: Prevent Chrome from restoring previous tabs (default: True).
                                Sets restore_on_startup=5 in Preferences file.
        disable_session_crashed_bubble: Chrome flag --disable-session-crashed-bubble (default: True)
        hide_crash_restore_bubble: Chrome flag --hide-crash-restore-bubble (default: True)
        stealth: Launch without automation markers (default: True). Omits
            `--enable-automation` (navigator.webdriver=true + the "controlled by
            automated software" infobar) and `--disable-blink-features=Automation
            Controlled` (its "unsupported flag" warning bar), so the browser
            looks like a real one — navigator.webdriver=false, no bars — which is
            what bot detection (Google/Cloudflare) checks. `False` restores both
            flags (legacy behavior). Workspace discovery does not depend on these
            (see core/registry.py), so leaving stealth on has no downside.

    Returns:
        Popen process handle for the Chrome instance.

    Raises:
        FileNotFoundError: If Chrome executable not found.
        RuntimeError: If Chrome fails to start.

    Example:
        process = launch_chrome()
        # ... connect via CDP ...
        process.terminate()
    """
    chrome_path = chrome_path or find_chrome()
    if not chrome_path:
        raise FileNotFoundError(
            "Chrome executable not found. Please install Google Chrome or set the path manually."
        )

    # Create isolated user data directory if not provided. Unique PER LAUNCH
    # (mkdtemp), not just per port: on Windows a temp Chrome holds its profile
    # dir's lockfile for a moment after exit, so if the next launch reused the
    # same port-named dir it would fail to init the profile and never bind the
    # port ("port not listening after 30s"). The `{prefix}{port}_` prefix keeps
    # the port in the name so browser_stop's glob still finds it to clean up.
    test_scope = active_scope()
    if user_data_dir is None:
        user_data_dir = tempfile.mkdtemp(
            prefix=f"{profile_prefix}{port}_", dir=test_scope
        )
    if test_scope is not None:
        require_group_profile(test_scope, user_data_dir)

    # Disable session restore by setting Preferences
    # This prevents Chrome from restoring previous tabs on startup
    if disable_session_restore:
        _ensure_no_session_restore(Path(user_data_dir))

    # Build Chrome arguments (cross-platform)
    args = [
        chrome_path,
        *([f"--remote-debugging-port={port}"] if debug_socket is None else []),
        f"--user-data-dir={user_data_dir}",
        "--remote-allow-origins=*",  # Allow CDP connections for in-use detection
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-client-side-phishing-detection",
        "--disable-default-apps",
        "--disable-extensions",
        "--disable-hang-monitor",
        "--disable-popup-blocking",
        "--disable-prompt-on-repost",
        "--disable-sync",
        "--disable-translate",
        "--metrics-recording-only",
        "--safebrowsing-disable-auto-update",
        "--use-mock-keychain",
    ]

    # Automation markers — OFF by default (stealth). ai-dev-browser is always
    # LLM-as-user with no human watching, so it must not advertise automation to
    # bot detection (Google/Cloudflare/etc.). Two coupled flags:
    #   --enable-automation                     → navigator.webdriver=true, the
    #       "controlled by automated software" infobar, and it is what makes
    #       CDP Browser.getBrowserCommandLine return the command line.
    #   --disable-blink-features=AutomationControlled → only exists to undo the
    #       webdriver flag, and adds its own "unsupported flag" warning bar.
    # Dropping BOTH yields navigator.webdriver=false with no bars — a real
    # browser fingerprint. Workspace/profile discovery no longer depends on the
    # CDP cmdline readback (see core/registry.py), so nothing here needs them.
    # `stealth=False` restores the legacy pair for callers that want the markers.
    if not stealth:
        args.append("--enable-automation")
        args.append("--disable-blink-features=AutomationControlled")

    # Windowed mode: open a real desktop-sized OS window instead of Chrome's
    # tiny ~800x600 default, so a headed user isn't staring at a cramped window
    # AND innerWidth already matches the desktop viewport — get_active_tab's
    # device-metrics override then skips (innerWidth >= DESKTOP_MIN_WIDTH), so
    # the page renders 1:1 with no emulation down-scaling. SSOT: the size is the
    # same knob as the render viewport (config.resolve_viewport); a caller can
    # override via a later `--window-size` in extra_args, and
    # `AI_DEV_BROWSER_VIEWPORT=native` drops it. Headless has no visible window
    # to size — device-metrics is its viewport lever, left untouched here.
    if not headless:
        viewport = resolve_viewport()
        if viewport is not None:
            args.append(f"--window-size={viewport[0]},{viewport[1]}")

    # Workspace tag: identifies which working directory owns this Chrome.
    # Read back via CDP Browser.getBrowserCommandLine() in port.py.
    args.append(f"--ai-dev-browser-workspace={os.getcwd()}")

    # Session restore behavior (default: suppress for clean automation state)
    if disable_session_crashed_bubble:
        args.append("--disable-session-crashed-bubble")
    if hide_crash_restore_bubble:
        args.append("--hide-crash-restore-bubble")

    # `headless` accepts bool or explicit mode str. Truthy non-str → "new".
    if headless:
        mode = headless if isinstance(headless, str) else "new"
        if mode == "old":
            args.append("--headless")
        elif mode == "new":
            args.append("--headless=new")
        else:
            raise ValueError(
                f'headless must be False, True, "new", or "old"; got {headless!r}'
            )

    # Override or remove defaults. Match exact (`--flag`) or prefix
    # (`--flag=...`) so a single key handles both boolean and valued flags.
    if override_default_args:
        override_keys = set(override_default_args.keys())
        args = [
            a
            for a in args
            if not any(a == k or a.startswith(k + "=") for k in override_keys)
        ]
        for key, value in override_default_args.items():
            if value is not None:
                args.append(f"{key}={value}" if value else key)

    if extra_args:
        args.extend(extra_args)

    # Start URL goes last - use start_url parameter to control initial page
    if start_url:
        args.append(start_url)

    if debug_socket is not None:
        if os.name != "posix":
            raise ValueError("Private Chrome pipes require POSIX")
        if any(a.lstrip("-").lower().startswith("remote-debugging-") for a in args[1:]):
            raise ValueError("Conflicting managed debugging options")
        args.insert(1, "--remote-debugging-pipe")
        return _spawn_chrome(
            args, silent_stderr, display=display, debug_socket=debug_socket
        )
    if display is not None:
        return _spawn_chrome(args, silent_stderr=silent_stderr, display=display)
    return _spawn_chrome(args, silent_stderr=silent_stderr)


def _spawn_chrome(
    args: list[str],
    silent_stderr: bool = False,
    *,
    display: str | None = None,
    debug_socket: int | None = None,
) -> subprocess.Popen:
    """Shared detached process primitive for CDP and configured-profile startup."""
    test_scope = active_scope()
    if test_scope is not None:
        args = prepare_launch(test_scope, args)
    # Start Chrome process
    try:
        # Use subprocess.Popen on all platforms
        # On Unix, use start_new_session to detach from parent
        # On Windows, CREATE_NEW_PROCESS_GROUP for similar isolation
        stderr_target = subprocess.DEVNULL if silent_stderr else subprocess.PIPE
        popen_kwargs: dict[str, Any]
        if platform.system() == "Windows":
            popen_kwargs = {
                "stdout": subprocess.DEVNULL,
                "stderr": stderr_target,
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP,
            }
        else:
            popen_kwargs = {
                "stdout": subprocess.DEVNULL,
                "stderr": stderr_target,
                "start_new_session": True,
            }

        if display is not None:
            popen_kwargs["env"] = {**os.environ, "DISPLAY": display}
        logger.debug("Launching Chrome executable %s", args[0])
        if debug_socket is not None:
            # Popen closes every unrelated descriptor. execv preserves the
            # child's PID, so shutdown always uses the original process handle.
            popen_kwargs["stdin"] = debug_socket
            args = [
                sys.executable,
                "-I",
                "-S",
                str(Path(__file__).with_name("_pipe_exec.py")),
                *args,
            ]
        process = subprocess.Popen(args, **popen_kwargs)  # type: ignore[call-overload]

        logger.debug(f"Chrome process created, PID: {process.pid}")
    except Exception as e:
        raise RuntimeError(f"Failed to launch Chrome: {e}") from e

    return process
