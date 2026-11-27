import hashlib
import io
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from PIL import Image

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Observation, UiElement
from phone_agent.common.timing import timed
from phone_agent.common.ui_tree import parse_hierarchy_with_package
from phone_agent.device.adb import AdbClient, validate_hierarchy_mode
from phone_agent.device.uiautomator import ReadOnlyUiautomator


@dataclass(frozen=True)
class TreeSnapshot:
    elements: tuple[UiElement, ...]
    app_package: str | None
    xml_ref: str | None
    captured_at: float
    diagnostics: dict


@dataclass(frozen=True)
class StateSnapshot:
    app_package: str | None
    keyboard_open: bool | None
    captured_at: float
    diagnostics: dict


def _focused_window_package(output: str) -> tuple[str | None, str | None]:
    lines = [line.strip() for line in output.splitlines() if re.match(r"\s*mCurrentFocus\s*=", line)]
    evidence = "\n".join(lines) or None
    # Inactive displays can report null; require exactly one non-null focus.
    active = [line for line in lines if not re.fullmatch(r"mCurrentFocus\s*=\s*null", line)]
    if len(active) != 1:
        return None, evidence
    match = re.fullmatch(
        r"mCurrentFocus\s*=\s*Window\{[0-9a-fA-F]+\s+u\d+\s+"
        r"(?P<package>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)/"
        r"\.?[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*\}",
        active[0],
    )
    return (match.group("package") if match else None), evidence


def _default_display_context(
    output: str, *, tree_package: str | None = None, diagnostics: dict | None = None
) -> tuple[int, int, int, str, dict] | None:
    """Accept one display0 with consistent current geometry and unique focus."""
    diagnostics = diagnostics if diagnostics is not None else {}

    def unavailable(reason):
        diagnostics["context_unavailable_reason"] = reason
        return None

    headers = list(re.finditer(r"(?m)^[ \t]*Display: mDisplayId=(\d+)\b[^\r\n]*", output))
    defaults = [index for index, header in enumerate(headers) if header.group(1) == "0"]
    if len(defaults) != 1:
        return unavailable("default_display_missing_or_ambiguous")
    index = defaults[0]
    header = headers[index]
    end = headers[index + 1].start() if index + 1 < len(headers) else len(output)
    display = output[header.end() : end]
    package, focus = _focused_window_package(output)
    display_package, display_focus = _focused_window_package(display)
    diagnostics.update(
        {
            "display_id": 0,
            "window_display_header": header.group(0).strip(),
            "window_current_focus": focus,
            "focus_package": package,
            "tree_package": tree_package,
        }
    )
    active = [
        line for line in (focus or "").splitlines() if not re.fullmatch(r"mCurrentFocus\s*=\s*null", line)
    ]
    if len(active) != 1 or active[0] != display_focus:
        return unavailable("focus_missing_or_ambiguous")
    if (
        re.fullmatch(r"mCurrentFocus\s*=\s*Window\{[0-9a-fA-F]+\s+u\d+\s+[^\s{}][^{}\r\n]*\}", active[0])
        is None
    ):
        return unavailable("focus_window_invalid")
    if package != display_package:
        return unavailable("focus_package_inconsistent")
    if tree_package and package and tree_package != package:
        diagnostics["context_unavailable_reason"] = "app_package_conflict"
        raise AgentError(
            "E_STALE_OBSERVATION",
            "App changed between tree and context acquisition",
            tree_package=tree_package,
            focus_package=package,
            context_diagnostics=diagnostics,
        )
    package = tree_package or package
    if not package:
        return unavailable("app_package_unavailable")
    current_lines = [line.strip() for line in display.splitlines() if re.search(r"\bcur=", line)]
    frame_lines = [line.strip() for line in display.splitlines() if line.lstrip().startswith("DisplayFrames")]
    if len(current_lines) != 1 or len(frame_lines) != 1:
        return unavailable("default_display_geometry_missing_or_ambiguous")
    diagnostics.update({"window_display_cur": current_lines[0], "window_display_frames": frame_lines[0]})
    current = re.findall(r"(?<!\S)cur=(\S+)", current_lines[0])
    size = re.fullmatch(r"([1-9]\d*)x([1-9]\d*)", current[0]) if len(current) == 1 else None
    frames = re.fullmatch(r"DisplayFrames w=([1-9]\d*) h=([1-9]\d*) r=([0-3])", frame_lines[0])
    if not size or not frames or size.groups() != frames.groups()[:2]:
        return unavailable("default_display_geometry_invalid")
    width, height = map(int, size.groups())
    rotation = int(frames.group(3))
    # init is the natural display orientation, not the current pixel size.
    initial = re.search(r"(?<!\S)init=([1-9]\d*)x([1-9]\d*)(?=\s|$)", current_lines[0])
    if initial:
        natural_width, natural_height = map(int, initial.groups())
        if ((natural_width > natural_height) ^ bool(rotation % 2)) != (width > height):
            return unavailable("default_display_rotation_conflict")
    diagnostics.update(
        {
            "geometry_source": "dumpsys_window_displays",
            "rotation": rotation,
            "app_package_source": "xml" if tree_package else "dumpsys_window_mCurrentFocus",
        }
    )
    return width, height, rotation, package, diagnostics


