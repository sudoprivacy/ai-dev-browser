"""Authenticated browser worker shared by local and cloud application hosts.

The application host authenticates human callers. AI has a separate credential and can never
take/return human control. No raw CDP, extension or VNC port is published.
"""

import asyncio
import copy
import hashlib
import hmac
import json
import os
import pathlib
import re
import secrets
import sys
import time
from contextlib import asynccontextmanager, nullcontext
from urllib.parse import unquote

import aiohttp
from aiohttp import web

from ai_dev_browser.core.browser import browser_connect, browser_start, browser_stop
from ai_dev_browser.core.connection import connect_browser, connect_extension
from ai_dev_browser.remote.cdp import BrowserViewError
from ai_dev_browser.remote.agent import agent_epochs, command_parts, mcp_action
from ai_dev_browser.remote.control import (
    BrowserControl,
    ControlError,
    SharedViewer,
    check_effect_authorization,
)
from ai_dev_browser.remote.files import BrowserFiles
from ai_dev_browser.remote.gesture import LiveDrag
from ai_dev_browser.remote.page import drag_points
from ai_dev_browser.remote.provision import (
    configure_managed_extension_file_access,
    prepare_managed_extension_profile,
)
from ai_dev_browser.remote.session import BrowserSession
from ai_dev_browser.remote.window import WindowView, XDisplay
from ai_dev_browser.remote.window_stream import WindowStream

from .existing import ExistingExtension
from .launch import LaunchOptions
from .chromium_pipe import ChromePipe
from .profile_lease import ProfileLease
from .native_window import NativeWindowError, helper_configuration, process_identity
from .worker_input import WorkerHostInput
from .worker_replay import WorkerReplayOperations


