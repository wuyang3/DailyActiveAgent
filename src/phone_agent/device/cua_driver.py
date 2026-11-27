import base64
import json
import math
import subprocess
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from PIL import Image

from phone_agent.common.errors import AgentError
from phone_agent.common.timing import timed
from phone_agent.device.cua_errors import INPUT_TOOLS, DriverCall
from phone_agent.device.cua_mcp import CuaMcpTransport


@dataclass(frozen=True)
class WindowFrame:
    pid: int
    window_id: int
    width: int
    height: int
    screenshot_path: Path
    bounds: dict
    mapping_signature: tuple | None = None
    reused: bool = False


class CuaDriver:
    """Window and input adapter for the installed Rust cua-driver.

    Pixel coordinates always refer to THIS driver's window screenshot. Older
    macOS keyboard tools briefly raise a window when window_id is supplied;
    keyboard calls instead require one unambiguous window for the bound pid.
    """

    def __init__(
        self,
        pid: int | None,
        window_id: int | None,
        executable: str = "cua-driver",
        timeout: float = 20,
        *,
        transport: CuaMcpTransport | None = None,
    ):
        self.pid, self.window_id = pid, window_id
        self.executable, self.timeout = executable, timeout
        self._transport = transport
        self._prepared_text: str | None = None
        self._mapping_cache: WindowFrame | None = None

    @contextmanager
    def text_input_context(self, text: str):
        from phone_agent.device.macos_clipboard import MacClipboardLease

        with MacClipboardLease(text) as lease:
            self._prepared_text = text
            try:
                yield lease
            finally:
                self._prepared_text = None

    def call(self, tool: str, arguments: dict) -> dict:
        if self._transport is not None:
            with timed(f"driver.command.{tool}"):
                return self._transport.call(self.executable, tool, arguments, timeout=self.timeout)
        call = DriverCall(tool)
        try:
            with timed(f"driver.command.{tool}"):
                try:
                    encoded = json.dumps(arguments, ensure_ascii=False)
                except (TypeError, ValueError) as exc:
                    raise call.error("E_DRIVER_REFUSED", "Invalid Cua Driver arguments") from exc
                argv = [self.executable, "call", tool, encoded]
                process = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                # argv already contains the request. The child may execute it
                # before communicate returns or raises, including an OSError.
                call.request_started = True
                with process:
                    try:
                        stdout, stderr = process.communicate(timeout=self.timeout)
                    except BaseException:
                        process.kill()
                        raise
                response = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
                if response.returncode:
                    raise call.error(
                        "E_DRIVER_UNKNOWN",
                        response.stderr.strip() or response.stdout.strip(),
                    )
        except subprocess.TimeoutExpired as exc:
            raise call.error(
                "E_DRIVER_UNKNOWN",
                "cua-driver timed out; delivery may have occurred",
            ) from exc
        except AgentError:
            raise
        except Exception as exc:
            raise call.error(
                "E_DRIVER_UNKNOWN" if call.request_started else "E_DRIVER_UNAVAILABLE", str(exc)
            ) from exc
        try:
            result = json.loads(response.stdout)
        except ValueError as exc:
            # v0.6.8 CLI prints plain text when the MCP result has no
            # structuredContent. Exit zero acknowledges the tool call; Runtime
            # still has to verify the actual effect on the phone.
            plain = response.stdout.strip()
            acknowledgement, separator, notice = plain.partition("\n\n")
            known_notice = (
                not separator
                or notice == ("🔀 Action caused a different app to become frontmost.")
                or (
                    notice.startswith("🪟 Action opened new window(s): ")
                    and notice.endswith(".")
                    and "\n" not in notice
                    and "\r" not in notice
                )
            )
            key_ack = (
                tool == "hotkey"
                and known_notice
                and acknowledgement
                == (f"Pressed {'+'.join(arguments.get('keys', []))} on pid {arguments.get('pid')}.")
            )
            if key_ack or tool in INPUT_TOOLS and plain.startswith("✅"):
                result = {"content": [{"type": "text", "text": plain}], "transport": "cli_text"}
                if separator and key_ack:
                    result["desktop_notice"] = notice
                return result
            raise call.error(
                "E_DRIVER_UNKNOWN",
                "Unrecognized cua-driver response",
                stdout_preview=response.stdout[-2048:],
                stderr_preview=response.stderr[-2048:],
            ) from exc
        if not isinstance(result, dict):
            raise call.error("E_DRIVER_UNKNOWN", "Expected an object from cua-driver")
        call.check_result(result)
        return result

    @staticmethod
    def structured(result: dict) -> dict:
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        for item in result.get("content", []):
            if item.get("type") == "text":
                try:
                    candidate = json.loads(item["text"])
                    if isinstance(candidate, dict):
                        return candidate
                except (ValueError, KeyError):
                    pass
        return result

    def list_windows(self) -> list[dict]:
        arguments = {"pid": self.pid} if self.pid else {}
        return self.structured(self.call("list_windows", arguments)).get("windows", [])

    def ensure_target(self) -> dict:
        return self._target_snapshot()[1]

    def _target_snapshot(self) -> tuple[list[dict], dict]:
        """Read and validate a fresh window list for this operation only."""
        if self.pid is None or self.window_id is None:
            raise AgentError(
                "E_WINDOW_UNBOUND", "Bind the exact mirror pid and window_id first", possibly_delivered=False
            )
        try:
            windows = self.list_windows()
        except AgentError as exc:
            exc.details["possibly_delivered"] = False
            raise
        found = [
            item
            for item in windows
            if item.get("window_id") == self.window_id and item.get("pid") == self.pid
        ]
        if len(found) != 1:
            raise AgentError(
                "E_WINDOW_UNBOUND",
                "Bound mirror window no longer exists",
                possibly_delivered=False,
                windows=windows,
            )
        return windows, found[0]

    def desktop_state(self) -> dict:
        """Read the desktop conditions used to validate background delivery."""
        cursor = self.structured(self.call("get_cursor_position", {}))
        apps = self.structured(self.call("list_apps", {})).get("apps", [])
        return {
            "cursor": cursor,
            "active_apps": [
                {key: app.get(key) for key in ("name", "pid", "bundle_id")}
                for app in apps
                if app.get("active")
            ],
            "mirror_window": self.ensure_target(),
        }

    def capture_window(self, path: Path) -> WindowFrame:
        window = self.ensure_target()
        path.parent.mkdir(parents=True, exist_ok=True)
        # A retry may request the same logical output path. Keep prior Evidence
        # immutable and require a new file (or this call's returned image).
        if path.exists():
            path = path.with_name(f"{path.stem}_{uuid4().hex}{path.suffix}")
        result = self.call(
            "get_window_state",
            {
                "pid": self.pid,
                "window_id": self.window_id,
                "capture_mode": "vision",
                "screenshot_out_file": str(path),
            },
        )
        if not path.exists():
            for item in result.get("content", []):
                if item.get("type") == "image" and item.get("mimeType") == "image/png":
                    path.write_bytes(base64.b64decode(item["data"]))
                    break
        if not path.exists():
            raise AgentError("E_MAPPING_UNAVAILABLE", "Driver returned no window screenshot")
        with Image.open(path) as image:
            width, height = image.size
        return WindowFrame(self.pid, self.window_id, width, height, path, window.get("bounds", {}))

    def _mapping_signature(self, window: dict) -> tuple:
        """Read geometry only; screen topology covers backing-scale changes."""
        from phone_agent.device.display_geometry import display_signature

        bounds = window.get("bounds", {})
        values = tuple(bounds.get(k) for k in ("x", "y", "width", "height"))
        if any(
            not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) for v in values
        ) or any(v <= 0 for v in values[2:]):
            raise AgentError(
                "E_MAPPING_UNAVAILABLE", "Window geometry is incomplete", possibly_delivered=False
            )
        displays = display_signature()
        config = self.structured(self.call("get_config", {}))
        limit = config.get("max_image_dimension")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise AgentError("E_MAPPING_UNAVAILABLE", "Screenshot scale configuration is unavailable")
        x, y, width, height = values
        contained = tuple(
            screen[0]
            for screen in displays
            if screen[1] <= x
            and screen[2] <= y
            and x + width <= screen[1] + screen[3]
            and y + height <= screen[2] + screen[4]
        )
        # Within one display the driver uses window-local pixels. Straddling
        # displays can change the backing scale as the window moves.
        placement = ("display", contained[0]) if len(contained) == 1 else ("position", x, y)
        return (
            self.pid,
            self.window_id,
            width,
            height,
            placement,
            displays,
            config.get("platform"),
            config.get("version"),
            limit,
        )

    def mapping_window(self, path: Path, *, context: tuple = ()) -> WindowFrame:
        """Reuse measured canvas dimensions while every mapping condition matches."""
        _, window = self._target_snapshot()
        try:
            signature = (context, self._mapping_signature(window))
        except AgentError:
            # Keep the existing fresh-capture path on hosts without a complete
            # metadata probe. Missing metadata never authorizes cache reuse.
            self._mapping_cache = None
            return self.capture_window(path)
        cached = self._mapping_cache
        if cached is not None and cached.mapping_signature == signature:
            return WindowFrame(
                cached.pid,
                cached.window_id,
                cached.width,
                cached.height,
                cached.screenshot_path,
                dict(window["bounds"]),
                signature,
                True,
            )
        self._mapping_cache = None
        frame = self.capture_window(path)
        _, current = self._target_snapshot()
        if signature != (context, self._mapping_signature(current)) or any(
            current["bounds"][k] != frame.bounds.get(k) for k in ("x", "y", "width", "height")
        ):
            raise AgentError(
                "E_STALE_WINDOW", "Window mapping changed during capture", possibly_delivered=False
            )
        self._mapping_cache = WindowFrame(
            frame.pid,
            frame.window_id,
            frame.width,
            frame.height,
            frame.screenshot_path,
            dict(current["bounds"]),
            signature,
        )
        return self._mapping_cache

    @staticmethod
    def _mapping_difference(expected: tuple, actual: tuple) -> dict:
        """Explain the existing signature check without adding desktop reads."""
        fields = (
            "pid",
            "window_id",
            "width",
            "height",
            "placement",
            "displays",
            "platform",
            "driver_version",
            "max_image_dimension",
        )
        changes = {}
        if expected[0] != actual[0]:
            changes["context"] = {"expected": expected[0], "actual": actual[0]}
        for name, previous, current in zip(fields, expected[1], actual[1], strict=True):
            if previous != current:
                changes[name] = {"expected": previous, "actual": current}
        return changes

    def _keyboard_target(self, windows: list[dict] | None = None) -> dict:
        if windows is None:
            windows, _ = self._target_snapshot()
        windows = [
            item
            for item in windows
            if item.get("pid") == self.pid
            and item.get("bounds", {}).get("height", 100) > 32
            and item.get("bounds", {}).get("width", 100) > 32
        ]
        if len(windows) != 1 or windows[0].get("window_id") != self.window_id:
            raise AgentError(
                "E_DRIVER_REFUSED",
                "Keyboard input needs exactly one window for this pid",
                possibly_delivered=False,
            )
        return {"pid": self.pid}

    def deliver(
        self,
        action_type: str,
        point: tuple[float, float] | None,
        *,
        end: tuple[float, float] | None = None,
        duration_ms: int = 100,
        text: str | None = None,
        key: str | None = None,
        clear_first: bool = False,
        focus_first: bool = True,
        expected_window_bounds: dict | None = None,
        expected_mapping_signature: tuple | None = None,
        input_guard=None,
    ) -> dict:
        windows, window = self._target_snapshot()
        if expected_mapping_signature is not None:
            try:
                actual = (expected_mapping_signature[0], self._mapping_signature(window))
            except AgentError as exc:
                self._mapping_cache = None
                exc.details["possibly_delivered"] = False
                raise
            if actual != expected_mapping_signature:
                self._mapping_cache = None
                raise AgentError(
                    "E_STALE_WINDOW",
                    "Window mapping conditions changed before delivery",
                    possibly_delivered=False,
                    phase="window_preflight",
                    input_started=False,
                    mapping_difference=self._mapping_difference(expected_mapping_signature, actual),
                )
        if expected_window_bounds and any(
            abs(float(window.get("bounds", {}).get(key, -1)) - float(expected_window_bounds[key])) > 0.5
            for key in ("width", "height")
            if key in expected_window_bounds
        ):
            raise AgentError(
                "E_STALE_WINDOW",
                "Mirror resized after its mapping was captured",
                possibly_delivered=False,
                phase="window_preflight",
                input_started=False,
                expected=expected_window_bounds,
                actual=window.get("bounds", {}),
            )
        if point is None and (
            action_type in {"tap", "long_press", "swipe", "scroll"}
            or action_type == "type_text"
            and focus_first
        ):
            raise AgentError(
                "E_MAPPING_UNAVAILABLE",
                "This action requires mapped pointer coordinates",
                possibly_delivered=False,
            )
        if action_type == "tap":
            # Keep tap semantics separate from drag. The 0.6.8 native click
            # controls its own press duration; Runtime still randomizes position.
            tool = "click"
            arguments = {
                "pid": self.pid,
                "window_id": self.window_id,
                "x": point[0],
                "y": point[1],
                "count": 1,
            }
        elif action_type in ("long_press", "swipe", "scroll"):
            finish = end if end is not None else point
            tool = "drag"
            arguments = {
                "pid": self.pid,
                "window_id": self.window_id,
                "from_x": point[0],
                "from_y": point[1],
                "to_x": finish[0],
                "to_y": finish[1],
                "duration_ms": duration_ms,
                "steps": max(1, min(50, duration_ms // 20)),
            }
        elif action_type == "type_text":
            if self._prepared_text != text or text is None:
                raise AgentError(
                    "E_CLIPBOARD_REQUIRED",
                    "Prepare the host clipboard before mirror paste",
                    possibly_delivered=False,
                )
            target = self._keyboard_target(windows)
            commands = []
            if focus_first:
                commands.append(
                    (
                        "click",
                        {
                            "pid": self.pid,
                            "window_id": self.window_id,
                            "x": point[0],
                            "y": point[1],
                            "count": 1,
                        },
                    )
                )
            if clear_first:
                commands.extend(
                    [
                        ("hotkey", {**target, "keys": ["ctrl", "a"]}),
                        ("press_key", {**target, "key": "delete"}),
                    ]
                )
            commands.append(("hotkey", {**target, "keys": ["cmd", "v"]}))
            # After a focus/clear substep, later refusals still mean partial
            # phone effects. Do not classify the whole operation as unsent.
            partial = False
            try:
                with input_guard() if input_guard else nullcontext():
                    for tool, arguments in commands:
                        result = self.structured(self.call(tool, arguments))
                        if result.get("effect") == "refused" or result.get("status") in (
                            "refused",
                            "stale_target",
                        ):
                            raise AgentError(
                                "E_DRIVER_UNKNOWN" if partial else "E_DRIVER_REFUSED",
                                "Text input substep refused",
                                possibly_delivered=partial,
                                diagnostics=result,
                            )
                        partial = True
            except AgentError as exc:
                if partial:
                    exc.details["possibly_delivered"] = True
                raise
            return {
                "status": "delivered",
                "diagnostics": result,
                "tool": "hotkey",
                "input_path": "clipboard_paste",
            }
        elif action_type == "press_key":
            target = self._keyboard_target(windows)
            navigation = {"android_home": "h", "android_back": "b", "android_recents": "s"}
            if key in navigation:
                tool, arguments = "hotkey", {**target, "keys": ["alt", navigation[key]]}
            else:
                tool, arguments = "press_key", {**target, "key": key or "return"}
        else:
            raise AgentError("E_ACTION", "Unsupported action type")
        with input_guard() if input_guard else nullcontext():
            result = self.structured(self.call(tool, arguments))
        if result.get("effect") == "refused" or result.get("status") in ("refused", "stale_target"):
            return {"status": "refused", "diagnostics": result}
        response = {"status": "delivered", "diagnostics": result, "tool": tool}
        if tool == "click":
            response["press_duration_control"] = "driver_default"
        return response
