"""Real browser fixtures for generated CLI / extension workflow tests."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from ai_dev_browser._windows_tests import SCOPE_ENV
from ai_dev_browser.cdp import runtime, service_worker
from ai_dev_browser.cdp import target as cdp_target
from ai_dev_browser.core import cdp_send, connect_browser, get_active_tab, js_evaluate
from ai_dev_browser.core.browser import browser_start
from ai_dev_browser.core.connection import BrowserClient
from ai_dev_browser.core.ext_bridge import _Bridge
from ai_dev_browser.core._transport import MAX_SIZE
from ai_dev_browser.core.extension import extension_dir

# Shared fixture visibility must not depend on which test module pytest collects
# before a module-level pytest_plugins declaration.
from .test_remote_view import remote_site as remote_site


@pytest.fixture(autouse=True)
def live_host_resource_receipts(request, tmp_path):
    if "live_extension" not in request.fixturenames and not os.environ.get(
        "AI_DEV_BROWSER_MANAGED_EXTENSION_PROFILE"
    ):
        yield
        return
    from .live_resources import record_host_resources

    record_host_resources(tmp_path, "before")
    try:
        yield
    finally:
        record_host_resources(tmp_path, "after")


@pytest.fixture
def lifecycle(tmp_path):
    from .browser_lifecycle_journeys import LifecycleJourneys
    from .browser_lifecycle_support import LifecycleServer

    server = LifecycleServer()
    journeys = LifecycleJourneys(tmp_path, server)
    try:
        yield journeys
    finally:
        journeys.cli.evidence(
            "lifecycle-trace",
            approvals=server.approvals,
            submissions=server.submissions,
            attempts=server.attempts,
        )
        journeys.cleanup()
        server.close()


@pytest.fixture
def configured_lifecycle_profile(tmp_path, lifecycle):
    from .browser_lifecycle_support import free_port, prepare_profile

    binary = os.environ.get("AI_DEV_BROWSER_TEST_EXTENSION_CHROME")
    if not binary:
        pytest.skip(
            "Set AI_DEV_BROWSER_TEST_EXTENSION_CHROME for installed-profile live tests"
        )
    port = free_port()
    profile, extension_id = prepare_profile(
        tmp_path, binary, port, lifecycle.server.url + "/login"
    )
    try:
        yield profile, binary, port, extension_id
    finally:
        # Release only this fixture's bridge; do not touch a user's default port.
        lifecycle.cli.env["AI_DEV_BROWSER_EXTENSION_BRIDGE_PORT"] = str(port)
        lifecycle.cli("browser_disconnect")


@pytest.fixture(params=[True, False], ids=["headless", "headful"])
def installed_lifecycle_mode(request):
    return request.param


@pytest.fixture
def cli(tmp_path):
    """Every invocation is a fresh process, with stdout/stderr checked separately."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("AI_DEV_BROWSER_")}
    for name in ("AI_DEV_BROWSER_CHROME", "AI_DEV_BROWSER_STARTUP_TIMEOUT", SCOPE_ENV):
        if name in os.environ:
            env[name] = os.environ[name]
    env["AI_DEV_BROWSER_RECORDING_DIR"] = str(tmp_path / "recordings")

    def invoke(tool, *args, exit_code=0):
        command = [
            sys.executable,
            "-m",
            f"ai_dev_browser.tools.{tool}",
            *map(str, args),
        ]
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
        assert result.stdout.strip(), (command, result.returncode, result.stderr)
        if "--help" in args:
            assert result.returncode == exit_code, (command, result.stderr)
            return result.stdout
        payload = json.loads(result.stdout)
        print(f"CLI {tool}: exit={result.returncode} {payload}", flush=True)
        assert result.returncode == exit_code, (command, payload, result.stderr)
        return payload

    return invoke


@pytest.fixture
def recording_browser(cli):
    result = cli("browser_start", "--headless", "True", "--temp", "--silent-stderr")
    try:
        yield result["port"]
    finally:
        cli("browser_stop", "--port", result["port"])