class Worker:
    def __init__(
        self,
        root,
        host_token,
        ai_token,
        *,
        chrome_path=None,
        display_mode="x11",
        extension_directory=None,
        chrome_args=(),
        existing_extension_root=None,
        require_agent_authorization=False,
        require_host_authorization=False,
        host_input_hooks=None,
    ):
        if type(require_agent_authorization) is not bool:
            raise ValueError("Explicit agent authorization mode required")
        self.require_agent_authorization = require_agent_authorization
        if type(require_host_authorization) is not bool:
            raise ValueError("Explicit host authorization mode required")
        self.require_host_authorization = require_host_authorization
        self.root = pathlib.Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.host_token, self.ai_token = host_token, ai_token
        if not host_token or not ai_token or host_token == ai_token:
            raise ValueError("Distinct host and AI credentials required")
        self.profile_lease = ProfileLease(self.root)
        self.files = BrowserFiles(self.root / "files")
        self.file_permission_prepared = False
        self.chrome_path = chrome_path
        if display_mode not in ("x11", "native"):
            raise ValueError("An explicit x11 or native display mode is required")
        self.display_mode = display_mode
        self.extension_directory = (
            pathlib.Path(extension_directory) if extension_directory else None
        )
        self.chrome_args = list(chrome_args)
        self.existing_extension = (
            ExistingExtension(existing_extension_root)
            if existing_extension_root
            else None
        )
        self.personal_reference = None
        self.binding = None
        self.browser = None
        self.pending_launch = None
        self._pipe = None
        self.session = None
        self.http = None
        self.display = None
        self.lifecycle = asyncio.Lock()
        self.lifecycle_changes = 0
        self.viewers = {}
        self.window_viewers = set()
        self.window_frame = None
        self.window_frame_time = 0
        self.window_view = SharedViewer(self.open_window, self.close_window)
        self.window_stream = SharedViewer(
            self.open_window_stream, self.close_window_stream
        )
        self.window_stream_connections = set()
        self.live_drag = None
        self.drag_packets = asyncio.Lock()
        self.control = BrowserControl()
        self.handoff = None
        self.replays = WorkerReplayOperations(self)
        self.host_input = (
            WorkerHostInput(self, host_input_hooks)
            if host_input_hooks is not None
            else None
        )
        self.journal = self.root / "control.json"
        if self.journal.exists():
            saved = json.loads(self.journal.read_text())
            self.binding = saved["binding"]
            self.handoff = saved.get("handoff")
            self.personal_reference = saved.get("personalExtension")
            self.control.epoch = saved["controlEpoch"] + 1
            self.control.target_epoch = saved["targetEpoch"] + 1
            # Recovery never resumes old AI plans. A human explicitly restarts
            # the stopped browser and returns it after a fresh observation.
            self.control.controller = saved.get("controller")
            self.control.state = "error"
            self.control.error = "browser_restart_requires_observation"

    def isolated(self, root):
        """Create a sibling with its own profile, control state and journal.

        Share the host's HTTP client and extension lease directory. The host
        remains responsible for the lifetime of that client.
        """
        root = pathlib.Path(root)
        if root.resolve() == self.root.resolve():
            raise ValueError("Each isolated worker requires a separate root")
        child = type(self)(
            root,
            self.host_token,
            self.ai_token,
            chrome_path=self.chrome_path,
            display_mode=self.display_mode,
            extension_directory=self.extension_directory,
            chrome_args=self.chrome_args,
            existing_extension_root=(
                self.existing_extension.root if self.existing_extension else None
            ),
            require_agent_authorization=self.require_agent_authorization,
            require_host_authorization=self.require_host_authorization,
        )
        child.http = self.http
        return child

    def launch_options(self, action) -> LaunchOptions:
        """Hosts may customize managed launches without changing shared defaults."""
        return LaunchOptions()

    def save(self, *, controller=None, state=None):
        if self.binding is None:
            return
        value = {
            "binding": self.binding,
            "handoff": self.handoff,
            "personalExtension": self.personal_reference,
            **self.control.snapshot(),
        }
        if controller is not None:
            value["controller"] = controller
        if state is not None:
            value["state"] = state
        temporary = self.root / (".control-" + secrets.token_hex(8))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(value, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.journal)

    @staticmethod
    def validate_binding(binding):
        if not isinstance(binding, dict) or set(binding) != {
            "orgId",
            "userId",
            "sessionId",
        }:
            raise ControlError("invalid_browser_binding")
        if not all(
            isinstance(value, str) and 0 < len(value) <= 256
            for value in binding.values()
        ):
            raise ControlError("invalid_browser_binding")

    def bind(self, binding):
        self.validate_binding(binding)
        if self.binding is None:
            self.binding = binding.copy()
            self.save()
        elif self.binding != binding:
            raise ControlError("browser_profile_in_use")

    def profile_id(self):
        if self.personal_reference:
            return "personal-" + self.personal_reference["profileId"]
        return hashlib.sha256(
            json.dumps(
                {key: self.binding[key] for key in ("orgId", "userId")}, sort_keys=True
            ).encode()
        ).hexdigest()[:16]

    def require_host_assertion(self, before_effect):
        if self.require_host_authorization and before_effect is None:
            raise ControlError("browser_authorization_required")
        if before_effect is not None and not callable(before_effect):
            raise ControlError("invalid_browser_authorization")

    async def rebind(
        self,
        binding,
        previous_session,
        controller,
        *,
        before_effect=None,
        after_bind=None,
    ):
        """Move a profile only after the host verifies the old session ended."""
        self.require_host_assertion(before_effect)
        self.require_host_assertion(after_bind)
        binding = copy.deepcopy(binding)
        original_binding = copy.deepcopy(self.binding)
        self.validate_binding(binding)
        await check_effect_authorization(before_effect)
        if self.binding != original_binding:
            raise ControlError("browser_session_changed")
        if self.binding is None or self.binding == binding:
            self.bind(binding)
            await check_effect_authorization(after_bind)
            return
        if self.binding["sessionId"] != previous_session or any(
            self.binding[key] != binding.get(key) for key in ("orgId", "userId")
        ):
            raise ControlError("browser_profile_in_use")
        async with self.changing_lifecycle():
            await check_effect_authorization(before_effect)
            if self.binding != original_binding:
                raise ControlError("browser_session_changed")
            was_ai = self.control.state == "ai"
            if self.session and was_ai:
                self.save(controller=controller, state="pausing")
                await self.session.take(
                    controller,
                    self.control.epoch,
                    self.control.target_epoch,
                    **(
                        {"before_effect": before_effect}
                        if before_effect is not None
                        else {}
                    ),
                )
            await check_effect_authorization(before_effect)
            if self.binding != original_binding:
                raise ControlError("browser_session_changed")
            self.binding = binding.copy()
            self.handoff = None
            self.control.target_epoch += 1
            self.save()
            await check_effect_authorization(after_bind)
            # A human lease survives conversation changes. An AI lease can
            # move only after draining old commands and observing this page.
            if self.session and was_ai:
                await self.session.give_back(
                    controller,
                    self.control.epoch,
                    self.control.target_epoch,
                    **({"before_effect": after_bind} if after_bind is not None else {}),
                )
                self.save()

    @asynccontextmanager
    async def changing_lifecycle(self, *, require_idle_replay=False):
        if require_idle_replay and self.replays.active():
            raise ControlError("browser_replay_in_progress")
        self.lifecycle_changes += 1
        try:
            async with self.lifecycle:
                if not require_idle_replay:
                    await self.replays.drain()
                async with (
                    self.host_input.transition() if self.host_input else nullcontext()
                ):
                    yield
        finally:
            self.lifecycle_changes -= 1

    async def state(self, controller=None, *, before_effect=None):
        await check_effect_authorization(before_effect)
        if self.lifecycle_changes:
            # Closing/replacing a browser invalidates its driver before all
            # resources have drained. Status stays responsive and never queries
            # that retiring connection or presents it as ready for input.
            live = {
                **self.control.snapshot(),
                "state": "pausing",
                "activeTargetId": None,
                "tabs": [],
            }
            return self._state_reply(live, controller, [], is_transitioning=True)
        if self.live_drag and not self.live_drag["gesture"].task.done():
            # A drag owns the operation lock until release. Status reads use
            # its already observed target; they must not deadlock its next
            # acknowledged packet or refresh/select another target mid-press.
            snapshot = self.control.snapshot()
            return {
                **self.live_drag["state"],
                **{
                    key: snapshot[key]
                    for key in ("state", "controlEpoch", "targetEpoch", "error")
                },
                "isController": bool(
                    controller and snapshot["controller"] == controller
                ),
                "isHumanControlHeld": snapshot["controller"] is not None,
            }
        async with self.lifecycle:
            await check_effect_authorization(before_effect)
            return await self._current_state(controller, before_effect=before_effect)

    async def collect_downloads(self, *, before_effect=None):
        # A scan may hash new files and commit the same index as an upload.
        # Drain it under this browser's operation barrier even on cancellation.
        return await self.control.run(
            "ai",
            self.control.epoch,
            self.control.target_epoch,
            lambda: asyncio.to_thread(self.files.collect_downloads),
            observation=True,
            before_effect=before_effect,
        )

    async def _current_state(self, controller, *, before_effect=None):
        # A takeover can begin during disk I/O. Read the live page and control
        # epochs afterwards, never while holding a nested operation barrier.
        downloads = await self.collect_downloads(before_effect=before_effect)
        live = (
            await self.session.state(
                **(
                    {"before_effect": before_effect}
                    if before_effect is not None
                    else {}
                )
            )
            if self.session
            else {**self.control.snapshot(), "activeTargetId": None, "tabs": []}
        )
        reply = self._state_reply(live, controller, downloads)
        await check_effect_authorization(before_effect)
        return reply

    def _state_reply(self, live, controller, downloads, *, is_transitioning=False):
        return {
            "browserSessionId": self.browser["session_id"]
            if self.browser
            else "stopped-" + self.profile_id(),
            "profileId": self.profile_id(),
            "state": live["state"] if self.session or is_transitioning else "stopped",
            "controlEpoch": live["controlEpoch"],
            "targetEpoch": live["targetEpoch"],
            "isController": bool(controller and live["controller"] == controller),
            "isHumanControlHeld": live["controller"] is not None,
            "isHeadless": self.browser.get("headless")
            if self.browser
            else self.personal_reference.get("isHeadless")
            if self.personal_reference
            else True,
            "transport": self.browser.get("transport", "extension")
            if self.browser
            else "extension",
            "capabilities": {
                "managedCloseForSwitch": True,
                "managedStartWithEpochs": not is_transitioning
                and self._can_start_managed(controller),
                "authorizedPageLaunch": (
                    self.personal_reference is None
                    and (
                        self.browser is None
                        or self.browser.get("transport") in {"cdp", "extension"}
                    )
                ),
                "dragInput": True,
                "liveDragInput": bool(
                    self.session and self.display and not is_transitioning
                ),
                "liveDragSurfaces": (
                    (["page", "window"] if self.display else ["page"])
                    if self.session and not is_transitioning
                    else []
                ),
                "clipboardText": True,
                "selectionRead": True,
                "lifecycle": self.personal_reference is None,
                "fileTransfer": self.personal_reference is None,
                "existingExtension": self.existing_extension is not None,
                "existingExtensionEpochCheck": self.existing_extension is not None,
                "pageView": bool(self.session and not is_transitioning),
                "windowView": bool(
                    self.session and self.display and not is_transitioning
                ),
                "windowStream": bool(
                    self.session
                    and self.display
                    and not is_transitioning
                    and self._pipe is None
                    and WindowStream.available()
                ),
                "persistentProfile": True,
            },
            "activeTargetId": live["activeTargetId"],
            "tabs": live["tabs"],
            "error": live["error"],
            "personalExtension": self.personal_reference,
            "handoff": self.handoff,
            "dialog": live.get("dialog"),
            "fileChooser": live.get("fileChooser"),
            "downloads": downloads,
        }

    async def open_window(self):
        if not self.display or not self.browser or self.browser["headless"]:
            raise ControlError("browser_window_view_unavailable")
        view = WindowView(display=self.display.display)
        # RFB streams do not call capture(). Coordinates still use the actual
        # host-owned X display dimensions, never dimensions supplied by clients.
        view.width, view.height = self.display.width, self.display.height
        return view

    async def close_window(self, view):
        await view.close()
        self.window_frame = None

    async def open_window_stream(self):
        if not self.display or not self.browser or self.browser["headless"]:
            raise ControlError("browser_window_view_unavailable")
        if self._pipe is not None or not WindowStream.available():
            raise ControlError("browser_window_stream_unavailable")
        return await WindowStream(self.display.display).start()

    async def close_window_stream(self, stream):
        await stream.close()

    def check_window_stream(self, binding, controller, action):
        """Stream reads never claim a profile, resume AI or change the target."""
        self.validate_binding(binding)
        if binding != self.binding:
            raise ControlError("browser_session_changed")
        epoch, target_epoch = self.epochs(action)
        if epoch != self.control.epoch or target_epoch != self.control.target_epoch:
            raise ControlError("stale_browser_operation")
        viewer = action.get("viewerId")
        if not isinstance(viewer, str) or not viewer or len(viewer) > 128:
            raise ControlError("invalid_browser_viewer")
        owned = controller + ":" + viewer
        if (
            self.lifecycle_changes
            or not self.session
            or owned not in self.window_viewers
        ):
            raise ControlError("browser_viewer_not_attached")
        self.viewers[owned] = time.monotonic()
        return owned

    @staticmethod
    def surface(action):
        surface = action.get("surface", "page")
        if surface not in ("page", "window"):
            raise ControlError("invalid_browser_surface")
        return surface

    async def capture_window(self, viewer, epoch, target_epoch, *, before_effect=None):
        async def capture():
            if viewer not in self.window_viewers:
                raise ControlError("browser_viewer_not_attached")
            view = await self.window_view.attach(viewer, before_effect=before_effect)
            self.control._authorize("ai", epoch, target_epoch, True)
            key = (self.control.epoch, self.control.target_epoch)
            if (
                self.window_frame is None
                or self.window_frame["controlEpoch"] != key[0]
                or self.window_frame["targetEpoch"] != key[1]
                or time.monotonic() - self.window_frame_time > 0.25
            ):
                captured = await view.capture()
                await check_effect_authorization(before_effect)
                self.control._authorize("ai", epoch, target_epoch, True)
                if viewer not in self.window_viewers:
                    raise ControlError("browser_viewer_not_attached")
                self.window_frame = {
                    **captured,
                    "controlEpoch": key[0],
                    "targetEpoch": key[1],
                    "surface": "window",
                }
                self.window_frame_time = time.monotonic()
            return self.window_frame

        return await self.control.run(
            "ai",
            epoch,
            target_epoch,
            capture,
            observation=True,
            before_effect=before_effect,
        )

    async def input_window(
        self, controller, epoch, target_epoch, event, *, before_effect=None
    ):
        async def perform():
            await self.session._connect_page()
            if not self.window_viewers:
                raise ControlError("browser_viewer_not_attached")
            view = await self.window_view.attach(
                next(iter(self.window_viewers)), before_effect=before_effect
            )
            self.control._authorize(controller, epoch, target_epoch, False)
            if not await view.input(event):
                raise ControlError("invalid_browser_input")
            self.window_frame = None

        await self.control.run(
            controller, epoch, target_epoch, perform, before_effect=before_effect
        )
        await self.session.follow_foreground(
            controller,
            epoch,
            target_epoch,
            **({"before_effect": before_effect} if before_effect is not None else {}),
        )

    async def input_live_drag(
        self,
        controller,
        epoch,
        target_epoch,
        event,
        *,
        surface="window",
        before_effect=None,
    ):
        # Reject concurrent packets rather than queueing positions that may
        # outlive their sender. Preparation also belongs to this guard.
        if self.drag_packets.locked():
            raise ControlError("browser_drag_packet_in_progress")
        async with self.drag_packets:
            await check_effect_authorization(before_effect)
            return await self._input_live_drag(
                controller,
                epoch,
                target_epoch,
                event,
                surface=surface,
                before_effect=before_effect,
            )

    async def _input_live_drag(
        self, controller, epoch, target_epoch, event, *, surface, before_effect=None
    ):
        if not isinstance(event, dict) or set(event) != {
            "kind",
            "phase",
            "gestureId",
            "sequence",
            "viewerId",
            "x",
            "y",
        }:
            raise ControlError("invalid_browser_drag_packet")
        phase, identity, sequence = (
            event["phase"],
            event["gestureId"],
            event["sequence"],
        )
        if (
            phase not in ("begin", "move", "end", "cancel")
            or not isinstance(identity, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{16,64}", identity)
            or type(sequence) is not int
            or not 0 <= sequence <= 4096
            or not isinstance(event["viewerId"], str)
            or not event["viewerId"]
        ):
            raise ControlError("invalid_browser_drag_packet")
        owned = controller + ":" + event["viewerId"]
        if (
            owned not in (self.window_viewers if surface == "window" else self.viewers)
            or not self.session
            or self.lifecycle_changes
        ):
            raise ControlError("browser_viewer_not_attached")
        self.control._authorize(controller, epoch, target_epoch, False)
        if phase == "begin":
            if self.live_drag and not self.live_drag["gesture"].task.done():
                raise ControlError("browser_drag_in_progress")
            view = (
                await self.window_view.attach(owned, before_effect=before_effect)
                if surface == "window"
                else await self.session.drag_view(
                    owned,
                    controller,
                    epoch,
                    target_epoch,
                    **(
                        {"before_effect": before_effect}
                        if before_effect is not None
                        else {}
                    ),
                )
            )
        else:
            context = self.live_drag
            if not context or (
                context["id"],
                context["viewer"],
                context["controller"],
                context["epoch"],
                context["targetEpoch"],
                context["surface"],
            ) != (identity, owned, controller, epoch, target_epoch, surface):
                raise ControlError("browser_drag_changed")
            view = context["view"]
        points = drag_points(
            {"points": [{"x": event["x"], "y": event["y"]}] * 2},
            view.width,
            view.height,
        )
        if points is None:
            raise ControlError("invalid_browser_input")
        if phase == "begin":
            if sequence != 0:
                raise ControlError("invalid_browser_drag_sequence")
            if self.live_drag:
                if not self.live_drag["gesture"].task.done():
                    raise ControlError("browser_drag_in_progress")
                await self.live_drag["gesture"].close()
                self.live_drag = None
            state = await self.state(controller, before_effect=before_effect)
            if owned not in self.viewers or (
                owned not in self.window_viewers
                if surface == "window"
                else owned not in self.session._viewers
            ):
                raise ControlError("browser_viewer_not_attached")
            gesture = LiveDrag(
                self.control,
                controller,
                epoch,
                target_epoch,
                view,
                points[0],
                on_finish=self.save,
            )
            self.live_drag = {
                "gesture": gesture,
                "state": state,
                "id": identity,
                "viewer": owned,
                "sequence": 0,
                "controller": controller,
                "epoch": epoch,
                "targetEpoch": target_epoch,
                "surface": surface,
                "view": view,
            }
            await gesture.start(before_effect=before_effect)
        else:
            if sequence != context["sequence"] + 1:
                raise ControlError("invalid_browser_drag_sequence")
            # Consume a sequence before awaiting its native acknowledgement.
            # A disconnected caller cannot replay a packet already sent.
            context["sequence"] = sequence
            await context["gesture"].send(phase, points[0], before_effect=before_effect)
            if phase in ("end", "cancel"):
                self.live_drag = None
                if (
                    self.control.state == "human"
                    and self.control.controller == controller
                ):
                    await self.session.follow_foreground(
                        controller,
                        self.control.epoch,
                        self.control.target_epoch,
                        **(
                            {"before_effect": before_effect}
                            if before_effect is not None
                            else {}
                        ),
                    )
        self.viewers[owned] = time.monotonic()
        self.session.invalidate_frame()
        self.window_frame = None
        return {"session": await self.state(controller, before_effect=before_effect)}

    async def close_live_drag(self, viewer=None):
        context = self.live_drag
        if context and (viewer is None or context["viewer"] == viewer):
            await context["gesture"].close()
            if self.live_drag is context:
                self.live_drag = None

    def _can_start_managed(self, controller):
        return bool(
            controller
            and controller != "ai"
            and self.control.state in {"ai", "human"}
            and self.control.controller in (None, controller)
            and self.session is None
            and self.browser is None
            and self.pending_launch is None
            and self.personal_reference is None
        )

    async def _authorize_lifecycle_cleanup(self, actor, before_effect):
        if actor != "ai":
            self.require_host_assertion(before_effect)
        elif self.require_agent_authorization and before_effect is None:
            raise ControlError("browser_authorization_required")
        # Preserve ordinary AI assertions at their original lifecycle barrier.
        # A replay/input retirement is itself an effect, so authorize it first.
        if (
            actor != "ai"
            or self.replays.active()
            or (self.host_input is not None and self.host_input.leases)
        ):
            await check_effect_authorization(before_effect)

    async def start(self, action, actor, *, before_effect=None):
        await self._authorize_lifecycle_cleanup(actor, before_effect)
        requested_epochs = (
            self.epochs(action)
            if actor != "ai" and ("controlEpoch" in action or "targetEpoch" in action)
            else None
        )
        async with self.changing_lifecycle():
            if requested_epochs is not None:
                if requested_epochs != (self.control.epoch, self.control.target_epoch):
                    raise ControlError("stale_browser_operation")
                if not self._can_start_managed(actor):
                    raise ControlError("browser_managed_start_unavailable")
            if not isinstance(action.get("isHeadless"), bool) or action.get(
                "transport", "extension"
            ) not in {"cdp", "extension"}:
                raise ControlError("explicit_browser_launch_mode_required")
            if actor != "ai":
                await self.control.take(actor, before_effect=before_effect)
                self.save(state="pausing")
            original = self.control.snapshot()
            await check_effect_authorization(before_effect)
            if self.control.snapshot() != original:
                raise ControlError("stale_browser_operation")
            await self._start_browser(
                action,
                actor,
                **(
                    {"before_effect": before_effect}
                    if before_effect is not None
                    else {}
                ),
            )

    async def _start_browser(self, action, actor, *, before_effect=None):
        if self.personal_reference is not None:
            raise ControlError("browser_existing_extension_requires_disconnect")
        is_headless, transport = (
            action.get("isHeadless"),
            action.get("transport", "extension"),
        )
        if not isinstance(is_headless, bool) or transport not in (
            "cdp",
            "extension",
        ):
            raise ControlError("explicit_browser_launch_mode_required")
        if actor == "ai" and self.control.state != "ai":
            raise ControlError(
                "browser_control_held_by_user"
                if self.control.controller is not None
                else self.control.error or "browser_control_held_by_user"
            )
        if actor != "ai" and self.control.controller not in (None, actor):
            raise ControlError("browser_control_not_owned")
        original = self.control.snapshot()

        async def current():
            await check_effect_authorization(before_effect)
            if self.control.snapshot() != original:
                raise ControlError("stale_browser_operation")

        await current()
        if self.session:
            if (
                self.browser["headless"] != is_headless
                or self.browser["transport"] != transport
            ):
                raise ControlError("browser_restart_required")
            return
        options = self.launch_options(action)
        if options.private_cdp and (
            transport != "cdp" or self.pending_launch or self._pipe
        ):
            raise ControlError("private_browser_launch_required")
        extra_args = [*self.chrome_args, *options.chrome_args]
        if options.private_cdp and any(
            arg.lstrip("-").partition("=")[0].lower() == "user-data-dir"
            for arg in extra_args
        ):
            raise ControlError("managed_browser_profile_override")
        width, height = options.size
        if not is_headless and self.display_mode == "x11":
            if os.name == "nt":
                raise ControlError("managed_window_view_requires_linux")
            if self.display is None:
                self.display = XDisplay(
                    width=width, height=height, private=options.private_cdp
                )
                await self.display.start()
        await current()
        profile = self.root / "chrome"
        profile.mkdir(exist_ok=True)
        if not self.pending_launch:
            try:
                self.profile_lease.prepare(profile)
            except RuntimeError as error:
                raise ControlError(str(error)) from None
        arguments = {
            "headless": is_headless,
            "transport": transport,
            "chrome_path": self.chrome_path,
            "silent_stderr": True,
            "stealth": options.stealth,
            "extra_args": extra_args,
        }
        if options.timezone:
            arguments["timezone"] = options.timezone
        if options.locale:
            arguments["locale"] = options.locale
        if self.display is not None:
            arguments["display"] = self.display.display
        if not is_headless:
            arguments["extra_args"] += [
                f"--window-size={width},{height}",
                "--start-maximized",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
            ]
        native_keychain = (
            sys.platform == "darwin"
            and self.profile_lease.use_macos_keychain(
                profile,
                private_cdp=options.private_cdp,
                extra_args=arguments["extra_args"],
            )
        )
        if transport == "extension":
            arguments["user_data_dir"] = str(profile)
            identity = (
                self.extension_directory / "identity.json"
                if self.extension_directory
                else None
            )
            if identity is not None and identity.exists():
                installed_identity = json.loads(identity.read_text())
                try:
                    await current()
                    await prepare_managed_extension_profile(
                        str(profile),
                        extension_id=installed_identity["id"],
                        minimum_version=installed_identity["version"],
                        chrome_path=self.chrome_path,
                        extra_args=arguments["extra_args"],
                    )
                    await current()
                    if not self.file_permission_prepared:
                        await configure_managed_extension_file_access(
                            str(profile),
                            extension_id=installed_identity["id"],
                            enabled=True,
                            chrome_path=self.chrome_path,
                            extra_args=arguments["extra_args"],
                        )
                        self.file_permission_prepared = True
                        await current()
                except ControlError as error:
                    diagnostic = self.root / "launch-failure.json"
                    diagnostic.write_text(
                        json.dumps(error.details or {"error_code": error.code})
                    )
                    diagnostic.chmod(0o600)
                    raise
        else:
            arguments["profile"] = str(profile)
            # Both transports own the same Chrome profile. CDP must retain the
            # managed extension and its policy updates for a later mode change.
            arguments["override_default_args"] = {
                "--remote-allow-origins": None,
                "--disable-extensions": None,
                "--disable-background-networking": None,
            }
            if native_keychain:
                arguments["override_default_args"]["--use-mock-keychain"] = None
        await current()
        if self.pending_launch:
            # Explicitly reconnect an owned late launch. Never start a
            # second Chrome or replay an uncertain browser input.
            connected = await browser_connect(transport=transport)
            if (
                not connected.get("connected")
                or connected.get("owner") != "adb"
                or connected.get("pid") != self.pending_launch.get("pid")
                or pathlib.Path(connected.get("user_data_dir", "")).resolve()
                != profile.resolve()
                or bool(connected.get("headless")) != is_headless
            ):
                raise ControlError("managed_browser_reconnect_required")
            launched = connected
        else:
            self.files.configure_managed_profile(profile)
            if options.private_cdp:
                try:
                    self._pipe = await ChromePipe.start(
                        profile,
                        chrome_path=self.chrome_path,
                        headless=is_headless,
                        extra_args=arguments["extra_args"],
                        stealth=options.stealth,
                        override_default_args=arguments["override_default_args"],
                        locale=options.locale,
                        display=arguments.get("display"),
                    )
                except BaseException as exc:
                    if self.display:
                        await self.display.close()
                        self.display = None
                    if not isinstance(exc, Exception):
                        raise
                    raise ControlError("browser_start_failed") from exc
                launched = self._pipe.identity()
            else:
                launched = await asyncio.to_thread(browser_start, **arguments)
        if "error" in launched:
            diagnostic = self.root / "launch-failure.json"
            diagnostic.write_text(
                json.dumps(
                    {
                        key: launched.get(key)
                        for key in (
                            "error",
                            "error_code",
                            "pid",
                            "launch_token",
                            "started",
                        )
                    }
                )
            )
            diagnostic.chmod(0o600)
            if (
                launched.get("started")
                and launched.get("launch_token")
                and launched.get("pid")
            ):
                self.pending_launch = launched
            if self.display:
                await self.display.close()
                self.display = None
            raise ControlError(
                "browser_extension_not_ready"
                if transport == "extension"
                else "browser_start_failed"
            )
        self.browser = {**launched, "headless": is_headless, "transport": transport}
        self.pending_launch = None
        try:
            await current()
        except BaseException:
            # The owned launch may have happened. Retain its identity for
            # explicit cleanup/recovery and never acknowledge it as Ready.
            self.control.state = "error"
            self.control.error = "browser_restart_requires_observation"
            self.save()
            raise
        if self._pipe:
            client = self._pipe.client
        elif transport == "extension":
            client = await connect_extension(launched["session_id"])
        else:
            client = await connect_browser(session_id=launched["session_id"])
        self.session = BrowserSession(
            client, self.http, control=self.control, files=self.files, options=options
        )
        try:
            await current()
        except BaseException:
            self.control.state = "error"
            self.control.error = "browser_restart_requires_observation"
            self.save()
            raise
        if not is_headless:
            page = await self.session._connect_page()
            await current()
            await page.call("Page.bringToFront")
        if self.control.state == "error" and actor != "ai":
            self.control.state = "human"
            self.control.controller = actor
        self.control.epoch += 1
        self.save()

    async def _stop_browser(self):
        await self.close_live_drag()
        for viewer in list(self.window_viewers):
            await self.window_stream.detach(viewer)
            await self.window_view.detach(viewer)
        if self.session:
            await self.session.close()
            await self.session.browser.close()
        self.session = None
        self.viewers.clear()
        self.window_viewers.clear()
        self.window_frame = None
        record = self.browser or self.pending_launch
        if self._pipe:
            await self._pipe.stop()
            self._pipe = None
        elif record and not record.get("external_attachment"):
            session_id = record.get("session_id")
            if not session_id:
                raise ControlError("managed_browser_reconnect_required")
            result = await asyncio.to_thread(browser_stop, session_id=session_id)
            if result.get("stopped") is not True:
                self.pending_launch = record
                raise ControlError("browser_stop_uncertain")
        self.browser = None
        self.pending_launch = None
        if self.existing_extension:
            self.existing_extension.close()
        if self.display:
            await self.display.close()
            self.display = None

    def _require_recording_saved_for_switch(self):
        recording = self.session._recording if self.session else None
        if recording and recording.phase == "storage-unknown":
            raise ControlError("browser_recording_write_unconfirmed")
        if recording and recording.phase != "saved":
            raise ControlError("browser_recording_pending")

    async def lifecycle_action(self, actor, action, *, before_effect=None):
        await self._authorize_lifecycle_cleanup(actor, before_effect)
        if self.personal_reference is not None:
            raise ControlError("browser_existing_extension_requires_disconnect")
        kind = action.get("kind")
        switch_close = kind == "close-managed-for-switch"
        if kind == "restart":
            if action.get("acknowledgeStateLoss") is not True:
                raise ControlError("browser_restart_acknowledgement_required")
            if type(action.get("isHeadless")) is not bool or action.get(
                "transport"
            ) not in ("extension", "cdp"):
                raise ControlError("explicit_browser_launch_mode_required")
        epoch, target_epoch = self.epochs(action)
        if self.live_drag and not self.live_drag["gesture"].task.done():
            if switch_close:
                self.control._authorize(actor, epoch, target_epoch, False)
                raise ControlError("browser_drag_in_progress")
            # Accept the original lifecycle intent, then drain its own input.
            # The cancellation fences coordinates without invalidating that
            # same Stop/Restart intent or accepting another ownership change.
            self.control._authorize(actor, epoch, target_epoch, False)
            await check_effect_authorization(before_effect)
            self.control._authorize(actor, epoch, target_epoch, False)
            await self.close_live_drag()
            if self.control.target_epoch != target_epoch or self.control.epoch not in (
                epoch,
                epoch + 1,
            ):
                raise ControlError("stale_browser_operation")
            epoch = self.control.epoch
            self.control._authorize(actor, epoch, target_epoch, False)
        async with self.changing_lifecycle(require_idle_replay=switch_close):

            async def perform():
                if switch_close:
                    self._require_recording_saved_for_switch()
                # Fence queued coordinates before closing any browser resource.
                # Recovery never resumes plans from before this transition.
                self.control.epoch += 1
                self.control.target_epoch += 1
                self.handoff = None
                self.save(state="error")
                try:
                    await self._stop_browser()
                    if kind == "restart":
                        original = self.control.snapshot()
                        await check_effect_authorization(before_effect)
                        if self.control.snapshot() != original:
                            raise ControlError("stale_browser_operation")
                        await self._start_browser(
                            action,
                            actor,
                            **(
                                {"before_effect": before_effect}
                                if before_effect is not None
                                else {}
                            ),
                        )
                except BaseException:
                    if self.control.state == "ai":
                        self.control.state = "error"
                    self.control.error = "browser_restart_requires_observation"
                    self.save()
                    raise
                self.save()

            await self.control.run(
                actor, epoch, target_epoch, perform, before_effect=before_effect
            )
        reply = {
            "session": await self.state(
                actor if actor != "ai" else None, before_effect=before_effect
            )
        }
        if kind == "restart" and self.session:
            reply["observation"] = await self.session.observe(
                self.control.epoch,
                self.control.target_epoch,
                before_effect=before_effect,
            )
        return reply

    async def give_back(self, controller, action, *, before_effect=None):
        self.require_host_assertion(before_effect)
        await check_effect_authorization(before_effect)
        await self.replays.drain()
        async with self.host_input.transition() if self.host_input else nullcontext():
            return await self._give_back(
                controller, action, before_effect=before_effect
            )

    async def _give_back(self, controller, action, *, before_effect=None):
        epoch, target_epoch = self.epochs(action)
        note = action.get("note")
        if note is not None and (not isinstance(note, str) or len(note) > 2000):
            raise ControlError("invalid_browser_handoff_note")
        if self.session:
            _, observation = await self.session.give_back(
                controller,
                epoch,
                target_epoch,
                **(
                    {"before_effect": before_effect}
                    if before_effect is not None
                    else {}
                ),
            )
        else:
            if self.browser or self.pending_launch or self.display:
                raise ControlError("managed_browser_reconnect_required")
            if epoch != self.control.epoch or target_epoch != self.control.target_epoch:
                raise ControlError("stale_browser_operation")

            async def observe_stopped():
                return {
                    "stopped": True,
                    "profileId": self.profile_id(),
                    "activeTargetId": None,
                    "tabs": [],
                }

            _, observation = await self.control.give_back(
                controller, observe_stopped, before_effect=before_effect
            )
        self.handoff = {
            "controlEpoch": self.control.epoch,
            "note": note or "",
            "returnedAt": time.time(),
        }
        self.save()
        return {
            "session": await self.state(controller, before_effect=before_effect),
            "observation": observation,
        }

    @staticmethod
    def epochs(action):
        return agent_epochs(action)

    async def prepare_native_window(self, controller, action, *, before_effect=None):
        """Describe only the selected, human-owned native window for the UI helper."""
        if set(action) != {"kind", "targetId", "controlEpoch", "targetEpoch"}:
            raise ControlError("invalid_browser_action")
        if sys.platform != "win32" or self.display_mode != "native":
            raise ControlError("native_window_not_supported")
        if not self.session or not self.browser or self.browser.get("headless") is True:
            raise ControlError("native_window_not_available")
        epoch, target_epoch = self.epochs(action)

        async def prepare():
            if action["targetId"] != self.session.target_id:
                raise ControlError("stale_browser_operation")
            record = self.browser
            try:
                pid = (
                    await self.existing_extension.native_process_id(
                        self.personal_reference
                    )
                    if record.get("external_attachment")
                    else record.get("pid")
                )
                identity = process_identity(pid)
            except NativeWindowError as error:
                raise ControlError(str(error), details=error.details) from None
            page = await self.session._connect_page()
            await check_effect_authorization(before_effect)
            self.control._authorize(controller, epoch, target_epoch, False)
            await page.call("Page.bringToFront")
            title = await page.js("document.title")
            await check_effect_authorization(before_effect)
            if not isinstance(title, str) or len(title) > 4096:
                raise ControlError("native_window_target_unavailable")
            return {"process": identity, "title": title}

        descriptor = await self.control.run(
            controller, epoch, target_epoch, prepare, before_effect=before_effect
        )
        return {
            "session": await self.state(controller, before_effect=before_effect),
            "nativeWindow": descriptor,
        }

    async def invoke(
        self, controller, action, *, before_effect=None, recording_hooks=None
    ):
        # Context-changing operations drain BEFORE their existing control lock.
        # Never nest cleanup_input in control.run, or detach its original page
        # while a held-input journal is still awaiting release.
        self.require_host_assertion(before_effect)
        await check_effect_authorization(before_effect)
        action = copy.deepcopy(action)
        kind = action.get("kind")
        if kind in {
            "take",
            "return",
            "start",
            "stop",
            "restart",
            "navigate",
            "reload",
            "back",
            "forward",
            "new-tab",
            "select-tab",
            "close-tab",
        }:
            await self.replays.drain()
        elif self.replays.active() and kind not in {
            "state",
            "frame",
            "record-status",
            "attach",
            "detach",
        }:
            raise ControlError("browser_replay_in_progress")
        context = (
            self.host_input.transition()
            if self.host_input
            and action.get("kind")
            not in {"host-input", "state", "frame", "record-status"}
            else nullcontext()
        )
        async with context:
            return await self._invoke(
                controller,
                action,
                before_effect=before_effect,
                recording_hooks=recording_hooks,
            )

    async def _invoke(
        self, controller, action, *, before_effect=None, recording_hooks=None
    ):
        self.require_host_assertion(before_effect)
        action = copy.deepcopy(action)
        await check_effect_authorization(before_effect)
        authorization = (
            {"before_effect": before_effect} if before_effect is not None else {}
        )
        kind = action.get("kind")
        extra = {}
        if kind == "prepare-native-window":
            return await self.prepare_native_window(controller, action, **authorization)
        if kind == "host-input":
            if self.host_input is None:
                raise ControlError("browser_input_journal_required")
            if set(action) != {
                "kind",
                "viewerId",
                "event",
                "controlEpoch",
                "targetEpoch",
            }:
                raise ControlError("invalid_browser_request")
            epoch, target_epoch = self.epochs(action)
            await self.host_input.perform(
                controller,
                action["viewerId"],
                epoch,
                target_epoch,
                action["event"],
                before_effect=before_effect,
            )
        elif kind == "state":
            pass
        elif kind == "inspect-existing-extension":
            if self.existing_extension is None:
                raise ControlError("browser_existing_extension_not_supported")
            extra.update(await self.existing_extension.inspect())
        elif kind == "connect-existing-extension":
            if self.existing_extension is None:
                raise ControlError("browser_existing_extension_not_supported")
            expected = {
                "sessionId": action.get("sessionId"),
                "profileId": action.get("profileId"),
            }
            if any(
                not isinstance(value, str) or not value or len(value) > 220
                for value in expected.values()
            ):
                raise ControlError("invalid_browser_request")
            requested_epochs = (
                self.epochs(action)
                if "controlEpoch" in action or "targetEpoch" in action
                else None
            )
            async with self.changing_lifecycle(require_idle_replay=True):
                # A current action can become stale while waiting for an earlier
                # lifecycle command. Compare before taking control or touching Chrome.
                if requested_epochs is not None and requested_epochs != (
                    self.control.epoch,
                    self.control.target_epoch,
                ):
                    raise ControlError("stale_browser_operation")
                if self.session or self.browser or self.pending_launch:
                    raise ControlError("browser_restart_required")
                if self.personal_reference is not None and any(
                    self.personal_reference[key] != value
                    for key, value in expected.items()
                ):
                    raise ControlError("browser_existing_extension_changed")
                await self.control.take(controller, **authorization)
                self.control.epoch += 1
                self.control.target_epoch += 1
                self.save(state="pausing")
                attach_scope = self.control.snapshot()
                await check_effect_authorization(before_effect)
                if self.control.snapshot() != attach_scope:
                    raise ControlError("stale_browser_operation")
                client, reference = await self.existing_extension.connect(expected)
                self.personal_reference = reference
                self.browser = {
                    "session_id": reference["sessionId"],
                    "headless": reference["isHeadless"],
                    "transport": "extension",
                    "external_attachment": True,
                }
                self.session = BrowserSession(client, self.http, control=self.control)
                self.save()
                page = await self.session._connect_page()
                await check_effect_authorization(before_effect)
                await page.call("Page.bringToFront")
        elif kind == "disconnect-existing-extension":
            if self.existing_extension is None or self.personal_reference is None:
                raise ControlError("browser_existing_extension_not_supported")
            epoch, target_epoch = self.epochs(action)
            async with self.changing_lifecycle(require_idle_replay=True):
                if (
                    epoch != self.control.epoch
                    or target_epoch != self.control.target_epoch
                ):
                    raise ControlError("stale_browser_operation")
                if self.session is None and self.control.state == "error":
                    # A crashed worker can retain the personal identity with
                    # no live driver or human controller. The authenticated
                    # host may explicitly take its stopped lease to disconnect
                    # that reference; it never starts or switches Chrome.
                    await self.control.take(controller, **authorization)
                    epoch = self.control.epoch
                    self.save()

                async def disconnect():
                    self._require_recording_saved_for_switch()
                    self.control.epoch += 1
                    self.control.target_epoch += 1
                    await self._stop_browser()
                    self.personal_reference = None
                    self.save()

                await self.control.run(
                    controller, epoch, target_epoch, disconnect, **authorization
                )
        elif kind == "start":
            await self.start(action, controller, **authorization)
        elif kind in ("stop", "restart", "close-managed-for-switch"):
            return await self.lifecycle_action(controller, action, **authorization)
        elif kind == "return":
            return await self.give_back(controller, action, **authorization)
        elif kind in ("attach", "detach"):
            viewer = action.get("viewerId")
            if not isinstance(viewer, str) or len(viewer) > 128:
                raise ControlError("invalid_browser_viewer")
            owned = controller + ":" + viewer
            if self.session:
                if kind == "attach":
                    await self.close_live_drag(owned)
                    await check_effect_authorization(before_effect)
                    if self.surface(action) == "window":
                        await self.session.detach(owned)
                        await self.window_view.attach(owned, **authorization)
                        self.window_viewers.add(owned)
                    else:
                        self.window_viewers.discard(owned)
                        await self.window_stream.detach(owned)
                        await self.window_view.detach(owned)
                        await self.session.attach(owned, **authorization)
                    self.viewers[owned] = time.monotonic()
                else:
                    self.viewers.pop(owned, None)
                    self.window_viewers.discard(owned)
                    await self.close_live_drag(owned)
                    await self.window_stream.detach(owned)
                    await self.window_view.detach(owned)
                    await self.session.detach(owned)
        else:
            if not self.session:
                raise ControlError("browser_not_started")
            epoch, target_epoch = self.epochs(action)
            if kind == "take":
                # Persist the intent before allowing the async drain to run.
                # A crash during takeover therefore cannot restore AI control.
                if (
                    epoch != self.control.epoch
                    or target_epoch != self.control.target_epoch
                ):
                    raise ControlError("stale_browser_operation")
                if self.control.controller not in (None, controller):
                    raise ControlError("browser_control_not_owned")
                if self.control.state not in ("ai", "error", "human"):
                    raise ControlError("browser_control_transfer_in_progress")
                self.save(controller=controller, state="pausing")
                await self.session.take(
                    controller, epoch, target_epoch, **authorization
                )
            elif kind in ("record-start", "record-stop", "record-status"):
                hooks = recording_hooks or {}
                if kind == "record-start":
                    if set(action) - {
                        "kind",
                        "recordingId",
                        "privacy",
                        "controlEpoch",
                        "targetEpoch",
                    }:
                        raise ControlError("invalid_browser_request")
                    extra["recording"] = await self.session.start_recording(
                        controller,
                        epoch,
                        target_epoch,
                        action.get("recordingId"),
                        before_effect=before_effect,
                        authorize_frame=hooks.get("frame"),
                        before_read=hooks.get("read"),
                        persist=hooks.get("persist"),
                        reconcile=hooks.get("reconcile"),
                        privacy=action.get("privacy"),
                        event_sink=hooks.get("event_sink"),
                    )
                else:
                    options = (
                        {"generateSteps", "name"} if kind == "record-stop" else set()
                    )
                    if (
                        set(action)
                        - options
                        - {
                            "kind",
                            "recordingId",
                            "controlEpoch",
                            "targetEpoch",
                        }
                    ):
                        raise ControlError("invalid_browser_request")
                    active = self.session._recording
                    if (
                        not active
                        or action.get("recordingId") != active.capture.recording_id
                    ):
                        raise ControlError("browser_recording_not_started")
                    if kind == "record-stop":
                        extra["recording"] = await self.session.stop_recording(
                            controller,
                            epoch,
                            target_epoch,
                            before_effect=before_effect,
                            before_read=hooks.get("read"),
                            reconcile=hooks.get("reconcile"),
                            generate_steps=action.get("generateSteps", True),
                            skill_name=action.get("name"),
                        )
                    else:
                        extra["recording"] = await self.session.recording_status(
                            controller, epoch, target_epoch, before_effect=before_effect
                        )
            elif kind == "observe":
                extra["observation"] = await self.session.observe(
                    epoch, target_epoch, **authorization
                )
            elif kind == "open-authorized-page":
                if self.personal_reference is not None or self.browser[
                    "transport"
                ] not in {"cdp", "extension"}:
                    raise ControlError("browser_authorized_page_not_supported")
                if set(action) != {
                    "kind",
                    "url",
                    "cookie",
                    "controlEpoch",
                    "targetEpoch",
                }:
                    raise ControlError("invalid_browser_authorized_page")
                await self.session.open_authorized_page(
                    controller,
                    epoch,
                    target_epoch,
                    action["url"],
                    action["cookie"],
                    **authorization,
                )
            elif kind == "window-stream":
                async with self.lifecycle:
                    owned = self.check_window_stream(self.binding, controller, action)
                    stream = await self.window_stream.attach(owned, **authorization)
                    extra["stream"] = {
                        "protocol": "rfb",
                        "isViewOnly": True,
                        "password": stream.password,
                    }
            elif kind == "frame":
                owned = controller + ":" + str(action.get("viewerId"))
                if owned not in self.viewers:
                    raise ControlError("browser_viewer_not_attached")
                self.viewers[owned] = time.monotonic()
                if self.surface(action) == "window":
                    extra["frame"] = await self.capture_window(
                        owned, epoch, target_epoch, **authorization
                    )
                else:
                    extra["frame"] = {
                        **await self.session.frame(
                            owned,
                            epoch,
                            target_epoch,
                            during_drag=bool(
                                self.live_drag and self.live_drag["surface"] == "page"
                            ),
                            **authorization,
                        ),
                        "surface": "page",
                    }
            elif (
                kind == "input"
                and isinstance(action.get("input"), dict)
                and action["input"].get("kind") == "copy-selection"
            ):
                extra["selection"] = await self.session.selection(
                    controller, epoch, target_epoch, **authorization
                )
            elif (
                kind == "input"
                and isinstance(action.get("input"), dict)
                and action["input"].get("kind") == "drag-stream"
            ):
                return await self.input_live_drag(
                    controller,
                    epoch,
                    target_epoch,
                    action["input"],
                    surface=self.surface(action),
                    **authorization,
                )
            elif kind == "input" and self.surface(action) == "window":
                await self.input_window(
                    controller, epoch, target_epoch, action["input"], **authorization
                )
            else:
                result = await self.session.action(
                    controller, epoch, target_epoch, action, **authorization
                )
                if result is not None:
                    extra["result"] = result
            self.save()
        reply = {"session": await self.state(controller, **authorization), **extra}
        await check_effect_authorization(before_effect)
        return reply

    async def agent(self, action, *, before_effect=None):
        """Run a host-bound invocation; tool arguments never supply its guard.

        Managed hosts require a fresh callback on every call. It runs inside
        the public input/lifecycle barrier, not just before an HTTP forwarding
        wait. The callback supplies no browser ownership or native identity.
        """
        if self.replays.active() and action.get("kind") != "state":
            raise ControlError("browser_replay_in_progress")
        action = copy.deepcopy(action)
        if self.require_agent_authorization and before_effect is None:
            raise ControlError("browser_authorization_required")
        if before_effect is not None and not callable(before_effect):
            raise ControlError("invalid_browser_authorization")
        kind = action.get("kind")
        if kind in ("stop", "restart"):
            return await self.lifecycle_action(
                "ai", action, before_effect=before_effect
            )
        if kind == "start":
            await self.start(action, "ai", before_effect=before_effect)
            return {"session": await self.state(before_effect=before_effect)}
        if kind == "state" or (kind == "observe" and not self.session):
            async with self.lifecycle:
                return {
                    "session": await self._current_state(
                        None, before_effect=before_effect
                    )
                }
        if not self.session:
            raise ControlError("browser_not_started")
        # The observe tool intentionally discovers the current target/version.
        # It does not refresh stale versions supplied for an action.
        if kind == "observe" and not {"controlEpoch", "targetEpoch"} & action.keys():
            async with self.lifecycle:
                if not self.session:
                    raise ControlError("browser_not_started")
                # Only the final observation needs the download index.
                state = await self.session.state(before_effect=before_effect)
                epoch, target_epoch = state["controlEpoch"], state["targetEpoch"]
        else:
            epoch, target_epoch = self.epochs(action)
        if kind == "observe":
            observation = await self.session.observe(
                epoch, target_epoch, before_effect=before_effect
            )
            current = await self.state(before_effect=before_effect)
            if (
                current["controlEpoch"] != epoch
                or current["targetEpoch"] != observation["frame"]["targetEpoch"]
            ):
                raise ControlError("stale_browser_operation")
            return {"session": current, "observation": observation}
        if kind == "command":
            method, params, frame = command_parts(action)
            result = await self.session.agent_command(
                epoch,
                target_epoch,
                method,
                params,
                frame=frame,
                before_effect=before_effect,
            )
        elif kind in {
            "input",
            "navigate",
            "back",
            "forward",
            "reload",
            "new-tab",
            "select-tab",
            "close-tab",
            "upload-files",
        }:
            result = await self.session.action(
                "ai", epoch, target_epoch, action, before_effect=before_effect
            )
        else:
            raise ControlError("invalid_agent_browser_action")
        self.save()
        return {
            "session": await self.state(before_effect=before_effect),
            "result": result,
        }

    async def reap_viewers(self):
        while True:
            await asyncio.sleep(5)
            await self.expire_viewers()

    async def expire_viewers(self):
        # Keep journals/attachments intact if an original release is unknown.
        if any(time.monotonic() - beat > 20 for beat in self.viewers.values()):
            # Expiring a view retains the replay's browser and operation.
            async with self.lifecycle:
                async with (
                    self.host_input.transition() if self.host_input else nullcontext()
                ):
                    await self._expire_viewers()

    async def _expire_viewers(self):
        if self.session:
            for viewer, heartbeat in list(self.viewers.items()):
                if time.monotonic() - heartbeat > 20:
                    self.viewers.pop(viewer, None)
                    self.window_viewers.discard(viewer)
                    await self.close_live_drag(viewer)
                    await self.window_stream.detach(viewer)
                    await self.window_view.detach(viewer)
                    await self.session.detach(viewer)

    async def close(self):
        async with self.changing_lifecycle():
            await self._stop_browser()
        self.profile_lease.close()

    def _upload_context(self) -> tuple[BrowserSession | None, BrowserFiles]:
        if (
            self.personal_reference is not None
            or self.session is None
            or self.session.files is not self.files
        ):
            return None, self.files
        return self.session, self.files

    async def receive_file(
        self,
        controller,
        epoch,
        target_epoch,
        name,
        data,
        *,
        before_effect=None,
        upload_context: tuple[BrowserSession | None, BrowserFiles] | None = None,
    ):
        self.require_host_assertion(before_effect)
        expected_session, expected_store = (
            self._upload_context() if upload_context is None else upload_context
        )

        async def receive():
            session, store = self._upload_context()
            if (
                session is None
                or session is not expected_session
                or store is not expected_store
            ):
                raise ControlError("browser_file_transfer_not_supported")
            return await asyncio.to_thread(store.receive, name, data)

        received = await self.control.run(
            controller, epoch, target_epoch, receive, before_effect=before_effect
        )
        await check_effect_authorization(before_effect)
        return received


RECOVERY_HINTS = {
    "browser_navigation_failed": (
        "navigation was submitted; call browser_observe for the current page "
        "and epochs, and inspect the original operation status; do not "
        "automatically resend navigation or following input"
    ),
    "stale_browser_operation": (
        "call browser_observe to read the current page and fresh epochs, "
        "then retry with the returned epochs"
    ),
    "browser_restart_requires_observation": (
        "call browser_observe for the current page before acting; "
        "use browser_launch first if the browser is stopped"
    ),
}


def mcp_error_text(code):
    """State-freshness errors tell the model the exact recovery step."""
    hint = RECOVERY_HINTS.get(code)
    return f"{code}: {hint}" if hint else code


def application(
    worker,
    *,
    agent_authorization=None,
    host_authorization=None,
    recording_sink=None,
    recording_reconcile=None,
    recording_event_sink=None,
    replay_operations=None,
):
    """Use when embedding a Worker: supply trusted current AI and host assertions.

    agent_authorization(request, action) returns an async None-or-raise callback
    bound by the host to the original authenticated caller/run/resource. This
    is server composition, not a tool/HTTP field or another credential issuer.
    Managed Workers refuse missing guards even when their AI token is valid.

    host_authorization(request, binding, controller, action) supplies the same
    contract for human operations and host file/view routes. It is mandatory
    when require_host_authorization=True. Each factory receives detached
    copies; the returned assertion is bound to the original Worker binding.
    A bind-session assertion must cover the original and destination session.
    GET /binding remains the private allocation-discovery capability, so a
    grant assertion may use it without recursively invoking itself.

    recording_sink(request, original_binding, controller, terminal_payload)
    is an optional host-owned durable writer, mandatory before record-start.
    It must check its actual writer/exclusion capability and return None only
    after durable persistence. recording_reconcile receives the same facts
    plus the payload digest and must prove that exact original write already
    committed. It performs reads only. Neither port is an HTTP/body setting.

    Optional recording_event_sink(request, original_binding, controller,
    recording_id, event) checkpoints accepted redacted events before Stop.
    It has the same current writer/source/read contract and returns None after
    the original write is confirmed. Unknown writes fail capture without a
    resend. Retain the original writer while eventWritePending is true.

    Worker(host_input_hooks=HostInputHooks(...)) enables host-input on /invoke.
    Its original server-owned journal and translator run inside the guarded
    page operation. POST /input/cleanup is release-only for that same private
    host credential, original binding/controller/viewer and journal custody.
    It returns only released:true, never session, frame or other page data;
    a withdrawn human read grant is not an authority to abandon held input.

    replay_operations(request, original_session_or_none, binding, controller,
    action) resolves HostCheckedReplay server-only ports to an EXISTING host
    operation. It must never allocate/admit work for a lookup, write reports,
    or implement another runner. The actual host operation owns its original
    durable reservation, writer, current step/frame grants and stored reads.
    POST /replay requires the same private host token and a fresh mandatory
    host_authorization assertion, including stored-only reads without Ready.
    """
    if recording_event_sink is not None and not callable(recording_event_sink):
        raise ControlError("browser_recording_store_required")
    if replay_operations is not None and not callable(replay_operations):
        raise ControlError("browser_replay_provider_required")
    reaper_key = web.AppKey("viewer_reaper", asyncio.Task)

    @web.middleware
    async def errors(request, handler):
        try:
            return await handler(request)
        except (ControlError, BrowserViewError) as error:
            payload = {"error": error.code}
            if error.code.startswith("native_window_") and getattr(
                error, "details", None
            ):
                payload["details"] = error.details
            return web.json_response(payload, status=409)
        except (aiohttp.ClientError, ConnectionError, TimeoutError):
            return web.json_response({"error": "browser_disconnected"}, status=503)
        except (KeyError, TypeError, ValueError):
            return web.json_response({"error": "invalid_browser_request"}, status=400)

    def authorize(request, token):
        if not hmac.compare_digest(
            request.headers.get("Authorization", ""), "Bearer " + token
        ):
            raise web.HTTPForbidden()

    async def authorized_agent(request, action):
        action = copy.deepcopy(action)
        original_binding = copy.deepcopy(worker.binding)
        before_effect = None
        if agent_authorization is not None:
            try:
                before_effect = await agent_authorization(
                    request, copy.deepcopy(action)
                )
            except PermissionError:
                raise ControlError("browser_authorization_denied") from None
            except Exception:
                raise ControlError("browser_authorization_unavailable") from None
            if not callable(before_effect):
                raise ControlError("invalid_browser_authorization")

            supplied_assertion = before_effect

            async def bound_assertion():
                if worker.binding != original_binding:
                    raise PermissionError("Original browser binding changed")
                result = await supplied_assertion()
                if worker.binding != original_binding:
                    raise PermissionError("Original browser binding changed")
                return result

            before_effect = bound_assertion
        return await worker.agent(action, before_effect=before_effect)

    async def authorized_host(request, binding, controller, action):
        worker.validate_binding(binding)
        original_binding = copy.deepcopy(worker.binding)
        assertion = None
        if host_authorization is not None:
            try:
                assertion = await host_authorization(
                    request, copy.deepcopy(binding), controller, copy.deepcopy(action)
                )
            except PermissionError:
                raise ControlError("browser_authorization_denied") from None
            except Exception:
                raise ControlError("browser_authorization_unavailable") from None
            if not callable(assertion):
                raise ControlError("invalid_browser_authorization")
        worker.require_host_assertion(assertion)

        def at_binding(expected):
            if assertion is None:
                return None
            expected = copy.deepcopy(expected)

            async def current():
                if worker.binding != expected:
                    raise PermissionError("Original browser binding changed")
                result = await assertion()
                if worker.binding != expected:
                    raise PermissionError("Original browser binding changed")
                return result

            return current

        original = at_binding(original_binding)
        await check_effect_authorization(original)
        if worker.binding != original_binding:
            raise ControlError("browser_session_changed")
        return original, at_binding(binding)

    async def invoke(request):
        authorize(request, worker.host_token)
        body = copy.deepcopy(await request.json())
        controller = body["controller"]
        if not isinstance(controller, str) or not controller.startswith("user-"):
            raise ControlError("invalid_browser_controller")
        before_bind, before_effect = await authorized_host(
            request, body["binding"], controller, body["action"]
        )
        if body["action"].get("kind") == "bind-session":
            await worker.rebind(
                body["binding"],
                body["action"].get("previousSessionId"),
                controller,
                before_effect=before_bind,
                after_bind=before_effect,
            )
            return web.json_response(
                {"session": await worker.state(controller, before_effect=before_effect)}
            )
        worker.bind(body["binding"])
        recording_hooks = None
        if body["action"].get("kind") in {
            "record-start",
            "record-stop",
            "record-status",
        }:
            captured_binding = copy.deepcopy(worker.binding)
            recording_id = body["action"].get("recordingId")

            async def frame(target, frame_id, context_id, unique_id, origin):
                _, assertion = await authorized_host(
                    request,
                    captured_binding,
                    controller,
                    {
                        "kind": "record-frame",
                        "recordingId": recording_id,
                        "targetId": target,
                        "frameId": frame_id,
                        "contextId": context_id,
                        "contextUniqueId": unique_id,
                        "origin": origin,
                    },
                )
                return assertion

            async def read():
                scopes = worker.session.recording_scopes() if worker.session else []
                _, assertion = await authorized_host(
                    request,
                    captured_binding,
                    controller,
                    {
                        "kind": "record-read",
                        "recordingId": recording_id,
                        "sources": scopes,
                    },
                )
                worker.require_host_assertion(assertion)
                if assertion is None:
                    raise ControlError("browser_authorization_required")
                await check_effect_authorization(assertion)

            async def persist(payload):
                if worker.binding != captured_binding:
                    raise ControlError("browser_session_changed")
                result = await recording_sink(
                    request,
                    copy.deepcopy(captured_binding),
                    controller,
                    copy.deepcopy(payload),
                )
                if worker.binding != captured_binding:
                    raise ControlError("browser_session_changed")
                return result

            async def reconcile(payload, digest):
                if worker.binding != captured_binding:
                    raise ControlError("browser_session_changed")
                result = await recording_reconcile(
                    request,
                    copy.deepcopy(captured_binding),
                    controller,
                    copy.deepcopy(payload),
                    digest,
                )
                if worker.binding != captured_binding:
                    raise ControlError("browser_session_changed")
                return result

            async def event_sink(identity, event):
                if worker.binding != captured_binding:
                    raise ControlError("browser_session_changed")
                result = await recording_event_sink(
                    request,
                    copy.deepcopy(captured_binding),
                    controller,
                    identity,
                    copy.deepcopy(event),
                )
                if worker.binding != captured_binding:
                    raise ControlError("browser_session_changed")
                return result

            recording_hooks = {
                "frame": frame,
                "read": read,
                "persist": persist if callable(recording_sink) else None,
                "reconcile": reconcile if callable(recording_reconcile) else None,
                "event_sink": event_sink if callable(recording_event_sink) else None,
            }
        return web.json_response(
            await worker.invoke(
                controller,
                body["action"],
                before_effect=before_effect,
                **({"recording_hooks": recording_hooks} if recording_hooks else {}),
            )
        )

    async def replay(request):
        authorize(request, worker.host_token)
        body = copy.deepcopy(await request.json())
        if not isinstance(body, dict) or set(body) != {
            "binding",
            "controller",
            "action",
        }:
            raise ControlError("invalid_browser_request")
        worker.validate_binding(body["binding"])
        action = worker.replays.action(body["action"])
        controller = body["controller"]
        if not isinstance(controller, str) or not controller.startswith("user-"):
            raise ControlError("invalid_browser_controller")
        if not callable(host_authorization) or not callable(replay_operations):
            raise ControlError("browser_replay_provider_required")
        try:
            assertion = await host_authorization(
                request,
                copy.deepcopy(body["binding"]),
                controller,
                copy.deepcopy(action),
            )
        except PermissionError:
            raise ControlError("browser_authorization_denied") from None
        except Exception:
            raise ControlError("browser_authorization_unavailable") from None
        if not callable(assertion):
            raise ControlError("invalid_browser_authorization")

        async def resolve(session, binding, actor, original_action):
            return await replay_operations(
                request, session, binding, actor, original_action
            )

        return web.json_response(
            await worker.replays.invoke(
                body["binding"], controller, action, resolve=resolve, current=assertion
            )
        )

    async def cleanup_input(request):
        authorize(request, worker.host_token)
        body = copy.deepcopy(await request.json())
        if not isinstance(body, dict) or set(body) != {
            "binding",
            "controller",
            "viewerId",
        }:
            raise ControlError("invalid_browser_request")
        worker.validate_binding(body["binding"])
        if worker.host_input is None:
            raise ControlError("browser_input_journal_required")
        await worker.host_input.cleanup_bound(
            body["binding"], body["controller"], body["viewerId"]
        )
        return web.json_response({"released": True})

    async def binding(request):
        authorize(request, worker.host_token)
        return web.json_response(
            {
                "binding": worker.binding,
                "browserRunning": worker.session is not None,
                # Protocol/configuration facts, never current grants or Ready.
                # Release-only cleanup keeps its original journal custody even
                # when human read/input authorization is no longer installed.
                "hostProtocols": {
                    "version": 1,
                    "hostAuthorization": callable(host_authorization),
                    "inputJournal": worker.host_input is not None
                    and callable(host_authorization),
                    "inputCleanup": worker.host_input is not None,
                    "checkedReplay": callable(replay_operations)
                    and callable(host_authorization),
                    "recordingCapture": all(
                        callable(port)
                        for port in (
                            host_authorization,
                            recording_sink,
                            recording_reconcile,
                            recording_event_sink,
                        )
                    ),
                },
                "nativeWindowHelper": helper_configuration()
                if worker.display_mode == "native"
                else None,
            }
        )

    async def file_context(request, action):
        authorize(request, worker.host_token)
        header = request.headers.get("X-ADB-Browser-Context") or request.headers.get(
            "X-Moss-Browser-Context", ""
        )
        if len(header) > 4096:
            raise ControlError("invalid_browser_request")
        context = json.loads(unquote(header))
        controller = context["controller"]
        if not isinstance(controller, str) or not controller.startswith("user-"):
            raise ControlError("invalid_browser_controller")
        _, before_effect = await authorized_host(
            request,
            context["binding"],
            controller,
            {
                **{
                    key: value
                    for key, value in context.items()
                    if key not in {"binding", "controller"}
                },
                **action,
            },
        )
        worker.bind(context["binding"])
        return context, before_effect

    async def receive_file(request):
        name = unquote(
            request.headers.get("X-ADB-Browser-File-Name")
            or request.headers.get("X-Moss-Browser-File-Name", "")
        )
        context, before_effect = await file_context(
            request, {"kind": "receive-file", "name": name}
        )
        epoch, target_epoch = worker.epochs(context)
        # Capture even an absent binding: a later attachment cannot adopt the
        # payload. Keep the existing authorization checks ahead of the refusal.
        upload_context = worker._upload_context()
        _, store = upload_context
        payload = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            await check_effect_authorization(before_effect)
            payload.extend(chunk)
            if len(payload) > store.max_file_bytes:
                raise ControlError("browser_files_too_large")
        uploaded = await worker.receive_file(
            context["controller"],
            epoch,
            target_epoch,
            name,
            bytes(payload),
            before_effect=before_effect,
            upload_context=upload_context,
        )
        return web.json_response({"file": uploaded})

    async def read_file(request):
        context, before_effect = await file_context(request, {"kind": "read-file"})
        if not isinstance(context.get("fileId"), str):
            raise ControlError("browser_file_not_found")
        await check_effect_authorization(before_effect)
        data = await asyncio.to_thread(worker.files.read_download, context["fileId"])
        await check_effect_authorization(before_effect)
        return web.Response(body=data, content_type="application/octet-stream")

    async def window_stream(request):
        # This endpoint is for an authenticated host proxy, not a public raw
        # RFB listener. It requires the same verified context as file access.
        authorize(request, worker.host_token)
        header = request.headers.get("X-ADB-Browser-Context", "")
        if len(header) > 4096:
            raise ControlError("invalid_browser_request")
        context = json.loads(unquote(header))
        controller = context["controller"]
        if not isinstance(controller, str) or not controller.startswith("user-"):
            raise ControlError("invalid_browser_controller")
        _, before_effect = await authorized_host(
            request,
            context["binding"],
            controller,
            {**context, "kind": "window-stream"},
        )

        def validate():
            return worker.check_window_stream(context["binding"], controller, context)

        async with worker.lifecycle:
            await check_effect_authorization(before_effect)
            owned = validate()
            if owned in worker.window_stream_connections:
                raise ControlError("browser_viewer_already_streaming")
            stream = await worker.window_stream.attach(
                owned, before_effect=before_effect
            )
            worker.window_stream_connections.add(owned)
        try:
            return await stream.proxy(
                request,
                worker.http,
                validate,
                **(
                    {"before_effect": before_effect}
                    if before_effect is not None
                    else {}
                ),
            )
        finally:
            worker.window_stream_connections.discard(owned)
            await worker.close_live_drag(owned)
            await worker.window_stream.detach(owned)

    async def agent(request):
        authorize(request, worker.ai_token)
        if worker.binding is None:
            raise ControlError("browser_binding_required")
        return web.json_response(await authorized_agent(request, await request.json()))

    tools = json.loads(
        pathlib.Path(__file__).with_name("mcp-tools.json").read_text(encoding="utf-8")
    )

    async def mcp(request):
        authorize(request, worker.ai_token)
        expected_session = request.headers.get(
            "X-ADB-Browser-Session"
        ) or request.headers.get("X-Moss-Browser-Session")
        if expected_session is not None and (
            worker.binding is None or expected_session != worker.binding["sessionId"]
        ):
            raise ControlError("browser_session_changed")
        message = await request.json()
        rpc_id, method = message.get("id"), message.get("method")
        if rpc_id is None:
            return web.Response(status=202)
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ai-dev-browser", "version": "0.1.0"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tools}
        elif method == "tools/call":
            if worker.binding is None:
                raise ControlError("browser_binding_required")
            params = message.get("params", {})
            name, arguments = params.get("name"), params.get("arguments", {})
            try:
                if name == "browser_launch":
                    value = await authorized_agent(
                        request, {**arguments, "kind": "start"}
                    )
                elif name == "browser_stop":
                    value = await authorized_agent(
                        request, {**arguments, "kind": "stop"}
                    )
                elif name == "browser_restart":
                    value = await authorized_agent(
                        request, {**arguments, "kind": "restart"}
                    )
                elif name == "browser_observe":
                    value = await authorized_agent(request, {"kind": "observe"})
                elif name == "browser_action" and arguments.get("kind") in {
                    "navigate",
                    "input",
                    "reload",
                    "back",
                    "forward",
                    "new-tab",
                    "select-tab",
                    "close-tab",
                    "upload-files",
                    "command",
                }:
                    arguments = mcp_action(arguments)
                    value = await authorized_agent(request, arguments)
                else:
                    raise ControlError("invalid_agent_browser_action")
                content = [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                key: val
                                for key, val in value.items()
                                if key != "observation"
                            }
                        ),
                    }
                ]
                if value.get("observation"):
                    observation = value["observation"].copy()
                    frame = observation.pop("frame")
                    content.append({"type": "text", "text": json.dumps(observation)})
                    if frame["data"]:
                        content.append(
                            {
                                "type": "image",
                                "data": frame["data"],
                                "mimeType": "image/jpeg",
                            }
                        )
                result = {"content": content}
            except (ControlError, BrowserViewError) as error:
                result = {
                    "isError": True,
                    "content": [{"type": "text", "text": mcp_error_text(error.code)}],
                }
        else:
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32601, "message": "Method not found"},
                }
            )
        return web.json_response({"jsonrpc": "2.0", "id": rpc_id, "result": result})

    async def start(app):
        worker.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25))
        app[reaper_key] = asyncio.create_task(worker.reap_viewers())

    async def stop(app):
        app[reaper_key].cancel()
        await asyncio.gather(app[reaper_key], return_exceptions=True)
        try:
            await worker.close()
        finally:
            await worker.http.close()

    app = web.Application(middlewares=[errors], client_max_size=16 * 1024 * 1024)
    app.add_routes(
        [
            web.get("/binding", binding),
            web.post("/invoke", invoke),
            web.post("/input/cleanup", cleanup_input),
            web.post("/replay", replay),
            web.post("/agent", agent),
            web.post("/mcp", mcp),
            web.post("/files/receive", receive_file),
            web.post("/files/read", read_file),
            web.get("/window-stream", window_stream),
        ]
    )
    extension = worker.extension_directory
    if extension is not None and extension.exists():
        app.router.add_static("/extension/", extension)

        async def update(request):
            return web.FileResponse(extension / "update.xml")

        async def package(request):
            return web.FileResponse(extension / "bridge.crx")

        app.add_routes(
            [web.get("/update.xml", update), web.get("/bridge.crx", package)]
        )
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return app


if __name__ == "__main__":
    # Chrome must not inherit the worker's privileged host credential.
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-root", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--display", choices=("native", "x11"), default="native")
    parser.add_argument("--extension-directory")
    parser.add_argument("--chrome-arg", action="append", default=[])
    parser.add_argument(
        "--existing-extension-root",
        help="Trusted host lease directory shared by all personal-Chrome conversations; omitted disables attachment",
    )
    options = parser.parse_args()
    host_token = os.environ.pop("AI_DEV_BROWSER_WORKER_HOST_TOKEN")
    ai_token = os.environ.pop("AI_DEV_BROWSER_WORKER_AI_TOKEN")
    worker = Worker(
        options.profile_root,
        host_token,
        ai_token,
        chrome_path=os.environ.get("AI_DEV_BROWSER_CHROME"),
        display_mode=options.display,
        extension_directory=options.extension_directory,
        chrome_args=options.chrome_arg,
        existing_extension_root=options.existing_extension_root,
    )
    web.run_app(
        application(worker),
        host=options.host,
        port=options.port,
        access_log=None,
    )
