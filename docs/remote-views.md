# Shared remote browser views

`ai-dev-browser[remote]` provides view adapters for an **existing** browser.
Applications retain their authentication, browser/target selection, billing,
invitation and website policies. The optional `aiohttp` dependency is not needed
for ordinary browser automation or the X11 adapter.

## Page view

```python
from ai_dev_browser.remote.cdp import CDP
from ai_dev_browser.remote.page import PageView

# The host resolves and authorizes this page's socket before connecting.
page = CDP(await http.ws_connect(authorized_page_websocket))
view = PageView()
pixels = await view.capture(page)
await view.input(page, {"kind": "click", "x": 120, "y": 44}, width=480, height=850)
await page.close()  # Disconnect the transport; preserve Chrome and its profile.
```

The host must serialize screenshot/input operations, validate the selected
target, authenticate each controller and enforce control ownership. The adapter
does not launch browsers, select tabs, retry input, authenticate users or grant a
control lease. A new transport can reconnect to the same live browser without
replaying a submission. Native JavaScript dialogs retain the last pixels and
accept explicit dialog input; the host passes the current dialog state.

Input supports viewport clicks, bounded wheel movement, Unicode text insertion,
navigation keys and explicit dialog responses. A click first moves the cursor,
then presses/releases once: real headful Chrome can retain a previous hit-test
location across navigation without that movement. This is verified by the live
headful reload workflow.

`remote/page_view.js` exports `PageSurface`, an ES module for scaled image
display, pointer/keyboard forwarding and mobile scroll gestures. Serve the
packaged asset through the application's own endpoint:

```python
from importlib.resources import files
javascript = files("ai_dev_browser.remote").joinpath("page_view.js").read_text()
```

```javascript
import { PageSurface } from '/authorized-host/page-view.js';
const surface = new PageSurface(imageElement, sendAuthorizedInput);
surface.frame({ data: jpegBase64, width: 480, height: 850 });
surface.dispose();
```

The application supplies accessible controls for Unicode/IME text insertion,
dialogs and supported keys. `PageSurface` is a rendering/input adapter, not a
complete tab bar, toolbar, WebSocket authorization protocol or React panel.
Hosts whose worker advertises `capabilities.dragInput` can opt into mouse/pen
selection with `new PageSurface(imageElement, sendAuthorizedInput, {drag: true})`.
When `capabilities.liveDragSurfaces` includes `"page"`, also pass
`{liveDrag: true, viewerId}` using that attached page viewer's ID. The checked
input callback must return the API acknowledgement promise. Page gestures use
the same bounded, sequenced `drag-stream` packets and input barrier as window
gestures. Pixels remain observable while the button is held; closing the viewer
releases the button and fences stale coordinates without returning control to AI.
Headless CDP and managed extension browsers need no X11/VNC service for this.
Older workers without the surface capability keep the bounded `drag` fallback;
the legacy `liveDragInput` flag alone does not advertise page streaming.
Touch gestures scroll by default. A host can offer an explicit "Select text or
drag" gesture mode with `{drag: true, touchDrag: true}`. A cancelled touch sends
no partial drag; switching away from a surface must dispose it before accepting
another gesture. The existing host lease and epoch checks still apply. This is
an input mode, not an ownership transfer or permission to resume AI. The real
Chrome touch-emulation journey scrolls out and back in the default mode, then
selects the exact phrase in drag mode through a separate scaled viewer. It also
checks cancellation before a completed gesture. Physical iOS/Android acceptance
remains a separate device requirement.

A drag carries at most 64 viewport points in
one bounded `input` operation; it is sent on pointer release, so this is not a
continuous drag stream. The host's existing input barrier drains the gesture
before changing control or targets. The adapter never retries it.

### Live dragging in a streamed window

For a window using independently streamed pixels, a worker advertising
`capabilities.liveDragInput` supports acknowledged motion before pointer release.
Opt in explicitly with `{drag: true, liveDrag: true, viewerId}` on `InputSurface`.
The viewer ID must be the same ID attached to that window. Its send callback
must return a promise that resolves only after the checked input API succeeds
and rejects on failure. Hosts retain their normal input error reporting.
Keep the legacy bounded gesture for JPEG views: their frame capture shares the
input barrier and cannot display intermediate motion during a live press.

The mapper coalesces unsent positions and waits for each acknowledgement. It
sends one `drag-stream` gesture ID with increasing `sequence` values and
`begin`, `move`, `end` or `cancel` phases through the normal window input API.
Each packet includes the attached `viewerId` and current control/target epochs.
The worker binds the entire gesture to that controller, viewer and target,
keeping one input operation locked from the native press through release.
Status reads use its last observed target while pressed; they do not refresh
or select another target between packets. Pixel transport remains read-only.

Stream disconnection, detach, surface changes and cancellation release the native button. An abandoned gesture is
released after five seconds without a packet, with a thirty-second total
gesture limit. These are input cleanup bounds: they never return control to AI
or change the human owner. A failed release puts control in an error state and
advances the epoch to fence queued coordinates. Input is never replayed after a
failed packet. Cancelled and abandoned gestures advance the epoch to reject
queued coordinates. Switching input modes or resizing a surface cancels its gesture.
Mouse and touch-drag modes use the same protocol; default touch scrolling stays
unchanged. Physical phone and consumer application acceptance remain separate.

Workers advertising `selectionRead` accept the human-only input
`{kind: 'input', input: {kind: 'copy-selection'}, controlEpoch, targetEpoch}`.
It uses the existing authenticated input gateway and barrier. Its `selection` result contains
`{text, isAvailable}` from the selected page, including focused text inputs.
Password fields, cross-origin focused frames and selections longer than 8192
UTF-16 code units return unavailable. Reading does not access an OS clipboard.
An application can copy this result to the local clipboard from an explicit
user gesture, with the normal browser permission/error handling. Do not silently
read local clipboard content or resume the agent as a consequence of copying.

`input: {kind: 'paste', text}` inserts up to 8192 characters, including newlines,
tabs and Unicode, into the current target. Other control characters are refused.
The X11 adapter uses its isolated display's clipboard; the page adapter uses
trusted CDP input. Both retain the same lease and reject stale queued input.
Applications provide their own accessible paste/IME control and may wire native
clipboard shortcuts to these operations after checking the capability flags.

The adapter still uses JPEG snapshots. Continuous streaming, native clipboard
permission UX and application-specific review targets require integration.
The control primitive below
supports session-wide arbitration; hosts still wire its epochs into frames,
tool execution and viewer input.

## AI and human control

The agent communicates why human input is needed through its native question,
options or normal conversation. The host's existing authenticated interrupt
and continuation actions perform the actual ownership transition. A native answer is only
communication unless the host explicitly routes it to that authenticated action
and waits for the tool barrier. Do not require separate browser business handoff
buttons or build an additional question UI into the
remote display adapter. Credentials are entered in the same browser by the
human, not sent through agent chat. The public MCP tool catalog and normal CLI
mode help include this guidance; execution barriers remain a host contract.

`remote.control.BrowserControl` serializes operations across every agent and
viewer attached to one browser. Hosts supply authenticated actor identities,
isolate the raw browser endpoint and share one instance across all targets.

```python
from ai_dev_browser.remote.control import BrowserControl, SharedViewer

control = BrowserControl()
await control.run("ai", control.epoch, control.target_epoch, browser_operation)
human_state = await control.take(authenticated_controller_id)
# take() blocks new AI writes immediately and drains the current operation.
await control.run(authenticated_controller_id, control.epoch,
                  control.target_epoch, trusted_human_input)
state, fresh_page = await control.give_back(authenticated_controller_id,
                                          fresh_observation)
```

After a transfer or target change, operations carrying an old epoch are
rejected, including those already queued behind another operation. Arbitrary
JavaScript evaluation must not be marked as an observation. The host permits
only an exact read-only allowlist. An interrupted takeover keeps execution
stopped; a failed or canceled return observation retains human control.
Viewer disconnect never calls `give_back`. A different viewer does not replace
the controller without an explicit authorized transfer.