@pytest.fixture
def recording_page(tmp_path):
    """A visible interaction, animation and navigation with trusted input evidence."""
    first = tmp_path / "record-first.html"
    second = tmp_path / "record-second.html"
    second.write_text(
        "<style>body{margin:0;background:#eebb22;font:36px sans-serif;padding:60px}</style>"
        '<h1>Request submitted</h1><p id="done">Review complete</p>',
        encoding="utf-8",
    )
    first.write_text(
        """<!doctype html><meta charset="utf-8"><title>Recording acceptance</title>
<style>body{margin:0;background:#2244aa;color:white;font:32px sans-serif;padding:60px}
button,input,a{font:inherit;padding:12px}#panel{background:#227744;padding:20px}
body.open{background:#227744;transition:background .6s}a{color:white}</style>
<h1>New request</h1><button id="open">Open form</button>
<section id="panel" hidden><label>Request name <input id="name"></label>
<p id="preview">Enter a name</p><a id="next" href="record-second.html">Submit request</a></section>
<script>window.trusted=[];document.querySelector('#open').onclick=e=>{
trusted.push(e.isTrusted);document.body.classList.add('open');document.querySelector('#panel').hidden=false};
document.querySelector('#name').oninput=e=>{trusted.push(e.isTrusted);document.querySelector('#preview').textContent=e.target.value};
</script>""",
        encoding="utf-8",
    )
    return first.as_uri(), second.as_uri()


@pytest.fixture
def inspect_recording():
    """Decode every GIF frame: assert visible state order and real elapsed time."""
    from PIL import Image

    def inspect(result, expected_colors, minimum_duration=0):
        path = Path(result["path"])
        assert result["saved"] and path.stat().st_size == result["size_bytes"]
        assert result["size_bytes"] <= 10_000_000
        colors = []
        duration = 0
        with Image.open(path) as gif:
            assert gif.format == "GIF" and gif.n_frames == result["frames"]
            assert gif.size == (result["width"], result["height"])
            assert gif.width <= 1280 and gif.height <= 720
            for index in range(gif.n_frames):
                gif.seek(index)
                duration += gif.info.get("duration", 0)
                frame = gif.convert("RGB")
                # A resize/navigation can add letterboxing to the fixed canvas.
                # The page's dominant background identifies its visible state;
                # a corner pixel could be padding rather than page content.
                pixel = max(frame.getcolors(frame.width * frame.height))[1]
                colors.append(pixel)
                frame.save(path.with_name(f"frame-{index:04d}.png"))
        assert abs(duration / 1000 - result["duration_seconds"]) < 0.011
        assert duration / 1000 >= minimum_duration, (duration, minimum_duration)
        cursor = 0
        for color in expected_colors:
            while (
                cursor < len(colors)
                and max(abs(a - b) for a, b in zip(colors[cursor], color)) > 8
            ):
                cursor += 1
            assert cursor < len(colors), (color, colors)
            cursor += 1
        return colors

    return inspect


@pytest.fixture(params=[True, False], ids=["headless", "windowed"])
def startup_mode(request):
    if not request.param and sys.platform == "linux" and not os.environ.get("DISPLAY"):
        pytest.skip("Windowed Chrome requires the CI desktop")
    return request.param


@pytest.fixture(params=["True", "False", "new", "old"])
def cli_browser(request, cli):
    if (
        request.param == "False"
        and sys.platform == "linux"
        and not os.environ.get("DISPLAY")
    ):
        pytest.skip("Windowed Chrome needs DISPLAY on Linux")
    started = []

    def start():
        result = cli("browser_start", "--headless", request.param, "--silent-stderr")
        assert result["headless"] == {"True": True, "False": False}.get(
            request.param, request.param
        )
        started.append(result["port"])
        return result["port"]

    try:
        yield start
    finally:
        for port in started:
            cli("browser_stop", "--port", port)


@pytest.fixture
def click_page(tmp_path):
    """Visible state and trusted-event evidence, served from an isolated file."""
    path = tmp_path / "click.html"
    path.write_text(
        """<!doctype html><meta charset="utf-8">
<title>Click acceptance</title>
<style>body { font:24px sans-serif; margin:32px; background:#eef2f7 }
button { font:inherit; padding:20px; background:#fff } #result { margin-top:24px }</style>
<button id="action">Click once</button><div id="result">Waiting</div>
<script>
window.clicks=[];
document.getElementById('action').addEventListener('click', e=>{
  window.clicks.push({trusted:e.isTrusted, x:e.clientX, y:e.clientY});
  document.getElementById('result').textContent='Clicked '+window.clicks.length+' (trusted='+e.isTrusted+')';
});
</script>""",
        encoding="utf-8",
    )
    return path.as_uri()