def _input_method_keyboard_state(output: str) -> tuple[bool | None, dict]:
    """Read IMMS state, excluding appended client and IME process dumps.

    Android 16 dumps mInputShown under UserId/mVisibilityStateComputer.
    InputMethodService.mIsInputViewShown is a separate cached view flag.
    Missing scopes, multiple user sections and conflicting values stay unknown.
    """
    lines = output.splitlines()

    def section(source, index):
        indent = len(source[index]) - len(source[index].lstrip())
        body = []
        for line in source[index + 1 :]:
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            body.append(line)
        return body

    fields = r"(?:mInputShown|isInputViewShown|mIsInputViewShown)"
    diagnostics = {
        "keyboard_source": None,
        "keyboard_scope": None,
        "keyboard_input_method": "\n".join(
            line.strip() for line in lines if re.search(rf"\b{fields}\s*=", line)
        )
        or None,
    }
    headers = [index for index, line in enumerate(lines) if line == "Input Method Manager Service state:"]
    manager = section(lines, headers[0]) if len(headers) == 1 else []
    scope = "\n".join(manager)
    manager_values = set(re.findall(r"(?<!\S)mInputShown\s*=\s*(\S+)", scope))
    users = re.findall(r"^\s*UserId\s*=\s*(\d+)\s*$", scope, re.MULTILINE)
    current = re.findall(r"(?<!\S)mCurrentImeUserId\s*=\s*(\S+)", scope)
    user_scope_valid = (
        not users and not current or (len(users) == len(current) == 1 and users[0] == current[0])
    )
    if users:
        user_headers = [
            index for index, line in enumerate(manager) if re.fullmatch(r"\s*UserId\s*=\s*\d+\s*", line)
        ]
        manager = section(manager, user_headers[0]) if len(user_headers) == 1 else []
    visibility = [index for index, line in enumerate(manager) if line.strip() == "mVisibilityStateComputer:"]
    if len(visibility) == 1:
        manager = section(manager, visibility[0])
    elif visibility or users or current:
        manager = []
    # Historical IMMS dumps place mInputShown directly in the manager body.
    indent = min((len(line) - len(line.lstrip()) for line in manager if line.strip()), default=0)
    scope = "\n".join(line for line in manager if len(line) - len(line.lstrip()) == indent)
    values = set(re.findall(r"(?<!\S)mInputShown\s*=\s*(\S+)", scope))
    if user_scope_valid and values == manager_values and values in ({"true"}, {"false"}):
        diagnostics["keyboard_source"] = "dumpsys_input_method"
        diagnostics["keyboard_scope"] = (
            "InputMethodManagerService"
            + (f"/UserId={users[0]}" if users else "")
            + ("/mVisibilityStateComputer" if visibility else "")
        )
        return values == {"true"}, diagnostics
    diagnostics["keyboard"] = "Keyboard state is missing or ambiguous"
    return None, diagnostics