For an `input` action a trusted host may supply an additional async
`before_input_dispatch` assertion to `BrowserSession.action`. It runs once per
pending page command, including focus, movement and press. Use it for checks
such as confirming the signed-in account. Keep the original invocation and
lease checks in `before_effect`. They also run during preparation and again
after the dispatch assertion, before the final target and socket checks.
Both assertions return `None` or raise. Cleanup of an already sent press
still runs if a later check fails. Other actions reject the input-only hook.

Same-tab `BrowserSession.action` navigation (`navigate`, `reload`, `back`,
`forward`) also advances `targetEpoch` inside the original operation barrier.
Queued input and cached frames carrying the old version refuse. The same native
tab, page connection and human control lease are retained. Before changing a
document, retire any original host input receipt with `cleanup_input` and its
original journal custody; a receipt for the previous context grants no new input.

Navigation returns `{navigationRequested: true, targetEpoch}`. Use the returned
version and a fresh frame before sending input; a version is not proof that a
remote write committed. Back/forward with no destination returns
`{navigationRequested: false, targetEpoch}` without sending navigation or
advancing the version. Invalid URLs and pre-effect permission refusals leave the
version unchanged. A submitted error, lost acknowledgement or canceled caller
can still advance it: inspect current state and the original operation rather
than automatically resending. A `Page.navigate` response with `errorText`
raises `browser_navigation_failed` instead of acknowledging success. Top-page
agent navigation commands share this boundary and preserve their CDP result.

Worker status remains available while a browser starts, stops or is rebound.
During that transition it reports `pausing`, retains the human control lease,
and disables page/window input until the operation finishes. Status never
queries a retiring browser driver or reconnects it automatically.

For an explicit host start, require returned
`session.capabilities.managedStartWithEpochs` to be exactly `true`, then send
`start` with both original `controlEpoch` and `targetEpoch`, an explicit
`isHeadless`, and the host-selected transport. The capability and admission
share one idle-allocation predicate: no live session/browser, pending launch or
personal reference, no unconfirmed/error transition and no other human owner.
The original lifecycle lock fences the supplied pair before taking control or
starting Chrome. A stale pair refuses `stale_browser_operation`; a partial or
malformed pair refuses `invalid_browser_epoch`; a current but non-idle allocation
refuses `browser_managed_start_unavailable`. Observe the original allocation
and complete its original stop/disconnect or uncertainty recovery before a new
explicit start intent. Do not mint versions, repeat a possibly sent launch or
substitute another profile. Host calls omitting both fields and AI callers keep
their existing behavior. Versions and capability metadata confer no authority;
the original current host assertion and agent execution barrier still apply.
For an environment selector closing its managed browser, require
`session.capabilities.managedCloseForSwitch` to be exactly `true` and send
`kind: "close-managed-for-switch"` with the original `controlEpoch` and
`targetEpoch` to the same bound, host-authenticated `/invoke`. Authorize this
exact action separately; permission for ordinary `stop` does not grant it.
The capability states protocol support, not current permission or readiness.
If it is absent, leave the environment unchanged; do not fall back to `stop`.

This atomic action checks the current recording while the original operation
lock is held. Active/pending saves refuse `browser_recording_pending`; an
unconfirmed write refuses `browser_recording_write_unconfirmed`. Complete the
original `record-stop` or its authorized read confirmation using the same
recording ID, then explicitly request the switch again with current epochs.
Active or resolving replay, including one admitted while the request waited,
refuses `browser_replay_in_progress` without cancelling or resubmitting it.
Wait for the same original operation or deliberately authorize its cancellation.
A held drag refuses `browser_drag_in_progress` and keeps its native press.
Successful close returns the actual stopped session and advanced epochs.
If acknowledgement is lost, observe that original session before another
lifecycle request. The user's explicit ordinary `stop` retains its existing
recording interruption, replay drain and browser cleanup semantics.

Host actions use `/invoke`. Raw CDP `command` belongs to `/agent` after the
normal explicit human return; take control again before later human actions.

The operation lock covers complete atomic input sequences, including releasing
pressed input. A host with unrestricted agent shell access must also pause and
drain those agents; the Python operation gate alone cannot stop a shell from
calling Chrome directly. Real agent/runtime acceptance remains a consumer test.

`SharedViewer(create_view, close_view)` shares one lazy adapter across viewer
identities. `attach(id)` creates it only on first use; `detach(id)` closes it
after the last viewer leaves. Its callbacks own display resources, not Chrome
or profile storage. Headless sessions run no X display/VNC services. A headful
session can acquire `VncView` only when its window viewer is requested. A frame
producer can follow the same lifetime so idle automation performs no encoding.

## A shared browser session

### Optional existing personal Chrome attachment

Local application hosts can opt into explicit attachment with the worker's
`--existing-extension-root <host-owned-directory>`. All conversations in that
host must use the same directory so an OS file lease prevents two workers from
claiming the same extension profile. Cloud workers omit this setting; neither
an agent nor an untrusted request can enable it or supply a profile path.

The authenticated host first invokes `inspect-existing-extension`. It returns
the currently connected extension's opaque `sessionId` and `profileId`, plus
normal installation guidance. Show this identity to the user and request
explicit selection. When the returned `session.capabilities.existingExtensionEpochCheck` is
exactly `true`, invoke `connect-existing-extension` with those exact two fields
and the original `controlEpoch` / `targetEpoch` from the same session state,
after the application's agent execution barrier has acknowledged human control.
Supplying either epoch requires both non-negative integer fields (booleans and
strings are refused). Worker checks them again under its lifecycle lock before
changing control or contacting the extension, and retains the new attach scope
across the last current-authorization wait before extension connection. Stale
pairs return `stale_browser_operation`; partial or malformed pairs return
`invalid_browser_epoch`. Read current state and ask for explicit selection again
before issuing a new intent; do not automatically replay a refused attach.
Calls omitting both fields retain their existing behavior. Hosts requiring this
fence must check the exact capability before offering personal attachment.
A changed Chrome/profile is rejected without choosing another
browser or launching a replacement. The ordinary extension continues to expose
only its dedicated automation tab and descendants.

The connected session uses the same control, page view and browser tools as
managed Chrome. Personal Chrome's launch mode may be unknown and is reported as
`isHeadless: null`; it is never invented or changed. `lifecycle` and
`fileTransfer` are false: attachment does not reconfigure the user's downloads,
restart Chrome or close it. To finish, the human host invokes
`disconnect-existing-extension` with current control/target epochs. It releases
the connection and shared profile lease, leaving Chrome, page state and login
cookies intact. Disconnect does not silently return control to AI. Application
shutdown also releases only the attached connection. A restored worker requires
explicit reconnection to the same personal identity or explicit disconnection.
If a worker crashed under an AI lease, the restored authenticated host can
explicitly disconnect the stopped reference using current epochs after its
agent barrier. This acquires human control without launching or switching
Chrome. Stale epochs and a different retained human controller are rejected.

Finish semantic recording before explicitly disconnecting personal Chrome.
`browser_recording_pending` refuses an active or pending-save recording;
`browser_recording_write_unconfirmed` refuses an unknown save outcome. Both
leave the original session, recording, control/target epochs and personal lease
intact. Use the original `record-stop` with that recording ID and current
epochs. If its save acknowledgement was lost, restore the original current
reader and use the existing Stop/read-confirmation path for that same save;
do not repeat persistence or replace the recording ID. After it is confirmed
saved, explicitly request disconnect again with current epochs. This guard
applies to the personal disconnect action; general shutdown retains its
existing recording cleanup and read-confirmation contract.

`test_existing_worker_live.py` exercises actual Chrome and both WebSocket
backends: explicit profile verification, two-conversation ownership, rejected
AI attachment/writes, trusted Unicode input, fresh observation, original cookie,
single submission, a real worker crash, recovery and disconnection while
personal Chrome remains running.