async def _until(predicate, message, timeout=10):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.05)

    try:
        await asyncio.wait_for(poll(), timeout)
    except asyncio.TimeoutError:
        pytest.fail(message)


class _LiveExtension:
    def __init__(self, port, chrome_port, bridge):
        self.port = port
        self.chrome_port = chrome_port
        self.bridge = bridge

    async def call(self, function, tab_url=None, **kwargs):
        # Fresh acquisition each time, matching the CLI's per-call lifetime.
        browser = await BrowserClient.connect(
            "127.0.0.1",
            self.port,
            ws_url=f"ws://127.0.0.1:{self.port}/devtools/browser",
        )
        browser.transport = "extension"
        try:
            tab = await get_active_tab(browser, url_contains=tab_url)
            result = await function(tab, **kwargs)
            print(f"EXT {function.__name__}: {result}", flush=True)
            return result
        finally:
            await browser.close()

    async def restart_worker(self):
        # Control only this test's isolated Chrome. Identify our worker by its
        # bridge endpoint: machine policy may also load unrelated extensions.
        # Disconnect the inspection session before forcing worker termination.
        browser = await connect_browser(port=self.chrome_port)
        try:
            control = browser.tabs[0]
            worker = None
            for candidate in browser.targets:
                if candidate.type_ != "service_worker":
                    continue
                try:
                    value, error = await candidate._connection.send(
                        runtime.evaluate(
                            "typeof BRIDGE === 'string' ? BRIDGE : null",
                            return_by_value=True,
                        )
                    )
                    if error is None and value.value == f"ws://127.0.0.1:{self.port}":
                        worker = candidate.target
                        break
                finally:
                    await candidate._connection.disconnect()
            assert worker is not None, "test extension worker not found"
            print(f"EXT stopping worker {worker.url}", flush=True)
            old_connection = self.bridge.extension
            # Target.closeTarget is Chrome's documented extension-worker
            # termination path. Wait for the actual disconnect before waking it.
            assert await browser.connection.send(
                cdp_target.close_target(worker.target_id)
            )
            await _until(
                lambda: self.bridge.extension is not old_connection,
                "worker did not disconnect",
            )
            await control.send(service_worker.enable())
            await control.send(
                service_worker.start_worker(worker.url.rsplit("/", 1)[0] + "/"),
                _is_update=True,
            )
            await _until(
                lambda: self.bridge.extension is not None, "worker did not reconnect"
            )
            print("EXT worker stopped and restarted", flush=True)
        finally:
            await browser.close()


