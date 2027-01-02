# ai-dev-browser

A browser for AI to develop web automation — human-like automation that works seamlessly in a world designed for humans.

## What is this?

**ai-dev-browser is a browser that AI agents (Claude, GPT, etc.) use to see and interact with web pages** — similar to how [Claude in Chrome](https://claude.com/chrome) works, but headless-compatible and embeddable.

Ways to inspect and capture pages:

- **Accessibility tree** (`page_discover`): semantic element discovery with refs for clicking/typing
- **Screenshots** (`page_screenshot` + `mouse_click --screenshot`): visual coordinate-based interaction with automatic scaling
- **Interaction recordings** (`page_record_start` / `page_record_stop`): record a tab across CLI calls and save a shareable animated GIF
- **Embedded semantic workflows** ([SDK guide](docs/remote-views.md#semantic-recording-drafts-optional)): capture human actions, optionally checkpoint redacted events through the host's writer, review parameterized steps and a Skill draft, then replay under the host's current authorization on the same session. Install `ai-dev-browser[remote,record]`; the GIF tools keep their existing purpose.

```bash
# AI discovers elements
python -m ai_dev_browser.tools.page_discover

# AI clicks by ref (from accessibility tree)
python -m ai_dev_browser.tools.click_by_ref --ref "5#214"

# AI clicks by coordinates (from screenshot)
python -m ai_dev_browser.tools.mouse_click --x 105 --y 52 --screenshot screenshots/page.png
```

## Browser sessions

The authoritative mode guidance is in the core tool descriptions and actual
`browser_start --help` / `browser_connect --help`. Hosts can forward those
surfaces without maintaining their own browser strategy.

For a host-provided remote view of the same browser, use the optional
[page and X11 window adapters](docs/remote-views.md). The host supplies viewer
authentication, target selection, control ownership and any tunnel or relay.

| Intent | Tool | Resource effect |
|--------|------|-----------------|
| New isolated browser | `browser_start` | Creates an adb-owned CDP Chrome |
| Launch an already configured real profile | `browser_start --transport extension --user-data-dir <root>` | Starts the selected Chrome; preserves installed extensions and profile preferences |
| Attach to running Chrome | `browser_connect --transport cdp` or `extension` | Leaves the process running; extension uses its dedicated tab |
| Recover disconnected control | `browser_reconnect --session-id <id>` | Verifies the same browser, profile and original page; never replays input |
| Release control | `browser_disconnect --session-id <id>` | Preserves Chrome and tabs; extension releases every driver on its local bridge |
| Explicitly close / restart | `browser_stop` / `browser_restart --session-id <id>` | Affects every window/tab in the selected owned process |

Start/connect return `session_id`, actual transport, profile identity, process
ownership and capabilities. Pass that identity to subsequent page/input tools:

```bash
python -m ai_dev_browser.tools.browser_start --headless true
python -m ai_dev_browser.tools.page_goto --session-id <returned-id> --url https://example.com
python -m ai_dev_browser.tools.browser_disconnect --session-id <returned-id>
python -m ai_dev_browser.tools.browser_reconnect --session-id <returned-id>
```

Fresh CDP launches prepare a blank owned page before navigating once to the
requested URL, and return that exact page. If page
creation is uncertain, Chrome remains running; connect to the reported port and
inspect its pages before continuing.

For extension startup, first install and enable the bundled bridge in the chosen
Chrome profile. Select `--chrome-path`, `--user-data-dir`, `--profile-directory`
and `--headless` explicitly as needed. Startup adds neither a debugging port nor
a command-line extension loading flag. A busy profile returns `conflict`; a
missing/unsupported extension returns `unsupported` with setup instructions.
A handshake timeout leaves the launched Chrome running and reports its PID;
a later `browser_connect --transport extension` retains its observed ownership.
Connecting never changes an existing Chrome's headless mode.

For attached extension Chrome, physical PID/path/headless mode may be unknown;
`profile_id` and `session_id` still identify the actual extension profile and
Chrome run. Unknown process settings mean `can_close` / `can_restart` are false.
External stop/restart requires explicit caller authorization and verified
process/start settings; authorization alone cannot supply unknown settings.
A closed original page returns `target_closed`; a replaced browser returns
`session_changed`. Inspect current state before choosing another session or
repeating a side effect. `automation_target_id` is an opaque identity;
`targets[].index` is the index accepted by `tab_switch` / `tab_close`.

The generated [lifecycle journeys](tests/integration/test_browser_lifecycle.py)
run real CLI processes and verify authenticated server outcomes, preserved tabs,
worker recovery with OAuth children, process ownership, explicit restart and
headless/headful extension startup. The installed-profile Windows tests use
Chrome's real management UI and a separate desktop mouse actor:

```powershell
$env:AI_DEV_BROWSER_TEST_EXTENSION_CHROME = 'C:\path\to\chrome.exe'
uv run python -m pytest -v -s tests/integration/test_browser_lifecycle.py --basetemp scratch/lifecycle-acceptance
```

The paid [mode discovery runner](scripts/live_browser_lifecycle_steering.py)
uses inherited real Claude API credentials. It gives the model installed names,
first-line summaries and actual help, then executes its choices in real Chrome:

```powershell
uv run python scripts/live_browser_lifecycle_steering.py --scenario background --output scratch/lifecycle-model
# Existing-profile case requires an owned test profile with the bridge installed:
uv run python scripts/live_browser_lifecycle_steering.py --scenario existing --prepared-profile <test-root> --output scratch/lifecycle-profile-model
```

## Screenshot Coordinate Alignment

Screenshots are auto-scaled to fit LLM vision limits (default 1280px
long edge for Claude; configurable per model). Scaling metadata is
embedded in the PNG, so when a mouse tool accepts `--screenshot`,
coordinates you read off the image are auto-converted back to CSS
viewport space. See
`python -m ai_dev_browser.tools.page_screenshot --help` for the limits
and `--help` on any mouse tool for the coord passthrough.

## CLI = Python (SSOT)

Every tool is exposed two ways, same signature, from one core function
definition — CLI wrappers are auto-generated. Pick whichever is more
convenient:

- **CLI**: `python -m ai_dev_browser.tools.<name> [flags]`
- **Python**: `from ai_dev_browser.core import <name>`

For tests that wait while a real key is held, use
`async with hold_key(tab, "q"):` from `ai_dev_browser.core.keyboard`.
The same module exposes `key_down` and `key_up` for explicit phases on a
selected tab. Use `press_key` for a full press and release, including a single
printable US keyboard character or a named key. A dispatched key may start
asynchronous page work. Assert the application result separately.

To verify that an action removes a particular DOM node, capture the element
first and use `async with element.retain() as original:`. Within the scope,
`await original.is_connected()` reports whether that exact node is still in
a document. A destroyed JavaScript context or lost connection raises
`RetainedElementError` with an `error_code` that describes the condition.

For browser tests, `async with browser.isolated_tab(url) as tab:` creates a
disposable Chrome context with its own cookies and storage. Wait for the
initial document or application state after entering the scope. The
`core.observation` helpers run a supplied action once and return the matched
response or new tab. Use `expect_navigation_response` to assert the main
document's HTTP status after a navigation or reload. Use
`core.interception.pause_request` to hold one original request during a test
and continue it unchanged. These are Python SDK helpers.

Use `core.interaction.click_once` for a trusted click on a stable element.
The helper checks the same node again after hover. `touch_once` requires
the original element and the exact start point in CSS viewport coordinates.
Check the application's response after either input. Use
`async with offline(tab):` from `core.network_state` to emulate offline
network and restore it on exit. The scope reapplies Chrome's native
navigator state after document replacement and before SDK evaluation.
Use separate isolated contexts for independently networked pages. Chrome's
navigator state is renderer-wide, and a new renderer's first inline script
can still see the default state during the transition.

Use `core.electron_testing.launch_electron_test` to start an isolated local
Electron test child and bind its renderer tabs to their exact native windows.
The helper reads native focus, theme, and background and supports normal
window close. Call `seal_main()` before signing in through the renderer.
On Windows, a window bound before sealing still supports native visibility,
focus, and close through its verified handle.

Run each independent Windows headless Chrome or Edge test group under its
dedicated Windows account. Use the SID provided for that account.

```powershell
$testPython = python -c 'import sys; print(sys.executable)'
& $testPython -m ai_dev_browser.windows_tests --test-sid $testAccountSid -- $testPython -m pytest path/to/test_file.py
```

Use the absolute Python path for the child command so it uses the test environment.

The entry creates a fresh group directory for browser profiles and SDK state.
It merges existing Chrome feature switches with the startup workaround and
allows up to three starts per account over any rolling ten minutes, including
failed starts. A limit error reports when to retry. It checks the local account's
failed-password count before the command, before each SDK browser start, about
once per second while the command runs, and at exit. An observed increase blocks
further SDK starts in the group even if the count later resets, and fails an
otherwise successful group. A failing test command retains its exit code.
The account counter is a snapshot. Use Windows security events to audit failures
that clear between samples.
The entry reports a profile cleanup failure separately with the leftover path.

For a standalone headless Chrome or Edge test on the dedicated account, merge
these features into the existing `--disable-features` switch and apply the same
account-level startup budget.

```text
--disable-features=AutofillAiWalletPrivatePasses,AutofillAmbientAutofill
```

Run headed tests and Electron separately on an interactive test desktop.

CLI wrappers and their Python tools share one function signature. See
[cli-steering-engineering](https://github.com/sudoprivacy/cli-steering-engineering) for the
underlying decorator.

Tools cover: navigation, element interaction, mouse, tabs, screenshots, recordings,
cookies, storage, window management, dialogs, downloads, and raw CDP.
To see the current list (count and names change — this README
deliberately doesn't pin them):

```bash
ls ai_dev_browser/tools/
```

**One file per CLI command, by design.** Each CLI command gets its own
`tools/<name>.py` (e.g. `tools/click_by_text.py`, `tools/click_by_xpath.py`).
Our invocation is `python -m ai_dev_browser.tools.<name>` — one file
1:1 maps to one CLI path with no extra subcommand layer. The
`<verb>_by_<spec>` family (`click_by_text`, `click_by_ref`, `click_by_html_id`,
`click_by_xpath`) clusters alphabetically under `ls`, so domain navigation is
preserved without grouping into a single file. Auto-generation reinforces
the pattern: `tools/_generate.py` produces exactly one wrapper per
core function in `__all__`, no manual subcommand routing.

### Tool Naming Convention

Two patterns, consistent across the entire toolkit (CLI file names,
Python exports, and docstring titles all match):

**1. Domain-scoped operations: `<domain>_<verb>`**

The noun comes first. Operations that act on a "thing" (browser
lifecycle, page state, cookie store, tabs, storage, mouse, etc.) all
sort together in `ls tools/` and tab completion:

| Domain      | Examples                                            |
|-------------|-----------------------------------------------------|
| `browser_*` | `browser_start`, `browser_stop`, `browser_list`     |
| `page_*`    | `page_goto`, `page_reload`, `page_screenshot`, `page_record_start`, `page_record_stop`, `page_discover`, `page_scroll`, `page_wait_ready`, `page_wait_url`, `page_wait_element`, `page_info`, `page_html`, `page_emulate_focus` |
| `tab_*`     | `tab_new`, `tab_close`, `tab_list`, `tab_switch`    |
| `cookies_*` | `cookies_extract_live`, `cookies_extract_offline`, `cookies_import`, `cookies_save`, `cookies_load` |
| `storage_*` | `storage_get`, `storage_set`                        |
| `mouse_*`   | `mouse_click`, `mouse_move`, `mouse_drag`           |
| `dialog_*`  | `dialog_respond`                                    |
| `window_*`  | `window_set`                                        |
| `cdp_*`     | `cdp_send`                                          |

**2. Element-targeting operations: `<verb>_by_<spec>`**

The verb comes first; the spec is how you identify the element. LLM
mental model: "I have an X, I want to do Y → look for `Y_by_X`."

| Spec        | Source                                        | Example             |
|-------------|-----------------------------------------------|---------------------|
| `_by_ref`   | ref returned by `page_discover` (AX tree)     | `click_by_ref`      |
| `_by_text`  | visible text content                          | `click_by_text`     |
| `_by_html_id` | `id="..."` HTML attribute (cross-frame)     | `click_by_html_id`  |
| `_by_xpath` | XPath expression (`document.evaluate`)        | `click_by_xpath`    |

Verbs currently in use: `click`, `type`, `focus`, `hover`, `drag`,
`highlight`, `html` (read), `screenshot`, `select`, `upload`, `find`.

`page_discover` is the broad catalog (pattern 1, domain-scoped);
`find_by_*` is single-element targeted lookup (pattern 2,
element-targeting). Pick `find_by_*` when you know the id / xpath /
unique text; pick `page_discover` when you don't yet.

Outliers (by design, not oversight): `download` (standalone verb, no
domain fits), `js_evaluate` (last-resort escape hatch), `login_interactive`
(explicit marker that this flavor needs human input, unlike scripted
login flows you'd build on `page_goto` + `type_by_text`).

### Docstring First-Line Convention

Every tool's docstring **first sentence is a decision signal, not a
description**. Two halves, always in this order:

1. **Input (when to pick me)** — the condition that makes *this* tool the
   right choice. "Use when: you know the html id…", "Use when: no
   specific tool fits — last resort…"
2. **Output (what the return unlocks)** — what the caller does with the
   return value. "Returns `{found, tag, …}` you branch on — pair with
   `click_by_html_id` to act."

Why: LLMs ranking tools glance at the first line only. A pure
description (`"Click an element located by html id, …"`) reads the same
as a lower-level alternative and gives no priority signal. A decision
signal (`"Use when: you already know the html id. Prefer over
click_by_ref when possible."`) tells the LLM when to pick this tool
*and* what to do next. Measured effect on real LLM traces: the
intended tool goes from near-zero uptake to the obvious first choice
for its scenario.

When you add a new tool, write the first line in this shape before
touching anything else. Everything after it (Args / Returns / Example)
can stay conventional.

## Quick Start

```bash
pip install ai-dev-browser
# or upgrade an existing installation
pip install --upgrade ai-dev-browser
# or with uv
uv add ai-dev-browser
```

Want the unreleased `master` or a specific commit?

```bash
pip install "ai-dev-browser @ git+https://github.com/sudoprivacy/ai-dev-browser.git@master"
```

### Discover tools

Core docstrings supply CLI help, including parameter types, defaults and
usage guidance. Start with the file listing and read the relevant tool's help:

```bash
# What tools exist
ls ai_dev_browser/tools/

# How to use any one of them (docstring first line is a decision
# signal: "Use when: … Returns {…} so you can …")
python -m ai_dev_browser.tools.page_discover --help
python -m ai_dev_browser.tools.click_by_text --help
python -m ai_dev_browser.tools.browser_start --help

# Share a GIF demo or before/after recording of a workflow
python -m ai_dev_browser.tools.page_record_start --help
python -m ai_dev_browser.tools.page_record_stop --help
```

For runnable end-to-end workflows, the integration tests in
[`tests/integration/`](tests/integration/) are the canonical
reference — they always match the current API because CI runs them on
every commit. Start with
[`test_locator_workflows.py`](tests/integration/test_locator_workflows.py)
for common `page_goto` → `click_by_*` / `find_by_*` → `page_screenshot`
patterns.

### Live browser acceptance

The CLI and real extension regression workflows in
[`test_cli_extension_workflows.py`](tests/integration/test_cli_extension_workflows.py)
run in CI. Public-site acceptance is also available in
[`test_public_web_workflows.py`](tests/integration/test_public_web_workflows.py):
search Wikipedia through CLI subprocesses, then drive its language menu through
the real extension and continue after restarting the extension worker.

To run public-site acceptance locally (PowerShell):

```powershell
uv sync --extra dev
$env:AI_DEV_BROWSER_LIVE_WEB = '1'
$env:AI_DEV_BROWSER_TEST_EXTENSION_CHROME = 'C:\path\to\chrome-for-testing\chrome.exe'
uv run python -m pytest -v -s tests/integration/test_public_web_workflows.py --basetemp scratch/public-web-acceptance
```

Use a Chrome for Testing or Chromium executable that supports loading unpacked
extensions. The tests launch temporary browser profiles and close them afterward.
No login or API key is needed. Public-site tests are opt-in because they depend
on internet access and Wikipedia's current UI; once enabled, failures are reported
normally. Screenshots and `evidence.json` files stay under the selected
`--basetemp` directory for review (pytest clears that directory on each run).

Both workflow files are generated from the adjacent `scenarios_*.json` sources
using `integration-test-generator`; edit the scenarios and regenerate the tests.

### Record an interaction

```bash
python -m ai_dev_browser.tools.page_record_start --port 9222 --fps 10 --out output/before.gif
# Continue with page_discover, click_by_ref, type_by_ref, page_goto, etc.
python -m ai_dev_browser.tools.page_record_stop
```

Start returns a `recording_id` after the first frame arrives. Stop without an ID
selects the single unfinished recording started in the current working directory.
For concurrent recordings or a different directory, use
`page_record_stop --recording-id <id>`. Stop works even if the browser has closed:
an interrupted recording returns an error instead of a partial success.

The recorder runs in a detached process, so CLI exit and Python client disconnect
do not stop capture. The Python API uses the same names and arguments:
`await page_record_start(tab, out="before.gif")`, then
`await page_record_stop(recording_id)`. Use `--transport extension` on **start**
to record through the real extension. Keep that tab visible; switching tabs does
not switch the recording. After upgrading an already running bridge, restart it
with `browser_disconnect` / `browser_connect --transport extension` and reload
the extension to pick up concurrent event delivery and detach reporting.

Demo is enabled by default: a visible cursor follows adb input, a short trail
shows movement, pressing a button changes the cursor, and releasing it draws
a fading click ring. Existing mouse/click/type/drag core functions perform the
actual actions with readable timing. Cursor position persists across CLI calls
and navigation. The recorder holds the viewport between calls and follows
`window_set`; resizing fits subsequent frames into the initial GIF canvas.
Graphics are composited into the GIF; page screenshots and the page DOM remain
ordinary browser output. These cues represent acknowledged adb input; page JS
and native OS input are outside that scope. To record page-only output with
ordinary input timing, pass `page_record_start --no-demo` (Python: `demo=False`).
Explicit `mouse_click --no-move` still skips positioning, and a failed optional
positioning move still lets the actual click proceed.

Output is a looping GIF of the viewport, scaled to fit 1280×720, without audio.
No ffmpeg installation is needed. Idle time is preserved;
`--fps` caps frame sampling (1–30, default 10). GIF uses a 256-color palette per
frame. The safety limit is 300 seconds (`--max-duration`, 1–600) and 10 MB:
stop before the limit to save. Closing the tab, losing the extension, failing an
ACK, exceeding a limit, or failing a file write invalidates the recording.
Only successful stop publishes the final path; existing files are never replaced.
Successful output includes frame count, duration, dimensions, file size and `demo`.
Changed regions are encoded independently to keep cursor animation small.
The file cap fits Feishu's [documented GIF preview limit](https://www.feishu.cn/hc/en-US/articles/360049067549-size-and-format-requirements-for-uploading-or-previewing-files).
For busy pages that exceed it, lower `--fps` or record a shorter interaction.

Recording state and diagnostic logs live in `~/.ai-dev-browser/recordings`
(`AI_DEV_BROWSER_RECORDING_DIR` overrides this). The output directory honors
`AI_DEV_BROWSER_OUTPUT_DIR`. A killed process may leave a hidden `.partial`
file, which is not a completed recording.

The generated [recording workflows](tests/integration/test_recording_workflows.py)
exercise real CLI processes and the real extension, decode every GIF frame, and
check the visible states in order, elapsed time, and interrupted recordings.
They run in CI. To run locally and retain GIFs and decoded frames:

```powershell
$env:AI_DEV_BROWSER_TEST_EXTENSION_CHROME = 'C:\path\to\chrome-for-testing\chrome.exe'
uv run python -m pytest -v -s tests/integration/test_recording_workflows.py --basetemp scratch/recording-acceptance
```

Edit `tests/integration/scenarios_recording.json` and regenerate with
`integration-test-generator` when changing these scenarios.

The [demo workflows](tests/integration/test_recording_demo.py) also verify trusted
input, cursor continuity between separate CLI processes, readable typing,
dragging, resizing, navigation, GIF pixels, page-only capture and recording scope.
They run on all three CI platforms and on the real bundled extension.
Run them locally with the same Chrome for Testing environment variable:

```powershell
uv run python -m pytest -v -s tests/integration/test_recording_demo.py --basetemp scratch/demo-acceptance
```

Their source is `tests/integration/scenarios_recording_demo.json`; regenerate with
the same `integration-test-generator`. The paid [live steering test](scripts/live_recording_steering.py)
uses an authenticated Claude CLI and a real browser. It tests tool discovery,
default demo recording, output-conflict recovery and completion from the saved
result. It runs locally with real provider credentials before changes are committed:

```powershell
uv run python scripts/live_recording_steering.py --output scratch/demo-model-acceptance
```

The runner saves model choices and GIF evidence, excludes credentials from its
report, and fails if the model cannot finish. The [acceptance record](tests/integration/recording_demo_acceptance.json)
summarizes the CLI steering audit and the live checks performed for this feature.

## Human-like Behavior

CDP-dispatched events produce `isTrusted=true`. Outside demo recordings, optional human-like timing features are off by default:

```python
from ai_dev_browser.core import human

human.configure(
    use_gaussian_path=True,    # Bezier mouse curves (+50ms)
    click_hold_enabled=True,   # Hold before release (+45ms)
    type_humanize=True,        # Typing delays (+35ms/char)
)
```

Default: click offset randomization (free, always on). Everything else is opt-in for speed.

## Architecture

- **CDP WebSocket transport** (`_transport.py`): direct Chrome DevTools Protocol, no browser automation framework dependency
- **Auto-reconnect**: tab WebSocket reconnection with target re-discovery (handles Electron SPA navigation)
- **Connection reuse**: same `host:port` shares one `BrowserClient` instance across calls
- **CDP module**: generated from [Google's official CDP spec](https://github.com/ChromeDevTools/devtools-protocol) via [cdp-python](https://github.com/sudoprivacy/cdp-python)

## Environment Variables

| Variable | Purpose |
|----------|---------|
| `AI_DEV_BROWSER_SESSION_ID` | Pin later CLI page/input calls to the session returned by start/connect. Explicit `--session-id` wins. |
| `AI_DEV_BROWSER_PORT` | Default CDP port (skips auto-detection) |
| `AI_DEV_BROWSER_HEADLESS` | Default headless mode (`1`/`true`) |
| `AI_DEV_BROWSER_REDIRECT` | Block direct CLI, print redirect message |
| `AI_DEV_BROWSER_OUTPUT_DIR` | Default directory for screenshots and recordings (overrides `./output/`). Consumers like sudowork can set a persistent output path. |
| `AI_DEV_BROWSER_RECORDING_DIR` | Recording state and worker logs (default `~/.ai-dev-browser/recordings`). |

## Releases

Published versions are available on [PyPI](https://pypi.org/project/ai-dev-browser/)
and [GitHub Releases](https://github.com/sudoprivacy/ai-dev-browser/releases).
Each GitHub release includes the same wheel and source distribution sent to PyPI,
the bundled Chrome extension as an unpackable ZIP, and `SHA256SUMS`.
For extension mode, extract the ZIP and load its directory in `chrome://extensions`.
After upgrading, ordinarily reload the extension in the intended Chrome profile,
then reconnect with `browser_connect --transport extension`.
`browser_connect` reports the actual loaded `extension_version`, the
`bundled_extension_version`, and whether they match. Updating Python alone does
not reload Chrome's extension. Reload can reset control; inspect the session and
its owned page before resuming input.
`extension_warning` is non-null when the loaded version is unknown or differs
from the bundle. Follow its steps before input. In extension mode,
`connected=true` requires the dedicated automation page to exist;
`bridge_connected` reports bridge liveness and `page_available` reports that page.
Version matching and actual page visibility are separate checks.

If `auth_failed` reports `details.state=revoked`, reconnect cannot restore
debugger consent. The stored `reason` and `time` (Unix milliseconds, null when
unknown) describe a historical event; they do not establish cancellation of
the current request. Ask the human to click **AI Dev Browser** in Chrome's
Extensions menu/toolbar in the intended profile. With extension 0.4.7 or newer,
this authorizes a fresh visible blank page and a new session; previous pages
stay open and revoked targets stay revoked. Then call
`browser_connect --transport extension` and use its new `session_id`.
The default Chrome shortcut is Ctrl+Shift+Y (Command+Shift+Y on macOS), when
available; it can be configured at `chrome://extensions/shortcuts`.
Clicking the action during a healthy session reveals the existing page.

For a hidden extension page, `window_set --state normal --focus` requests real
window restoration and reports observed `visibility`, `focused`, and
`input_ready`. A focused window may still be occluded. Keep it genuinely visible
before input; focus emulation does not resolve a hidden-page refusal. See the
[live window investigation](docs/BR-real-profile-hidden-input-resolution.md).

Maintainers: run live browser acceptance and wait for CI on the release commit.
Create an annotated `vX.Y.Z` tag with `git tag -a --cleanup=verbatim` and use the
release notes as its message (`-F release-notes.txt`), then push that tag.
`--cleanup=verbatim` preserves Markdown headings and shell comments in the notes.
The [publish workflow](.github/workflows/publish.yml) derives the Python
version from the tag, builds and validates both distributions, publishes to PyPI,
and creates the GitHub Release with the matching assets and tag notes. Verify a
fresh PyPI installation with the live recording workflow before closing a release.

For paid LLM steering acceptance, run
`python scripts/live_recording_steering.py --scenario cold --output scratch/recording-cold`.
It uses the Claude CLI with real API credentials from its configured provider or
`ANTHROPIC_API_KEY` (and optional `ANTHROPIC_BASE_URL` / `ANTHROPIC_MODEL`). The model
gets only the installed tool names and natural tasks, with actual CLI help available
on request. Both default demo and page-only recording must produce real GIFs and
trusted browser input. Reports retain model choices, CLI results and decoded GIF
evidence. The existing `--scenario recovery` checks an actual output-file conflict.

## License

AGPL-3.0