`remote.session.BrowserSession` binds the selected target, control lease and
lazy viewers to an already authorized `BrowserClient`. The host supplies trusted
viewer/controller identities. `take()` drains in-flight writes; `give_back()`
requires a current screenshot and accessibility tree. Agent CDP commands,
including JavaScript evaluation, pass through the same lease. Switching a tab
invalidates queued inputs and frames through the target epoch. Disconnecting a
viewer retains both the browser and human ownership.

The host still owns authorization, durable state, tenant isolation and endpoint
access. Keep raw CDP/extension endpoints outside the agent's execution namespace;
calling this session API alone cannot constrain a separate unrestricted shell.
The extension bridge refuses browser-page WebSocket origins so a page cannot
open the loopback driver and bypass the host boundary.

For a host-owned initially empty cloud profile,
`remote.provision.prepare_managed_extension_profile()` verifies installation
through Chrome's machine policy and a signed extension update server, then
stops the bootstrap browser before normal extension launch. It checks the exact
extension ID, preserves background networking for policy installation and
refuses arbitrary existing profiles. The host provides the policy/update server
and exclusive profile ownership; the SDK does not modify extension preferences
or install unpacked code into a user's browser.

An extension launch keeps its owned loopback handshake page until the caller
navigates. The handshake does not schedule an additional blank-page navigation:
that can invalidate Chrome's debugger target after readiness was announced.
An explicit launch URL still uses the normal caller-requested navigation.

### Managed Chrome image

`deploy/managed-chrome/Dockerfile` is the shared Linux runtime for consuming
hosts. It installs branded stable Chrome and packages the bridge using Chrome's
supported signing/policy installation. The caller supplies a stable signing key
as a BuildKit secret; it is never copied into an image layer. Reuse that key for
updates to persistent profiles.

```sh
docker build -f deploy/managed-chrome/Dockerfile \
  --secret id=extension_key,src=/private/extension-signing.pem \
  --build-arg SOURCE_REVISION=<validated-git-commit> -t managed-chrome .
```

The host serves `/opt/browser/extension/update.xml` and `bridge.crx` on container
loopback port 8080 during installation and updates. The image launches no HTTP,
X11 or VNC service by default; hosts provide their authorized session API and
start display resources when required. Chrome runs as UID 10001. Persist its
host-owned profile separately from the image, enforce one runtime owner, and
pin production images by digest after validating their recorded Chrome version.
Docker hosts must use `--init` or another child-reaping supervisor so exited
Chrome descendants do not accumulate against the runtime's process limit.
The `Managed branded Chrome` CI job uses an isolated fixture signing key and
real installed headless extension to exercise the same shared-session workflow
as CDP, including trusted input, handoff and stale-target rejection.

## Full window view

For managed headful Chrome, `XDisplay()` starts an isolated Xvfb display and
Openbox window manager. `await display.start()` returns its display name;
`await display.close()` stops only those owned processes. Install `openbox`
and `x11-utils` alongside Xvfb. Create it only for a headful browser. A window
manager provides native keyboard focus, tab shortcuts and window activation;
an Xvfb framebuffer alone does not provide those desktop behaviors.

For an authenticated host that already transports page frames and typed input,
`ai_dev_browser.remote.window.WindowView(display=isolated_display)` captures the
same isolated X11 Chrome window as JPEG frames and accepts native mouse, text
and keyboard input. Install `xdotool`, `xclip` and Pillow. Text travels through stdin;
input is bounded and never retried. Wrap every call in the host's control lease.
Unicode text uses a native paste on this isolated display, avoiding temporary
keyboard mappings that can drop characters under load. Clipboard ownership
lasts until the next text insertion or `await view.close()`. Close each window
view before its display. The user's local desktop clipboard is never accessed.
This adapter starts no display, browser or listening service. The host can
reuse `PageSurface` for both page and window pixels.

After native input, call `BrowserSession.follow_foreground(controller, epoch,
target_epoch)` under the authenticated human identity. A tab switch invalidates
old coordinates and updates the target used by AI's fresh observation. The
machine-managed image explicitly sets `ManagedBrowserProfile` to share every
tab in its isolated profile. Ordinary installed extensions continue to expose
only dedicated automation tabs. Profile preparation enforces `minimum_version`
before the host exposes normal agent control. An older installation is updated
through Chrome's native Update action, then verified against its installed
version and bridge handshake while preserving the same persistent profile.