@pytest.fixture(params=["legacy", "asyncio"])
async def live_extension(request, tmp_path, monkeypatch):
    """Real bundled extension on both supported WS backends; no fake Chrome APIs.

    Set AI_DEV_BROWSER_TEST_EXTENSION_CHROME to Chrome for Testing / Chromium.
    The regular branded browser no longer supports --load-extension. CI provides
    the binary explicitly; this test never loads anything into a user's profile.
    """
    binary = os.environ.get("AI_DEV_BROWSER_TEST_EXTENSION_CHROME")
    if not binary:
        pytest.skip(
            "Set AI_DEV_BROWSER_TEST_EXTENSION_CHROME to run the real extension"
        )
    assert Path(binary).is_file(), binary
    bundle = extension_dir()
    bundle_env = (
        "AI_DEV_BROWSER_TEST_UNKNOWN_EXTENSION"
        if request.node.get_closest_marker("extension_unknown")
        else "AI_DEV_BROWSER_TEST_PREVIOUS_EXTENSION"
        if request.node.get_closest_marker("extension_previous")
        else None
    )
    if bundle_env:
        previous = os.environ.get(bundle_env)
        if not previous:
            pytest.skip(f"Set {bundle_env} to the released extension fixture")
        bundle = Path(previous)
    monkeypatch.setenv("AI_DEV_BROWSER_CHROME", binary)
    if request.param == "legacy":
        from websockets.legacy.server import serve
    else:
        from websockets.asyncio.server import serve

    bridge = _Bridge()
    server = await serve(
        bridge.handler,
        "127.0.0.1",
        0,
        start_serving=not bool(bundle_env),
        max_size=MAX_SIZE,
    )
    port = server.sockets[0].getsockname()[1]
    # Only the endpoint changes, isolating this test from a user's live bridge.
    copied_extension = tmp_path / "extension"
    shutil.copytree(bundle, copied_extension)
    background = copied_extension / "background.js"
    source = background.read_text(encoding="utf-8")
    assert source.count("127.0.0.1:9522") == 1
    background.write_text(
        source.replace("127.0.0.1:9522", f"127.0.0.1:{port}"), encoding="utf-8"
    )
    chrome = None
    try:
        natural_occlusion = bool(request.node.get_closest_marker("extension_occlusion"))
        legacy_window = {"--no-startup-window": None} if bundle_env else {}
        if request.node.get_closest_marker("extension_windowless"):
            from ai_dev_browser.core import browser as lifecycle

            create_page = lifecycle._create_startup_page

            async def after_extension_hello(number, guid, url, timeout):
                before = time.monotonic()

                async def hello():
                    while bridge.extension is None:
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(hello(), timeout)
                proof = {
                    "hello_received": True,
                    "extension_version": bridge.identity.get("extension_version"),
                    "owned_target_before_cdp_creation": bool(
                        bridge.identity.get("automation_target_id")
                    ),
                }
                (tmp_path / "windowless-startup-order.json").write_text(
                    json.dumps(proof, indent=2), encoding="utf-8"
                )
                assert proof["owned_target_before_cdp_creation"], proof
                return await create_page(
                    number, guid, url, max(0.0, timeout - (time.monotonic() - before))
                )

            monkeypatch.setattr(
                lifecycle, "_create_startup_page", after_extension_hello
            )
        chrome = await asyncio.to_thread(
            browser_start,
            headless=not bool(request.node.get_closest_marker("extension_native")),
            temp=True,
            silent_stderr=True,
            override_default_args={"--disable-extensions": None, **legacy_window},
            extra_args=[
                f"--load-extension={copied_extension}",
                f"--disable-extensions-except={copied_extension}",
                *(
                    [
                        "--host-resolver-rules=MAP *.test 127.0.0.1",
                        "--proxy-server=direct://",
                    ]
                    if request.node.get_closest_marker("extension_frames")
                    else []
                ),
                "--enable-logging=file",
                f"--log-file={tmp_path / 'extension-chrome.log'}",
                # The owned visual fixture runs beside the user's foreground
                # editor and Electron. Match Playwright's test-browser flag so
                # native window occlusion cannot suspend its active renderer.
                *(
                    []
                    if natural_occlusion
                    else ["--disable-backgrounding-occluded-windows"]
                ),
                *(
                    []
                    if sys.platform == "win32" and natural_occlusion
                    else ["--no-sandbox"]
                ),
                # Published old extensions require an existing host window.
                *(["about:blank"] if legacy_window else []),
            ],
        )
        (tmp_path / "chrome-startup-evidence.json").write_text(
            json.dumps({"backend": request.param, "result": chrome}, indent=2),
            encoding="utf-8",
        )
        assert "error" not in chrome, chrome
        if bundle_env:
            # Keep the published old extension unchanged and supply its required
            # host window before accepting its first bridge connection.
            await server.start_serving()
        # CDP readiness and the extension's first connection are different
        # startup barriers. Honor the same configured startup budget rather
        # than imposing an unrelated 10-second deadline on a cold profile.
        startup_budget = float(os.environ.get("AI_DEV_BROWSER_STARTUP_TIMEOUT", "45"))
        started = time.monotonic()
        try:
            await _until(
                lambda: bridge.extension is not None,
                "extension did not connect",
                timeout=startup_budget,
            )
        finally:
            evidence = {
                "backend": request.param,
                "bridgePort": port,
                "connected": bridge.extension is not None,
                "elapsedSeconds": time.monotonic() - started,
                "startupBudgetSeconds": startup_budget,
            }
            if bridge.extension is None:
                try:

                    def inspect_owned_chrome():
                        with urllib.request.urlopen(
                            f"http://127.0.0.1:{chrome['port']}/json/list", timeout=2
                        ) as response:
                            return [
                                {"type": item.get("type"), "url": item.get("url")}
                                for item in json.load(response)
                            ]

                    evidence["targets"] = await asyncio.to_thread(inspect_owned_chrome)
                except (OSError, ValueError) as error:
                    evidence["inspectionError"] = str(error)
                try:
                    from .live_extension_diagnostics import inspect_extension_worker

                    async with asyncio.timeout(2):
                        evidence["workers"] = await inspect_extension_worker(
                            chrome["port"], port
                        )
                except Exception as error:
                    evidence["workerInspectionError"] = str(error)
            (tmp_path / "extension-startup-evidence.json").write_text(
                json.dumps(evidence, indent=2), encoding="utf-8"
            )
            print(f"EXT startup: {evidence}", flush=True)
        extension = _LiveExtension(port, chrome["port"], bridge)
        extension.chrome_pid = chrome["pid"]
        # The extension creates its automation tab in the background. Visual
        # acceptance needs an actually visible renderer: hidden Chrome tabs
        # can stall captureScreenshot on Windows. Activate only our owned tab.
        state = (await extension.call(cdp_send, method="AiDevBrowser.debugState"))[
            "result"
        ]
        main_tab = state["mainTabId"]
        # browser_start owns one disposable CDP bootstrap target. Chrome may
        # report it as a child of the extension's main tab; close exactly that
        # target instead of leaving a second owned page in every test fixture.
        browser = await connect_browser(
            port=chrome["port"], session_id=chrome["session_id"]
        )
        try:
            assert await browser.connection.send(
                cdp_target.close_target(
                    cdp_target.TargetID(chrome["automation_target_id"])
                )
            )
        finally:
            await browser.close()
        while True:
            state = (await extension.call(cdp_send, method="AiDevBrowser.debugState"))[
                "result"
            ]
            assert state["mainTabId"] == main_tab, state
            if state["autoTabs"] == [main_tab] and main_tab in state["attached"]:
                break
            assert time.monotonic() - started < startup_budget, state
            await asyncio.sleep(0.05)
        (tmp_path / "bootstrap-cleanup-evidence.json").write_text(
            json.dumps(
                {
                    "bootstrap_closed": True,
                    "main_preserved": True,
                    "owned_tabs": len(state["autoTabs"]),
                }
            ),
            encoding="utf-8",
        )
        await extension.call(
            cdp_send,
            method="Target.activateTarget",
            params=json.dumps({"targetId": str(state["mainTabId"])}),
        )
        # Chrome acknowledges tab activation before its renderer receives the
        # visibility event. Wait for that event within the original startup
        # budget instead of asserting in the acknowledgement's next tick.
        while not natural_occlusion:
            visible = await extension.call(
                js_evaluate, expression="document.visibilityState"
            )
            if visible["result"] == "visible":
                break
            assert time.monotonic() - started < startup_budget, visible
            await asyncio.sleep(0.05)
        yield extension
    finally:
        from .live_cleanup import close_live_extension

        await close_live_extension(chrome, server, tmp_path)


@pytest.fixture(scope="session")
def monaco_assets(tmp_path_factory):
    from .editor_click_support import install_monaco

    return install_monaco(tmp_path_factory.mktemp("monaco-assets"))


@pytest.fixture
async def interaction_site(monaco_assets):
    from .editor_click_support import interaction_site as start_site

    async with start_site(monaco_assets) as url:
        yield url


@pytest.fixture
async def interaction_cdp():
    import sys
    from ai_dev_browser.core import browser_stop

    chrome = await asyncio.to_thread(
        browser_start,
        headless=True,
        temp=True,
        silent_stderr=True,
        extra_args=["--no-sandbox"] if sys.platform == "linux" else [],
    )
    assert "error" not in chrome, chrome
    browser = None
    try:
        browser = await connect_browser(
            port=chrome["port"], session_id=chrome["session_id"]
        )
        tab = await get_active_tab(browser)

        class Driver:
            async def call(self, function, **kwargs):
                return await function(tab, **kwargs)

        yield Driver()
    finally:
        if browser:
            await browser.close()
        stopped = await asyncio.to_thread(browser_stop, session_id=chrome["session_id"])
        assert stopped["stopped"], stopped