class AndroidObserver:
    def __init__(self, adb: AdbClient, hierarchy: ReadOnlyUiautomator, evidence_dir: Path):
        self.adb = adb
        self.hierarchy = hierarchy
        self.evidence_dir = evidence_dir
        self.evidence_dir.mkdir(parents=True, exist_ok=True)

    def _read_keyboard(self, diagnostics: dict, timings_ms: dict) -> bool | None:
        diagnostics["keyboard_source"] = None
        try:
            with timed("observer.keyboard", measurements=timings_ms):
                keyboard, evidence = _input_method_keyboard_state(self.adb.read(["dumpsys", "input_method"]))
                diagnostics.update(evidence)
                return keyboard
        except AgentError as exc:
            diagnostics["keyboard"] = str(exc)
            diagnostics["keyboard_error"] = exc.as_dict()
        finally:
            diagnostics["keyboard_read_at"] = time.time()
        return None

    def _dump_hierarchy(self, mode: str) -> str:
        return self.hierarchy.dump_hierarchy(mode=mode)

    def read_tree(self, mode: str = "normal") -> TreeSnapshot:
        """Read and archive T0 alone, without collecting frame or focus data."""
        validate_hierarchy_mode(mode)
        timings_ms = {}
        with timed("observer.read_tree", measurements=timings_ms):
            diagnostics = {"capture_kind": "tree", "t0_dump_mode": mode}
            xml = ""
            package = None
            elements = []
            try:
                with timed("observer.t0", measurements=timings_ms):
                    xml = self._dump_hierarchy(mode)
                    elements, package = parse_hierarchy_with_package(xml)
            except (AgentError, ValueError) as exc:
                diagnostics["T0"] = str(exc)
                if isinstance(exc, AgentError):
                    diagnostics["T0_error"] = exc.as_dict()
            diagnostics["app_package_source"] = "xml" if package else None
            with timed("observer.evidence_files", measurements=timings_ms):
                xml_file = None
                if xml:
                    xml_file = self.evidence_dir / ("tree_" + uuid4().hex + ".xml")
                    xml_file.write_text(xml)
            captured_at = time.time()
        diagnostics["timings_ms"] = timings_ms
        return TreeSnapshot(
            elements=tuple(elements),
            app_package=package,
            xml_ref=str(xml_file) if xml_file else None,
            captured_at=captured_at,
            diagnostics=diagnostics,
        )

    def read_state(self, field: str) -> StateSnapshot:
        """Read fresh focus, plus keyboard state only when requested."""
        if field not in ("keyboard_open", "app_package"):
            raise AgentError("E_CONFIG", "Unknown state field", field=field)
        timings_ms = {}
        with timed("observer.read_state", measurements=timings_ms):
            diagnostics = {"capture_kind": "state", "state_field": field, "app_package_source": None}
            package = None
            keyboard = None
            try:
                with timed("observer.app_package", measurements=timings_ms):
                    windows = self.adb.read(["dumpsys", "window", "displays"])
                    package, focus = _focused_window_package(windows)
                    diagnostics["window_current_focus"] = focus
                    if package:
                        diagnostics["app_package_source"] = "dumpsys_window_mCurrentFocus"
            except AgentError as exc:
                diagnostics["window_focus_error"] = exc.as_dict()
            if field == "keyboard_open":
                keyboard = self._read_keyboard(diagnostics, timings_ms)
            captured_at = time.time()
        diagnostics["timings_ms"] = timings_ms
        return StateSnapshot(
            app_package=package,
            keyboard_open=keyboard,
            captured_at=captured_at,
            diagnostics=diagnostics,
        )

    def capture_context(
        self, *, tree_package: str | None = None, diagnostics: dict | None = None
    ) -> Observation | None:
        """Read geometry/focus/keyboard without pixels; Scene owns frame fallback."""
        timings_ms = {}
        diagnostics = diagnostics if diagnostics is not None else {}
        diagnostics.update({"capture_kind": "context", "T0": "skipped_for_context"})
        try:
            with timed("observer.capture_context", measurements=timings_ms):
                with timed("observer.context_geometry", measurements=timings_ms):
                    try:
                        windows = self.adb.read(["dumpsys", "window", "displays"])
                    except AgentError as exc:
                        diagnostics.update(
                            {
                                "context_unavailable_reason": "window_read_failed",
                                "window_focus_error": exc.as_dict(),
                            }
                        )
                        return None
                    finally:
                        diagnostics["window_read_at"] = time.time()
                    focus_package, focus = _focused_window_package(windows)
                    diagnostics["window_metadata"] = {
                        "app_package": focus_package,
                        "window_current_focus": focus,
                        "captured_at": diagnostics["window_read_at"],
                    }
                    context = _default_display_context(
                        windows, tree_package=tree_package, diagnostics=diagnostics
                    )
                if context is None:
                    return None
                width, height, rotation, package, diagnostics = context
                keyboard = self._read_keyboard(diagnostics, timings_ms)
                if keyboard is None:
                    diagnostics["context_unavailable_reason"] = "keyboard_unavailable"
                    return None
                diagnostics["keyboard_metadata"] = {
                    "keyboard_open": keyboard,
                    "captured_at": diagnostics["keyboard_read_at"],
                    "diagnostics": {
                        key: value for key, value in diagnostics.items() if key.startswith("keyboard_")
                    },
                }
                orientation = "portrait" if height >= width else "landscape"
                metadata = [width, height, orientation, rotation, package, keyboard]
                signature = hashlib.sha256(json.dumps(metadata, separators=(",", ":")).encode()).hexdigest()
                observation = Observation(
                    observation_id="obs_" + uuid4().hex,
                    captured_at=time.time(),
                    screen_width=width,
                    screen_height=height,
                    orientation=orientation,
                    app_package=package,
                    keyboard_open=keyboard,
                    layout_signature="context:" + signature,
                    diagnostics=diagnostics,
                )
        finally:
            diagnostics["timings_ms"] = timings_ms
        observation.diagnostics["timings_ms"] = timings_ms
        return observation

    def capture_frame(self, *, context_metadata: dict | None = None) -> Observation:
        """Read pixels, reusing only metadata supplied by the current Scene's input interval."""
        timings_ms = {}
        with timed("observer.capture", measurements=timings_ms):
            identity = "obs_" + uuid4().hex
            diagnostics = {
                "capture_kind": "frame_probe",
                "T0": "skipped_for_frame_probe",
                "app_package_source": None,
            }
            package = None
            window = (context_metadata or {}).get("window")
            if window is not None:
                package = window["app_package"]
                diagnostics["window_current_focus"] = window["window_current_focus"]
                diagnostics["window_read_at"] = window["captured_at"]
                diagnostics["metadata_reuse"] = {"window": {"captured_at": window["captured_at"]}}
            else:
                try:
                    with timed("observer.package_fallback", measurements=timings_ms):
                        windows = self.adb.read(["dumpsys", "window", "displays"])
                        package, focus = _focused_window_package(windows)
                        diagnostics["window_current_focus"] = focus
                except AgentError as exc:
                    diagnostics["window_focus_error"] = exc.as_dict()
                finally:
                    diagnostics["window_read_at"] = time.time()
            if package:
                diagnostics["app_package_source"] = "dumpsys_window_mCurrentFocus"
            with timed("observer.screenshot", measurements=timings_ms):
                png = self.adb.screenshot()
            with timed("observer.image_processing", measurements=timings_ms):
                with Image.open(io.BytesIO(png)) as image:
                    width, height = image.size
                    gray = image.convert("L")
                    small = gray.resize((64, 128))
                    signature = hashlib.sha256(bytes(v // 16 for v in small.tobytes())).hexdigest()
                    diagnostics["frame_sha256"] = hashlib.sha256(image.convert("RGB").tobytes()).hexdigest()
                    # Reject black/near-uniform secure frames, including a thin
                    # status bar over otherwise unreadable phone content.
                    diagnostics["frame_reusable"] = max(gray.histogram()) < width * height * 0.98
            with timed("observer.evidence_files", measurements=timings_ms):
                screenshot = self.evidence_dir / (identity + ".png")
                screenshot.write_bytes(png)
            keyboard_metadata = (context_metadata or {}).get("keyboard")
            if keyboard_metadata is not None:
                keyboard = keyboard_metadata["keyboard_open"]
                diagnostics.update(keyboard_metadata["diagnostics"])
                diagnostics.setdefault("metadata_reuse", {})["keyboard"] = {
                    "captured_at": keyboard_metadata["captured_at"]
                }
            else:
                keyboard = self._read_keyboard(diagnostics, timings_ms)
            observation = Observation(
                observation_id=identity,
                captured_at=time.time(),
                screen_width=width,
                screen_height=height,
                orientation="portrait" if height >= width else "landscape",
                app_package=package,
                screenshot_ref=str(screenshot),
                keyboard_open=keyboard,
                layout_signature=signature,
                image_hash=signature,
                diagnostics=diagnostics,
            )
        observation.diagnostics["timings_ms"] = timings_ms
        return observation