This uses Chrome's [managed storage schema](https://developer.chrome.com/docs/extensions/reference/manifest/storage)
and the [extension manager's native update API](https://chromium.googlesource.com/chromium/src/%2B/4c400b5eade7/chrome/browser/resources/extensions/service.ts).
Version enforcement belongs to the host's preparation step. In the actual
Chrome 155 migration fixture, setting Chrome's minimum-version policy disabled
the older extension and crashed bootstrap; the host check preserves the version
requirement while allowing Chrome to perform the signed update.

`WindowView.input` supports native `AddressBar`, `NewTab`, `NextTab`,
`PreviousTab` and `CloseTab` keys alongside the page input keys. Hosts should
offer toolbar controls for these actions because a web browser reserves some
keyboard shortcuts for its own local window.

Install system `xvfb`, `x11vnc`, `novnc`, `websockify` and `xauth`. Launch Chrome
on a dedicated X display, then use:

```python
from ai_dev_browser.remote.vnc import VncView

with VncView(display=isolated_display, password_file=private_password_path,
             vnc_port=owned_vnc_port, web_port=owned_http_port):
    run_operator_assisted_workflow_on_the_existing_browser()
```

The adapter binds only loopback, verifies startup and cleans up only the
processes it spawned. The caller owns the private password file and isolated
display. Use an authenticated tunnel or application gateway to expose the
viewer. Closing a view preserves the browser/profile; restarting or closing a
browser is a separate lifecycle operation. VNC renders the entire supplied
display, so a display must not be shared across users.

## Integration ownership

### Shared application worker

`ai_dev_browser.remote.worker.Worker` hosts the same session, persistent profile,
control journal, HTTP MCP, page viewer and file transfer for local and cloud
applications. The application authenticates users and supplies an opaque
`orgId`/`userId`/`sessionId` binding. It owns deployment, account access and the
agent execution barrier. Host and AI credentials must be distinct. The AI
credential cannot take or return human control.

Use `display_mode="native"` for Desktop. Chrome runs on the user's desktop and
the shared panel can render its page surface. Native window controls remain in
Chrome; the worker reports `windowView=false`. Use `display_mode="x11"` for an
isolated Linux display and the existing remote window surface. Headless browsing
starts no display process. Every browser launch still requires an explicit
`isHeadless` choice; display mode does not decide it.

The host can configure a signed managed extension directory and Chrome launch
arguments. The worker does not change Chrome policy or disable its sandbox by
default. Cloud containers supply their own deployment policy.

For POSIX workers sharing a network namespace, return
`LaunchOptions(private_cdp=True)` from the host's `Worker.launch_options`.
This policy is inherited by isolated siblings. Start with `transport="cdp"`.
Chrome receives an inherited socket on file descriptors 3 and 4. Page views
and SDK tabs use separate [flattened CDP sessions](https://chromedevtools.github.io/devtools-protocol/tot/Target/#method-attachToTarget)
on the same pipe. There is no TCP discovery, attachment by port, or input
replay after a disconnect. A failed pipe requires an explicit browser restart.
This mode rejects an extension launch or conflicting debugging flags.
With Xvfb the worker disables abstract and TCP display sockets and the optional
RFB server. Keep its filesystem socket in a private /tmp mount. Page viewing,
window snapshots and input remain available. Give only this worker its profile
mount. The private Chrome transport does not grant access to the host or AI endpoints.

On macOS a new private worker profile uses the desktop account’s system
keychain. Keep that account’s home directory and isolate each Agent with its
own user-data directory. Back up and restore the complete directory, including
the empty `.adb-macos-keychain` marker. Existing populated profiles without
the marker retain Chrome’s mock keychain setting. Never add or remove the
marker by hand, open the same directory with another transport, or roll back
to a worker that ignores the marker. Changing keychain modes can invalidate
remembered logins. Use a fresh profile and sign in separately for a deliberate
transition.

The standalone worker binds loopback by default:

```sh
python -m ai_dev_browser.remote.worker --profile-root /owned/profile \
  --display native --host 127.0.0.1 --port 8080
```

Supply `AI_DEV_BROWSER_WORKER_HOST_TOKEN` and
`AI_DEV_BROWSER_WORKER_AI_TOKEN` through the environment. The worker removes
them before Chrome starts. Remote exposure requires the application's
authenticated gateway. `X-ADB-Browser-Context` scopes file transport and
`X-ADB-Browser-Session` scopes MCP calls; existing Moss headers remain compatible.

#### Current host authorization at the effect barrier

Managed application hosts can require a host-bound assertion for each AI tool
invocation, in addition to the private Worker token:

```python
worker = Worker(profile_root, host_token, ai_token, require_agent_authorization=True)
app = application(worker, agent_authorization=resolve_invocation_authorization)
```

The embedding host implements `resolve_invocation_authorization(request, action)`.
It returns an async zero-argument callback that completes with `None` or raises.
The factory resolves the original authenticated invocation using the host's
existing authority. The returned callback must check its **current** actor,
session/run, action and resource grant each time it is called. An admission
decision cached when the request arrived is insufficient. The Worker passes a
separate copy of the action to the factory; neither credentials nor a callable
can be supplied through tool arguments.
The HTTP invocation also retains its original browser binding across factory
and assertion waits; a later rebind cannot move that call onto another session.

Both `/mcp` and `/agent` use this factory. A managed Worker with a missing
callback refuses the invocation even if its AI token is valid. A trusted
in-process caller can instead use `worker.agent(action, before_effect=assertion)`.
The standalone mode keeps its existing host authentication behavior.

The callback runs after waiting for the shared public operation lock and before
page observation or effects. Launch checks after waiting for the lifecycle lock,
before profile/browser creation; stop/restart check before their effects too.
Restart checks again after stopping and before launching a replacement, and
before observing the restarted page.
After an awaited assertion, the Worker rechecks browser control/target versions
and ownership so an overlapping Stop cannot admit an old queued input. Boolean
and JSON completions are refused, including `False`; private authorization
errors are replaced with stable public codes. Cancellation before submission
does not execute an input. Once an input is sent, its existing drain/Unknown
semantics remain in force.
An authorization failure during restart can follow a completed stop. Do not
interpret every authorization error as proof of zero effects or retry it as a
new launch; reconcile the original operation and browser state first.

This is an embedding port, not a native identity provider or an atomic native
grant/effect fence. The host must supply those checks and keep raw endpoints and
credentials private. Browser epochs, tool parameters and Worker tokens do not
establish a native actor/run. The separately authenticated human/host viewer
flow does not require allocating an Agent or chat merely to open a browser.

`tests/integration/test_worker_authorization_live.py` exercises real MCP, Worker
and Chrome with synthetic host assertions: revoke after a barrier wait, Stop
during authorization, malformed completions, the same draft across human/child
input, and a human-only browser while native authorization is unavailable.
Additional cases cover binding changes during factory resolution and revocation
between stop and replacement launch.
Those component checks do not qualify a production authority or model journey.

#### Current human/host assertions

An embedding host can also require a current assertion on the private human
operation, file and view routes:

```python
worker = Worker(
    profile_root, host_token, ai_token,
    require_agent_authorization=True,
    require_host_authorization=True,
)
app = application(
    worker,
    agent_authorization=resolve_invocation_authorization,
    host_authorization=resolve_host_authorization,
)
```

`resolve_host_authorization(request, binding, controller, action)` returns an
async zero-argument None-or-raise callback using the host's original
authenticated principal and current full resource/action grants. The factory
receives detached copies. A supplied binding or controller is a requested
scope, not authentication. The Worker verifies its original binding before
and after every assertion await. Missing or malformed callbacks refuse before
the first binding journal write when host authorization is required. Existing
standalone hosts retain their previous behavior unless they enable this mode.

The same assertion crosses the actual operation/lifecycle/view locks. Taking
control rechecks after draining sent input; returning control rechecks after
fresh observation before releasing AI. A refused return retains human control.
Frame, selection, state and stream replies are withheld if their current
assertion fails after a read. Live drag packets check before motion; cancellation
and refusal still balance the original release without replaying input.
New view adapters created across withdrawal are closed. Failed cleanup remains
tracked and must retire before another owner can use an adapter.

File factories receive server-generated `receive-file` or `read-file` action
descriptors with the original context fields; uploads also include the decoded
filename. No file bytes are passed to the factory. Uploads recheck after body
waits and inside the operation lock, and downloads recheck before releasing
bytes. Window-stream assertions run before acceptance, on forwarded packets
and during idle validation. Existing private route names, context headers and
control/target epochs are unchanged.

For `bind-session`, the factory receives the destination binding and original
`previousSessionId`. Its callback must cover the original and destination
authority. The Worker checks the old binding before its journal change and the
new binding afterward. Post-change refusal preserves the actual committed
binding and withholds acknowledgment; it does not roll back or authorize retry.
The private `GET /binding` allocation-discovery capability remains outside this
factory so an assertion can use it without recursion.

Trusted in-process hosts may pass `before_effect` directly to
`Worker.invoke` and `Worker.receive_file`. `Worker.rebind` accepts
`before_effect` for the old binding and `after_bind` for the destination;
both are required in managed host mode. These ports supply no principal,
credential, production grant provider or atomic native effect fence.

#### Semantic recording drafts (optional)

GIF capture through `page_record_start` and `page_record_stop` remains unchanged.
The separate `ai-dev-browser[record]` extra supports the original Mosswork
event-to-step schema and reviewable Skill drafts:

```python
from ai_dev_browser.record.draft import build_recording_draft

draft = build_recording_draft(original_recording_id, already_captured_events)
steps = draft["steps"]       # Original schemaVersion/recordingId/startUrl fields.
skill_text = draft["skillDraft"]
```

This is a pure data transformation. It does not connect a browser, capture new
events, resolve a current target, execute steps, write a file or install a Skill.
Live capture and checked replay still require the host's current original
principal/resource/action assertions and the existing Worker/control barrier.
Recorded target IDs, selectors and coordinates are data for matching, not a
current reference or grant. Keep the current capture/replay implementation until
those operations are actually integrated and accepted.

The donor's typed models, event coalescing, input parameters, tab/navigation
semantics and two original Skill cases are retained with the MIT notice shipped
in `ai_dev_browser/record/MIT-LICENSE.txt`. Default masking now also removes
Basic-auth userinfo and sensitive URL fragment values, and mask-all applies to
all query/fragment values. Malformed URLs refuse before draft release.
An explicit privacy policy of none preserves the original opt-out contract.
The pure draft entry accepts at most 10,000 JSON events and 4 MiB and leaves its
caller's input unchanged.

Skill frontmatter quotes untrusted descriptions as one scalar. Generated text
requires a fresh unique current target reference, omits legacy executable
commands and recorded-coordinate fallback, and does not declare a tool grant.
Host content/DLP policy, explicit human review, owned recording persistence and
actual replay admission remain host responsibilities.

#### Capture on an existing SDK page connection

Install `ai-dev-browser[remote,record]` when embedding live capture and replay
with a `BrowserSession`. The `record` extra alone supports pure draft compilation;
the session and replay transport also require the `remote` extra.

`ai_dev_browser.record.capture.EventRecording` collects semantic events on an
existing SDK page connection. It does not launch, reconnect, select or close a
browser, take control, resume an agent or write a recording file:

```python
from ai_dev_browser.record.capture import EventRecording

capture = EventRecording(original_recording_id, privacy=host_privacy_policy)
await capture.attach_source(
    original_target_id,
    existing_page_connection,
    before_effect=assert_original_record_action_current,
    authorize_frame=resolve_original_frame_assertion,
)
# After the user's existing browser workflow:
status = await capture.close()  # Retires only this recorder's instrumentation.
snapshot = await capture.snapshot(before_read=assert_full_recording_read_current)
```

`resolve_original_frame_assertion(target_id, frame_id, context_id,
context_unique_id, origin)` returns an async zero-argument None-or-raise
assertion for the SAME held principal and current allocation, full source/action
grant and content/DLP policy. It is mandatory for every frame and new document;
these native IDs and origin are resource facts. An isolated helper starts its
DOM listeners only after that assertion succeeds. Each queued event rechecks
it. Native `uniqueContextId` and a per-document event tag prevent reused numeric
context IDs or late retired-document events from entering a new document's
recording. The tag grants no authority. Owner CDP callbacks remain installed.

The snapshot assertion must cover this captured recording and ALL scopes
returned by `source_scopes()`, including previously captured documents. It is a
separate current human/resource read assertion; it does not require an Agent or
native Ready state. Scope changes across waits refuse release. Revocation,
malformed events, missing context identity, event gaps, disconnects or bounded
queue/data limits fail the recording. Cleanup discards pending DOM reads after
revocation, preserves actual cancellation and reports uncertain retirement.

The capture transport uses attached page connections. The Worker integration
below reuses existing CDP and extension connections. OOPIF assembly and complete
manual input coverage during asynchronous admission remain unqualified.
The session integration waits for
current document admission before sending SDK input and binds Worker commands
to the host-owned durable sink. Checked replay uses its own current step grants.
File selection records a count without local paths or file bytes; draft
compilation refuses it until an explicit authorized file binding is supplied.
Keep the existing file/record/replay path until that integration is accepted.

#### Checked parameterized replay

`ai_dev_browser.record.replay.CheckedReplay` executes the original v1 step
document on the host's existing `BrowserSession` and control lease. Supply the
original durable operation ID, current actor/epochs, explicit recorded-to-current
target bindings, mandatory current step assertions and original run/result
admission callbacks. It never acquires control or resumes AI automatically.

```python
from ai_dev_browser.record.replay import CheckedReplay

replay = CheckedReplay(
    same_sdk_session, original_operation_id,
    actor=original_authenticated_actor,
    control_epoch=held_control_epoch, target_epoch=held_target_epoch,
    target_bindings=host_approved_target_bindings,
    authorize_step=resolve_original_replay_assertion,
)
report = await replay.run(
    original_step_document, current_parameters,
    before_run=claim_original_operation_current,
    before_result=assert_original_result_read_current,
)
```

`resolve_original_replay_assertion(recording_id, resolved_step, target_id,
native_frame)` must return an async None-or-raise assertion for the SAME held
principal and full intended action/source/DLP/file grants. A None frame requests
preliminary target/metadata admission. Frame IDs, URL, native security origin and
loader identity are resource facts. The callback must explicitly admit an owned
new tab's staging document and intended destination when that lifecycle action
is requested. An `about:blank` page alone grants no permission.

Before effects, replay checks all step kinds, required parameters, duplicate
step IDs, input sizes, URLs and verification types. It resolves a fresh SDK AX
snapshot/backend reference for each element action, using the existing generated
protocol codec, Element and actionability checks. Matching refuses weak, missing
or tied candidates; recorded refs, coordinates and arbitrary recorded scripts
are never executed. Current native document/lease/grant checks surround waits.
Recorded field names, tags and input types constrain matching even when an ID
is reused. Fill checks native document focus after authorization waits. Pointer
input reuses the core actionability check and refuses a moved or covered hit
point before dispatch. Trusted click/key input uses the existing SDK input
primitives, with cleanup releases kept on the same connection.

The implementation handles open/navigation, explicit new-tab/target mapping,
fill, click, key, checkbox state, native select, original comma-form scroll
positions, owned uploads and the six original verification kinds. Required
parameters never silently become empty or use stored examples. Recorded search
results use the new query on recognized search-engine domains. Reports contain
step/outcome metadata without parameter values, page content or raw exceptions.
An upload parameter is a JSON list of existing `BrowserFiles` upload IDs; the
existing store verifies content and links before the authorized effect. It is
never a local path. Binding a captured file-selection event into that parameter
and admitting the file at the product boundary remain separate host work.

Each runner accepts only one submission. After a possible effect, transport or
post-authorization failure retains the original operation as unconfirmed. True
cancellation drains the original control barrier and remains cancellation. No
fallback click, reconnect, changed operation ID or automatic workflow retry is
performed. The host still owns durable operation admission, same-operation
recovery, recording/report persistence and its native atomic effect fence.
A passed report describes the admitted SDK sequence and requested verification;
it does not by itself prove a business transaction or production authority.

The real CDP journey covers staged file bytes, new tabs, ambiguous or semantically
changed fields, native focus/button movement during authorization, and one actual
write followed by withdrawal. The real extension journey captures trusted human
input across navigation, compiles that recording, replays it with new ordinary
and secret parameters on the same session, and verifies a second actual HTTP
submission. Both supported WebSocket implementations run in CI. The extension's
personal-profile file-transfer restriction stays enforced. These journeys use
explicit grant and website fixtures. OOPIF assembly, full captured-file binding
and the Mosswork route/default-provider integration remain unqualified.

#### Session recording and durable completion

The existing `BrowserSession` now has `start_recording`, `stop_recording`,
`recording_status` and private `recording_scopes` operations. The original Worker
`/invoke` route accepts `record-start`, `record-stop` and `record-status` with the
same host credential, authenticated controller, binding and current epochs.
These commands never create another browser or acquire AI control. Recording
operations always require current host assertions, including on legacy Workers
whose unrelated host actions retain token-only compatibility.

Recording follows the original selected target. Before retiring its socket it
flushes admitted pending input and detaches only its own instrumentation. The
next existing page socket is admitted with the original held recording/frame
callbacks. SDK input waits for all current native document contexts to finish
recording admission; the control epoch and host input assertion are checked
again after that wait. Permission withdrawal fails capture without sending that
SDK input. Real CDP and installed personal-extension fixtures cover the Worker
path on both WebSocket implementations. Manual OS input during asynchronous
admission, OOPIF and product profile/environment assembly require qualification.

`application` accepts server-only storage callbacks:

```python
app = application(
    same_worker, host_authorization=resolve_current_original_host_assertion,
    recording_sink=persist_original_recording,
    recording_reconcile=assert_original_recording_already_committed,
    recording_event_sink=append_original_accepted_event,  # Optional checkpoint.
)
```

`recording_sink(request, original_binding, controller, terminal_payload)` must
enforce the real current writer/filesystem exclusion contract and return None
only after durable persistence. The payload retains the original recording ID,
timestamps, status, source provenance, redacted snapshot and reviewable draft.
A missing explicit file binding preserves the raw recording with an unavailable
draft; it never silently omits the file step and publishes a partial workflow.
The callback owns the existing host store, path/owner checks and transaction;
the SDK creates no recording directory, authority or parallel store. A failed
recording supplies terminal metadata without a partial event stream. Cleanup
can persist that metadata under the host's original operational writer even
when human read permission has been withdrawn; it grants no new read access.

For progress before Stop, pass optional `event_sink(recording_id, event)` to
`EventRecording`, `SessionRecording` or `BrowserSession.start_recording`. The
Worker equivalent is `recording_event_sink(request, original_binding,
controller, recording_id, event)`. It is server composition, never an HTTP
field or a new grant. Without this callback, existing callers retain their
terminal-only persistence behavior.

The SDK checks native frame admission/nonces, redacts the event, replaces
page-supplied provenance with admitted target/frame facts, and assigns the
original sequential `seq` before calling the sink. Each callback receives a
detached event and the SAME original recording ID, in serial order. Return
`None` only after that event's actual write is confirmed. The host checks its
real current writer/exclusion and source/read capabilities inside the write;
the SDK checks current frame authority around it, and the session also checks
its original capture and recording-read assertions. A callback grants no access
from the recording ID or event data. The SDK creates no store, journal or writer.

A failed/lost acknowledgement, non-`None` return or original 20-second wait
expiry fails capture with `browser_recording_event_write_unconfirmed`. Events
are never resent. Snapshots and successful drafts are refused; a completed
failed write permits only failed terminal metadata with no event stream/draft.
`eventWritePending=true` means the original host write may still complete:
bounded cleanup does not cancel it, publish over it or release its writer.
The session retains an unknown storage outcome if that write remains pending,
and terminal reconciliation cannot invent a save that was never submitted.
The host retains its original reservation and recovers/checks its own journal
using current authority and the original ID. A late acknowledgement cannot
turn this failed stream into a successful recording. The callback's durability
guarantee belongs to the host; an SDK acknowledgement is no power-loss guarantee.

Stop reports saved only after this callback completes. A possible commit,
malformed callback result, cancellation or post-return authorization refusal
retains the original recording and write outcome. Another Stop never repeats
the persistence call. With an unknown result,
`recording_reconcile(request, original_binding, controller, terminal_payload,
payload_sha256)` must prove by current authorized reads that the exact original
payload is already durable, then return None. The digest is SHA256 of UTF8 JSON
with sorted keys, compact separators, literal Unicode and non-finite values
refused. IDs and digest are comparison facts, never a writer/read grant. Missing
or refusing reconciliation leaves storage unknown; it does not authorize a new
write, new recording or replay. Current binding checks also run after callbacks.
Canceled Stop and cleanup callers drain the same original persistence task
before propagating true cancellation. Concurrent Stop never starts another write.

For a host already holding its original lifecycle/input barrier, use
`await session.confirm_recording_save(original_actor, original_recording_id,
before_read=current_original_reader)` before `await session.close()` when a
terminal save reply was lost. This public read-only method does not reacquire
that barrier; public Stop does. It returns the original saved status and uses
the recording's installed reconciliation reader, or an explicit `reconcile=`
reader with the same contract. Current authorization and exact recording
identity are checked across the read. The 20-second bound includes admission
and reconciliation; host readers must honor cancellation and perform no writes.
No source payload is returned. Missing/withdrawn readers, mismatched identity,
malformed confirmation, cancellation or timeout retain the original outcome.
An active capture, pending write or event checkpoint without a submitted
terminal save cannot be confirmed here. Restore the original current reader;
never retry persistence, mint an ID or replace the session to clear uncertainty.
Default Close continues to refuse an unknown save without reading storage or
disconnecting its page/viewers. This adds no client/MCP grant or wire operation.

Until this original completion is confirmed, a new recording cannot replace it
and lifecycle cleanup does not claim joined completion. Existing host storage,
same-operation reconciliation and production capability installation remain the
host's responsibility. The connected fixture uses actual Worker HTTP, Chrome
and private file fsync with synthetic authority/writer callbacks. It does not
install the Mosswork store/factory or prove canonical/native/production access.

Owned Windows uploads use the native extended spelling of the same verified
store file. File IDs, content hashes and root/link checks still run before the
path reaches Chrome. Checked replay also verifies the selected file's actual
name and size before completing its upload step. An acknowledged CDP command
alone cannot prove Chrome opened the staged bytes.

For an explicit owned files store, normal CDP sessions configure the same
download directory through Browser.setDownloadBehavior before page input.
The SDK's existing None transport marker and explicit cdp marker both use this
path. Fresh host and controller/target epoch checks surround the configuration.
Personal extension sessions retain their existing download preferences.

#### Agent commands in embedded pages

`browser_action(kind="command", method=..., paramsJson=..., frame=...)` can
address a cross-origin iframe inside the selected tab. Use the iframe's exact
`frameId` from `DOM.describeNode`, or a URL substring that identifies one
descendant. Omit `frame` for the top page. Nested frames are supported;
extension child sessions require Chrome 125 or newer.

The worker reuses the SDK's selected-tab frame resolver. It resolves and sends
on the same connection because native CDP child session IDs belong to that
connection. Callers supply a frame selector, never a raw debugger session ID.
Browser/Target methods remain outside the command allowlist. Missing, foreign,
ambiguous or malformed selectors return `invalid_browser_frame`; protocol
errors keep their generic public code and private host diagnostics.

Bridge and worker CDP sockets use the same bounded message size as the native
SDK transport. DOM events can include a review iframe's entire `srcdoc`
attribute, even when a query returns only a node ID. These events and large
replies must preserve the connection rather than disconnecting other viewers
or agents. The live workflow exercises a 5 MiB DOM attribute event and reply.

Frame lookup and execution stay within the existing control barrier. Main and
child agents share the same human lease and control/target epochs. Switching
tabs invalidates queued operations; human control rejects frame reads and
writes through this command path. An uncertain input is never replayed.
The host uses its normal question, interrupt and continuation UX; these APIs
do not require additional business handoff buttons.

Real HTTP MCP acceptance covers native CDP and signed managed extension Chrome,
nested reads, trusted Chinese input, two tabs with identical child URLs,
invalid selectors, private protocol failures, stale target epochs and human
control blocking a frame write. Host/model and public-page acceptance remain
separate requirements.

Real HTTP acceptance on Windows covers native headless and headful Chrome, two
viewers of one target, trusted Unicode input, blocked AI writes during takeover,
fresh observation after return, and one trusted submission with the original
cookie. The same journey runs in Linux and Windows CI. Host/LLM acceptance is
still required when an application adopts this worker.

Ladder retains merchant/account checks, selected-plan validation, allowed pages,
invitation revocation, payment retry decisions, OAuth state and proxy identity.
Its private exception adapter maps generic transport errors to existing public
business reasons. SudoWork will share its React BrowserPanel across Desktop and
WebUI while using these adapters for the same adb session.

The host must verify a painted target and a successful initial snapshot before
starting the view stream. DOM load completion alone does not guarantee a
headful compositor frame. Managed headful browsers need an explicit background
rendering policy: an occluded window can stop painting. The live fixtures keep
their owned Chrome painting without changing user Chrome defaults. An existing
user browser needs an accurate capability/error report, rather than an implicit
restart or repeated focus stealing. See Chromium's
[window occlusion documentation](https://chromium.googlesource.com/chromium/src/+/master/docs/windows_native_window_occlusion_tracking.md).

When embedding browser launch in a long-running Python host, use the existing
`browser_start(silent_stderr=True)` option or actively drain Chrome's output.
Its default diagnostic pipe can fill with GPU/Crashpad output and stall the
browser. The two-browser live fixtures use that option while retaining all
pixel, trusted-input and single-submission assertions.

## Real validation

### Uploads and downloads in the shared session

`remote.files.BrowserFiles` stores uploads and completed downloads in an
isolated host directory. Clients receive opaque IDs, filenames, sizes and
SHA-256 values. The host authenticates access, enforces account quotas and
serializes file operations with its profile lease and browser control gate.
File IDs from another store cannot resolve to a local path. Partial downloads,
symbolic links and changed file contents are rejected.

Private host `POST /files/receive` stages uploads only while the current managed
`BrowserSession` holds this Worker's original file store. The check runs under
the same operation lock after the current host assertion and original epochs
are confirmed. Personal Chrome, a closed session, or a missing/different store
returns HTTP 409 `browser_file_transfer_not_supported` without writing bytes.
A host token or an allocated store alone does not permit staging. A context
change while the body or operation waits cannot preserve the old upload access.

Observe the same bound session and require its actual managed file context
before another explicit selection; do not route a personal selection into the
managed uploads directory or fall back to an unguarded store call. A lost
response or post-write authorization refusal can follow an accepted write;
reconcile through the original host before another upload, without automatic
resubmission. The separately authorized `/files/read` route still reads retained
original download IDs after native close. Personal Chrome keeps its existing
native file operations; this upload guard neither intercepts them nor grants
file access.

For an idle host-owned profile, `files.configure_managed_profile(profile)`
sets its download directory and disables the save-location prompt. This leaves
extension settings intact and refuses a running profile. Prepare a signed
managed extension profile first, then configure downloads before the final
Chrome launch. Existing user Chrome keeps its own profile settings.

Extension uploads also require Chrome's local file access setting. For an idle
host-owned signed profile, explicitly call
`configure_managed_extension_file_access(..., enabled=True)`; this uses Chrome's
settings API and verifies its active state. A remote host must expose uploads
through approved file IDs and restrict agent commands that accept arbitrary
local paths or file URLs. Keep host credentials outside the browser's readable
files. The extension debugger's file access check is documented in
[Chromium's debugger implementation](https://chromium.googlesource.com/chromium/src/+/refs/heads/main/chrome/browser/extensions/api/debugger/debugger_api.cc).

Pass `files=files` to `BrowserSession` to intercept native file pickers. State
and observations expose a `fileChooser` with an opaque request ID and single/
multiple mode. Stage an authenticated upload with `files.receive(name, bytes)`,
then send `upload-files` with `chooserId` and `fileIds` through the session's
normal actor/epoch gate. Selection applies to that browser target exactly once;
navigation, target changes and consumed chooser IDs invalidate old requests.
The host keeps the file paths private. The default session remains unchanged
when no file store is supplied.

`files.collect_downloads()` lists completed stable files, and `files.path(id)`
verifies their current contents before the host streams bytes to the authorized
user. Application UI, account checks and network transfer stay in the consuming
host. The actual Chrome workflow in `test_browser_files_live.py` verifies
trusted file selection, cookie persistence, exact upload/download contents,
foreign-file refusal and rejection of a repeated chooser operation.

The `Remote browser view` CI job runs Chrome for Testing on Linux and Windows.
It exercises a separate real viewer and target browser: scaled pointer input,
Unicode text, a trusted server-confirmed submission, reconnection to the same
tab/profile, and no replay. The actual extension is tested on both WebSocket
server implementations. Linux also runs real X11/x11vnc/websockify/noVNC,
checks decoded pixels, submits via the viewer and verifies owned cleanup.

```sh
python -m pip install '.[dev,remote]'
python -m pytest -v tests/integration/test_remote_view.py
# Linux, with system viewer dependencies and an isolated X display:
xvfb-run -a -s '-screen 0 1280x1000x24' python -m pytest -v \
  tests/integration/test_remote_view.py tests/integration/test_remote_vnc.py
```

Set `AI_DEV_BROWSER_TEST_EXTENSION_CHROME` to a Chrome for Testing or Chromium
binary to run the actual extension cases. Those cases are skipped locally when
no supported binary is supplied; CI supplies one explicitly. They never install
an extension into the user's real profile.

The managed Chrome CI job also runs `test_remote_window_live.py` with CDP and
the signed extension. It opens a native Chrome tab, follows it, types Unicode
through X11, rejects an AI write during human control, returns a fresh view of
that same tab and verifies one trusted submission with its original cookie.

Native X11 dragging paces the press and bounded motion sequence so Chrome can
deliver multiple movement events to canvas editors. A single coalesced movement
may only cross an editor's drag threshold and leave its first gesture unmoved.
The real canvas regression checks two consecutive gestures, trusted events and
exact pan displacement with both CDP and the signed extension. The gesture stays
inside the existing control lease; its input limits and deadlines are unchanged.

## Host-authorized page launch

The host-only `/invoke` API accepts `kind: "open-authorized-page"` with the
current control/target epochs, an exact `url` and a `cookie` containing `name`,
`value`, `url`, `path`, `httpOnly: true`, `sameSite: "Strict"` and `expires`.
The cookie must be short-lived, scoped below the origin root, and installed
before the first navigation. HTTPS is required except for loopback HTTP. This
operation is unavailable through the AI credential or public agent tools and
is supported by owned CDP browsers and owned managed extension browsers.
Personal Chrome attachments remain outside this capability. Discover support
through `capabilities.authorizedPageLaunch`.

Take the human lease through the existing engine acknowledgement barrier first.
A first host browser start now also takes that barrier before launching Chrome.
The launch opens a new target without overwriting the user's previous tab,
requires an HTML document at the exact requested URL, and returns ordinary
browser state without echoing credentials. On failure it removes the new
cookie and target and restores the previous target when available. It does not
retry navigation. The consuming host must revoke an unsuccessful application
session and verify the intended content; a completed request alone proves
neither application authentication nor successful rendering.

The host may use the read-only `kind: "observe"` operation to inspect the current
target through the existing observation path. Observation does not transfer
input control. Host credentials, session cookies and privileged actions must
never be included in a renderer reply, URL, model context or agent tool schema.
Real-worker tests cover cookie-before-navigation, an unreadable HttpOnly cookie,
reload, foreign/stale leases, AI refusal and compensation after a JSON error page
on both supported transports. The personal-profile journey also rejects this
operation without creating a target or changing its selected tab or epochs.

## Authenticated full-window streaming

The worker can expose a read-only RFB stream of its existing isolated X display.
This is an optional transport for a headful browser, alongside the existing
JPEG/native-input API. It neither launches another Chrome nor takes control.
Headless tasks start no X11 or VNC service. Native Desktop displays report this
capability as unavailable. Linux requires `x11vnc`, `websockify` and the noVNC
system assets; the shared managed Chrome image includes them.

The application host performs these steps through its authenticated gateway:

1. Attach a unique viewer with `surface: "window"` through `/invoke`.
2. Submit `kind: "window-stream"`, that viewer ID and the current control/target
   epochs through the same host API. The reply contains
   `stream: {protocol: "rfb", isViewOnly: true, password: "..."}`. The ephemeral
   protocol password must stay out of URLs, logs and persistent storage.
3. Open the worker's `/window-stream` WebSocket with the host bearer credential
   and `X-ADB-Browser-Context`: URI-encoded JSON containing `binding`,
   `controller`, `viewerId`, `controlEpoch` and `targetEpoch`. Proxy it to the
   already authenticated user and connect a bundled noVNC client. Raw worker
   addresses, privileged headers and VNC listeners stay private.
4. Send human operations through the existing authenticated `input` action with
   `surface: "window"`, under the normal human lease and current epochs.

The host must verify current account/session access before accepting and while
forwarding an established stream, including quiet viewers. The SDK's internal
endpoint authenticates the host; it cannot verify the host's end-user identity.
An AI credential cannot open it. Viewing cannot bind an unclaimed profile or
change the task, browser target or input lease. A second connection using the
same viewer ID is rejected; separate viewers have separate IDs.

Read-only mode is enforced by `x11vnc -viewonly -nosel`, including keyboard,
pointer and clipboard messages from a client that disables its own `viewOnly`
setting. The noVNC client is a display transport; it does not bypass input
ordering, the main/child agent barrier or the existing interrupt workflow.
The worker initializes native input geometry from its host-owned display, so
streaming does not need a redundant JPEG capture before the first input.

A changed binding or epoch, detached viewer, browser lifecycle transition or
lost upstream closes the connection. Input is never replayed. Reconnect reads
the current session and obtains new stream credentials. The last disconnected
stream closes its owned VNC processes; an unused credentials reservation expires
with the existing viewer heartbeat. Chrome, cookies and a human lease survive
view disconnection. Browser shutdown also closes its streams before releasing
the display.

`InputSurface` from `remote/page_view.js` maps the same bounded pointer, touch,
drag and keyboard gestures for an image or a streamed canvas. A streaming host
binds it to the actual noVNC canvas and calls `resize(width, height)` with the
decoded framebuffer dimensions. `PageSurface` extends it with JPEG painting.
Both send through the host's checked input callback; noVNC stays view-only.

`test_worker_window_stream_live.py` exercises actual Chrome, X11, x11vnc,
websockify, noVNC pixels and both CDP/signed extension transports. It verifies
host authentication, rejected raw input, checked native submission, stale
connection closure, reconnect and browser/profile/lease preservation. It runs
in Linux viewer CI and the managed Chrome job. This SDK test does not establish
a consumer's public authentication, graph performance or phone acceptance.

## Admitted host input and cleanup

`BrowserSession.page_operation(viewer, controller, epoch, target_epoch,
operation, before_effect=...)` runs a trusted host's original input journal
and translator inside the existing session input barrier. The async callback
receives guarded `call`/`send` on the selected page and returns its result
unchanged. Authorization is checked again after journal/focus/command waits.
The command handle expires when that callback ends, including commands still
waiting for authorization. Invoke this API outside another `control.run`.

When the journal still owns a held key or button, call
`cleanup_input(viewer, controller, operation, before_cleanup=...)` before viewer
detach. Its assertion proves current custody of the original journal/writer;
it is distinct from the user's read/input grant, which may already be revoked.
The cleanup callback may issue only original key/button releases on the retained
socket. A changed selected page never redirects these releases. An uncertain
release is retained as an error and cannot be replayed. The host owns the
journal and its durable exclusion; these SDK methods add no authority or wire
endpoint.

Recording Stop accepts `generate_steps=False` to save only captured events,
or `skill_name="My workflow"` to name the generated draft. The existing Worker
`record-stop` action uses `generateSteps` and `name` for these same choices.
Defaults still produce a draft. The first Stop fixes the original payload;
later Stop/reconciliation cannot regenerate it or issue a second persistence
write with different options.

## Host-owned Worker input and replay

Use the Worker carriers when a trusted host already owns its input journal or
an admitted checked-replay operation. They call the existing session primitives;
the SDK allocates no grant, operation, report store or replacement browser.

`Worker(host_input_hooks=HostInputHooks(...))` installs the host's original
`dispatch`, `release`, synchronous `held` and `owned` journal callbacks. The
`host-input` action on `/invoke` carries the original viewer, event and exact
control/target epochs through `BrowserSession.page_operation`. The host's
translator and journal remain responsible for original commands and durability.

`POST /input/cleanup` takes the original binding, controller and viewer. It
requires the private host credential and original journal custody, and returns
only `{"released": true}`. A withdrawn read/input grant does not abandon held
keys or buttons. Cleanup retains its original receipt on an uncertain release;
it never sends input to another selected target or exposes page data.

`application(replay_operations=...)` installs a trusted resolver returning
`HostCheckedReplay(runner, run, status, report)` for an **already admitted** host
operation. `runner` must be its original `CheckedReplay` on this same SDK session,
operation ID and epoch pair. The resolver must not create/admit work for a lookup
or supply a second writer. The original host retains reservation, current step
and frame assertions, report persistence and recovery after a Worker restart.

`POST /replay` carries `binding`, `controller` and `action`. Action kinds are
`replay-run`, `replay-status`, `replay-report` and explicit `replay-cancel`, all
with the original `operationId`; `replay-run` also requires exact integer
`controlEpoch` and `targetEpoch`. Every request requires the private host token
and a fresh mandatory `host_authorization` assertion. No wire callback, ID or
status lookup grants access. A repeated run refuses
`browser_replay_already_submitted`, including after a lost response. Read the
original report rather than submitting its effects again.

Attaching, detaching or expiring a viewer preserves an active original replay.
Input journal cleanup and current authorization still run on their existing
paths. Explicit `connect-existing-extension` and
`disconnect-existing-extension` refuse `browser_replay_in_progress` (HTTP 409)
while the original operation is running or its provider is still resolving.
The check runs both at dispatch and before entering the lifecycle barrier;
refusal preserves the session, both epochs and original operation ID.

Wait for that operation and read its original report, or deliberately request
`replay-cancel` under current authority before switching personal Chrome.
Do not automatically resubmit the replay, invent another operation ID or use
browser restart as recovery. Explicit cancellation and ordinary browser
Stop/shutdown retain their original join-and-cleanup contract.

A stored-only reader returns `HostCheckedReplay(None, None, status, report)`.
It can read the original report after browser closure under the same current
read authority, without launching a session. Missing server ports refuse
`browser_replay_provider_required`; ordinary Worker imports still need no
recording extra. Execution uses the existing `remote` and `record` extras.

`GET /binding` exposes `hostProtocols` version 1 as configuration facts.
`checkedReplay` requires both resolver and authorization ports;
`recordingCapture` requires authorization, terminal sink, reconciliation reader
and accepted-event sink. These facts perform no probe, allocate no native
resources and establish neither a current grant nor browser readiness.

## Host-private failure diagnostics

For an existing admitted `BrowserSession`, call
`diagnostics(control_epoch, target_epoch, before_read=..., authorize_frame=...)`
outside another control operation. It returns DOM, accessibility data and a
full-page PNG from that same page/socket under the original observation barrier.
It does not change the control owner, create a browser, write files or retry a
failed action. This is an embedding API, not a new untrusted Worker wire action.

`before_read` must assert the original principal's current browser/diagnostic
read. `authorize_frame(target_id, facts)` must return an async None-or-raise
assertion for that SAME principal's full DOM/AX/pixels/source/projection/DLP
permission. Facts use the original checked-replay frame identity, including
loader and source origin; facts never grant access. Every child source also
needs permission before DOM/pixels are read. Missing or malformed assertions
refuse. Source/target/control changes during waits withhold the snapshot, and
cancellation drains the original read without replaying it.

The host keeps raw diagnostics in its original artifact store, under its actual
current writer and filesystem exclusion. Keep replay's safe outcome metadata
free of DOM, pixels, input values and credentials. A successful diagnostic read
does not reconcile an uncertain browser write into success. DOM/AX JSON and PNG
are bounded to 16 MiB each, with at most 16 Mi CSS pixels per full-page capture;
an oversized or truncated image refuses rather than falling back to a viewport.

## Native Windows window presentation

Selecting a tab with CDP or the extension does not establish Windows foreground
ownership. An explicit host UI click can reveal that same Chrome window through
the authenticated native helper. This does not require another browser, a new
profile or a business-level Take/Return button.

On Windows native displays, the host-authenticated `/binding` reply includes
`nativeWindowHelper: {python, script}`. Both paths are private host metadata.
Validate the script against the pinned SDK installation before executing it.
From the foreground host process, spawn the **actual base interpreter** directly
with `-I` and that script. A Windows venv redirector introduces another process
and loses the foreground eligibility inherited from the clicked host. Send one
JSON request on stdin with `origin`, `token`, `binding`, `controller`, `parentPid`
and `action: {kind: "prepare-native-window", targetId, controlEpoch, targetEpoch}`.
Do not put host credentials in arguments, environment, files or renderer replies.

The helper accepts only the exact loopback HTTP origin. The worker checks the
human owner, selected target and current epochs before activating its tab and
returning an exact Chrome process identity and page title. The helper checks the
process creation time and executable again, requires one matching native Chrome
window, and makes one ordinary Windows foreground request. It refuses if newer
foreground work belongs to another process. It does not synthesize focus keys,
attach input threads, modify foreground policy or replay a failed request.
A success reply contains `nativeWindow.foreground: true`; otherwise retain the
structured error and tell the user the window could not be shown.

Owned Chrome uses its launch process. An explicit existing-extension attachment
resolves only the Chrome connected to its selected local bridge, checking the
extension run/profile identity before and after process inspection. Multiple
processes/windows, changed identity or an OS permission failure stop the operation.
Personal Chrome remains open when the host disconnects. The helper and descriptor
are unavailable to AI credentials, cloud displays and known headless browsers.

`tests.integration.native_window_electron` runs a real Electron button, physical
Windows mouse input, actual worker/lease and owned Chrome foreground observation.
`test_native_window_electron_live.py` covers owned CDP and existing-extension
attachments on both WebSocket backends. Windows viewer CI runs these cases.
Consumers must also qualify their actual UI/model journey and package; the host
fixture alone does not establish that product acceptance.
