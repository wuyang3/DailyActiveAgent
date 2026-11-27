import json
import os
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path
from uuid import uuid4

from PIL import Image

from phone_agent.common.errors import AgentError
from phone_agent.config import AppConfig, WindowConfig, load_config, save_config
from phone_agent.device.adb import AdbClient
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.device.cua_mcp import CuaMcpTransport
from phone_agent.device.mapping import calibrate_scrcpy_initial_geometry, content_rectangle, window_scale


def _process_identity(pid: int) -> str | None:
    """Read birth time and the complete argv; a recycled PID cannot inherit ownership."""
    try:
        result = subprocess.run(
            ["ps", "-ww", "-p", str(pid), "-o", "lstart=", "-o", "args="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgentError("E_MIRROR_OWNERSHIP", "Cannot inspect the recorded mirror process") from exc
    if result.returncode == 1 and not result.stdout.strip():
        return None
    if result.returncode:
        raise AgentError("E_MIRROR_OWNERSHIP", "Cannot establish the mirror process identity")
    return " ".join(result.stdout.split()) or None


def _write_record(artifacts: Path, record: dict) -> None:
    temporary = artifacts / f".mirror_{uuid4().hex}.tmp"
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(artifacts / "mirror.json")
    finally:
        temporary.unlink(missing_ok=True)


def _process_details(pid: int) -> tuple[str, str]:
    """Read current executable and untruncated argv for the legacy-record gate."""
    values = []
    for field in ("comm=", "args="):
        try:
            result = subprocess.run(
                ["ps", "-ww", "-p", str(pid), "-o", field],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AgentError("E_MIRROR_NOT_OWNED", "Cannot verify the legacy mirror process") from exc
        if result.returncode or not result.stdout.strip():
            raise AgentError("E_MIRROR_NOT_OWNED", "Legacy mirror process metadata is unavailable")
        values.append(result.stdout.strip())
    return values[0], values[1]


def _argument_value(command: str, name: str) -> str | None:
    # ps may print multi-word argv values without quotes. The historical command
    # uses long options; collect exactly the field up to the next option.
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    values = []
    for index, word in enumerate(words):
        if word == name or word.startswith(name + "="):
            parts = [word.split("=", 1)[1]] if "=" in word else []
            for following in words[index + 1 :]:
                if following.startswith("--"):
                    break
                parts.append(following)
            values.append(" ".join(parts))
    return values[0] if len(values) == 1 else None


def _legacy_proof(config: AppConfig, config_path: Path, record: dict, identity: str | None) -> dict:
    """Accept old windowdict records only with exact config and live-process proof."""
    serial = config.device.serial
    if not serial or record.get("title") != "Phone Agent " + serial or record.get("serial", serial) != serial:
        raise AgentError("E_MIRROR_NOT_OWNED", "Legacy record title/serial does not match this configuration")
    proof = {
        "config_path": str(config_path.resolve()),
        "pid": record["pid"],
        "window_id": record["window_id"],
        "title": record["title"],
        "serial": serial,
        "verified_at": time.time(),
    }
    if identity is None:
        return {**proof, "process_absent": True}
    executable, arguments = _process_details(record["pid"])
    expected_executable = shutil.which(config.mirror.executable)
    if not expected_executable or Path(executable).resolve() != Path(expected_executable).resolve():
        raise AgentError("E_MIRROR_NOT_OWNED", "Legacy process executable does not match configured scrcpy")
    if (
        _argument_value(arguments, "--serial") != serial
        or _argument_value(arguments, "--window-title") != record["title"]
    ):
        raise AgentError("E_MIRROR_NOT_OWNED", "Legacy process serial/title arguments do not exactly match")
    return {
        **proof,
        "process_executable": executable,
        "process_arguments": arguments,
        "observed_process_identity": identity,
    }


def _initial_window(config: AppConfig, frame, device_size: tuple[int, int]) -> WindowConfig:
    width, height = device_size
    # Bounds and capture pixels must describe the same usable, non-placeholder frame.
    window_scale(frame.width, frame.height, frame.bounds)
    if config.mirror.borderless:
        if abs(frame.bounds["height"] - config.mirror.window_height) > 1:
            raise AgentError("E_MAPPING_UNAVAILABLE", "Initial scrcpy client height is not ready")
        expected_width = int(config.mirror.window_height * width / height)
        if abs(frame.bounds["width"] - expected_width) > 1:
            raise AgentError("E_MAPPING_UNAVAILABLE", "Initial scrcpy client width is not ready")
        content_rectangle(frame.width, frame.height, width, height, borderless=True)
        return WindowConfig(pid=frame.pid, window_id=frame.window_id, borderless=True)
    calibration = calibrate_scrcpy_initial_geometry(
        frame.width,
        frame.height,
        width,
        height,
        frame.bounds,
        config.mirror.window_height,
    )
    return WindowConfig(pid=frame.pid, window_id=frame.window_id, content_calibration=calibration)


def start_mirror(
    config: AppConfig,
    config_path: Path,
    artifacts: Path,
    *,
    timeout_seconds: float = 15,
    stable_frames: int = 3,
    transport: CuaMcpTransport | None = None,
) -> dict:
    """Launch one owned, movable scrcpy window and bind only stable video geometry.

    Position/height are logical desktop coordinates. Titlebar calibration is
    restricted to our own initial aspect-preserving launch; all raw sizes are
    retained alongside the ownership record and persisted config.
    """
    if timeout_seconds <= 0 or stable_frames < 2:
        raise AgentError("E_MIRROR_START", "A positive timeout and at least two stable frames are required")
    executable = shutil.which(config.mirror.executable)
    if not executable:
        raise AgentError(
            "E_SCRCPY_MISSING", "scrcpy executable was not found", executable=config.mirror.executable
        )
    if not config.mirror.mouse_mode or not config.mirror.keyboard_mode:
        raise AgentError("E_INJECTION_UNSELECTED", "Select mouse and keyboard modes for this experiment")
    adb = AdbClient(config.device.serial, config.device.adb, config.device.read_timeout_seconds)
    serial = config.device.serial or adb.select_device()
    adb.serial = serial
    title_prefix = "Phone Agent " + serial
    instance_id = uuid4().hex
    title = title_prefix + " [" + instance_id + "]"
    driver = CuaDriver(
        None, None, config.driver.executable, config.driver.timeout_seconds, transport=transport
    )
    existing = [
        item
        for item in driver.list_windows()
        if item.get("title") == title_prefix or item.get("title", "").startswith(title_prefix + " [")
    ]
    if existing:
        raise AgentError(
            "E_MIRROR_EXISTS",
            "A mirror with this device title already exists; bind it instead",
            windows=existing,
        )
    artifacts.mkdir(parents=True, exist_ok=True)
    # This is a read-only screenshot, retained as startup geometry evidence.
    phone_path = artifacts / "phone_start.png"
    phone_path.write_bytes(adb.screenshot())
    try:
        with Image.open(phone_path) as image:
            device_size = image.size
    except (OSError, ValueError) as exc:
        raise AgentError("E_MIRROR_START", "Cannot read the device's startup screenshot dimensions") from exc
    command = [
        executable,
        "--serial",
        serial,
        "--window-title",
        title,
        "--window-x",
        str(config.mirror.window_x),
        "--window-y",
        str(config.mirror.window_y),
        "--window-height",
        str(config.mirror.window_height),
        "--no-audio",
        "--max-fps",
        str(config.mirror.max_fps),
        "--mouse",
        config.mirror.mouse_mode,
        "--keyboard",
        config.mirror.keyboard_mode,
    ]
    if config.mirror.borderless:
        command.append("--window-borderless")
    environment = {
        **os.environ,
        "ADB": shutil.which(config.device.adb) or config.device.adb,
        "SDL_WINDOW_ACTIVATE_WHEN_SHOWN": "0",
        "SDL_WINDOW_ACTIVATE_WHEN_RAISED": "0",
    }
    if config.mirror.macos_input_compat:
        from .macos_compat import compatibility_environment

        environment.update(
            compatibility_environment(driver, title, artifacts, target_executable=Path(executable))
        )
    with (artifacts / "scrcpy.log").open("ab") as output:
        process = subprocess.Popen(
            command,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=environment,
        )
    record = {
        "owner": "phone_agent",
        "version": 1,
        "instance_id": instance_id,
        "state": "starting",
        "pid": process.pid,
        "window_id": None,
        "title": title,
        "serial": serial,
        "config_path": str(config_path.resolve()),
        "command": command,
    }
    last_geometry = None
    consecutive = 0
    attempts = 0
    last_error = None
    try:
        record["process_identity"] = _process_identity(process.pid)
        if not record["process_identity"]:
            raise AgentError("E_MIRROR_START", "scrcpy exited before ownership could be recorded")
        _write_record(artifacts, record)
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise AgentError("E_MIRROR_START", "scrcpy exited", log=str(artifacts / "scrcpy.log"))
            attempts += 1
            try:
                windows = [
                    item
                    for item in driver.list_windows()
                    if item.get("pid") == process.pid and item.get("title") == title
                ]
                if len(windows) != 1:
                    raise AgentError("E_MAPPING_UNAVAILABLE", "Waiting for one exact owned mirror window")
                item = windows[0]
                driver.pid, driver.window_id = process.pid, item["window_id"]
                frame = driver.capture_window(artifacts / f"startup_{attempts}.png")
                if (frame.pid, frame.window_id) != (process.pid, item["window_id"]):
                    raise AgentError(
                        "E_MAPPING_UNAVAILABLE", "Captured mirror identity changed during startup"
                    )
                window = _initial_window(config, frame, device_size)
                geometry = (
                    frame.window_id,
                    frame.width,
                    frame.height,
                    frame.bounds["width"],
                    frame.bounds["height"],
                )
            except (AgentError, OSError, ValueError) as exc:
                last_error = str(exc)
                last_geometry, consecutive = None, 0
                time.sleep(0.25)
                continue
            consecutive = consecutive + 1 if geometry == last_geometry else 1
            last_geometry = geometry
            if consecutive >= stable_frames:
                if config.mirror.macos_input_compat:
                    from .macos_compat import verify_ingress_ready

                    try:
                        source_pid = int(environment["PHONE_AGENT_CUA_SOURCE_PID"])
                    except (KeyError, TypeError, ValueError) as exc:
                        raise AgentError(
                            "E_COMPAT_NOT_READY", "Compatibility source PID is unavailable"
                        ) from exc
                    if source_pid <= 0:
                        raise AgentError("E_COMPAT_NOT_READY", "Compatibility source PID must be positive")
                    record["input_compatibility"] = verify_ingress_ready(artifacts, source_pid, title)
                updated = config.model_copy(
                    update={
                        "device": config.device.model_copy(update={"serial": serial}),
                        "window": window,
                    }
                )
                record.update(
                    state="running",
                    window_id=frame.window_id,
                    window=item,
                    startup_frame={"width": frame.width, "height": frame.height, "bounds": frame.bounds},
                    calibration=window.content_calibration.model_dump(mode="json")
                    if window.content_calibration
                    else None,
                )
                _write_record(artifacts, record)
                save_config(config_path, updated)
                return {
                    "status": "started",
                    "window": item,
                    "config": str(config_path),
                    "command": command,
                    "ownership_path": str(artifacts / "mirror.json"),
                    "calibration": record["calibration"],
                    "input_compatibility": record.get("input_compatibility"),
                    "stable_frames": consecutive,
                }
            time.sleep(0.25)
        raise AgentError(
            "E_MIRROR_START",
            "No valid stable mirror frame was ready",
            pid=process.pid,
            last_error=last_error,
            log=str(artifacts / "scrcpy.log"),
        )
    except Exception:
        # Popen owns this exact child. No name matching or global process teardown.
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        record["state"] = "failed"
        _write_record(artifacts, record)
        raise


def stop_mirror(
    config: AppConfig,
    config_path: Path,
    artifacts: Path,
    *,
    timeout_seconds: float = 3,
    transport: CuaMcpTransport | None = None,
) -> dict:
    """Stop only the exact recorded mirror, including a strictly proven old-format start.

    Birth time, argv, unique title, exact window id and config provenance must all
    agree before SIGTERM. No kill-by-name, process-group kill or driver kill_app.
    """
    path = artifacts / "mirror.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AgentError("E_MIRROR_NOT_OWNED", "No readable software-owned mirror record exists") from exc
    if not isinstance(record, dict):
        raise AgentError("E_MIRROR_NOT_OWNED", "Mirror record must be a mapping")
    legacy = "owner" not in record and "version" not in record
    if not legacy and (record.get("owner") != "phone_agent" or record.get("version") != 1):
        raise AgentError("E_MIRROR_NOT_OWNED", "Record does not identify a software-owned mirror")
    if not legacy and record.get("config_path") != str(config_path.resolve()):
        raise AgentError("E_MIRROR_NOT_OWNED", "Mirror record belongs to another configuration")
    if record.get("state") == "stopped":
        return {
            "status": "already_stopped",
            "pid": record.get("pid"),
            "window_id": record.get("window_id"),
            "legacy_format": legacy,
        }
    pid, window_id = record.get("pid"), record.get("window_id")
    if (
        not isinstance(pid, int)
        or isinstance(pid, bool)
        or pid <= 0
        or not isinstance(window_id, int)
        or isinstance(window_id, bool)
        or window_id <= 0
    ):
        raise AgentError("E_MIRROR_NOT_OWNED", "Mirror ownership record is incomplete")
    if (config.window.pid, config.window.window_id) != (pid, window_id):
        raise AgentError("E_MIRROR_NOT_OWNED", "Current binding differs from the recorded mirror")
    identity = _process_identity(pid)
    if legacy:
        record["legacy_format"] = True
        record["stop_validation"] = _legacy_proof(config, config_path, record, identity)
    elif (
        not record.get("process_identity")
        or not isinstance(record.get("instance_id"), str)
        or not isinstance(record.get("title"), str)
        or not record["title"].endswith("[" + record["instance_id"] + "]")
    ):
        raise AgentError("E_MIRROR_NOT_OWNED", "Mirror ownership record is incomplete")
    if identity is not None:
        if not legacy and identity != record["process_identity"]:
            raise AgentError("E_MIRROR_NOT_OWNED", "Recorded PID has been reused; no signal was sent")
        driver = CuaDriver(
            pid, window_id, config.driver.executable, config.driver.timeout_seconds, transport=transport
        )
        window = driver.ensure_target()
        if window.get("title") != record["title"]:
            raise AgentError("E_MIRROR_NOT_OWNED", "Window identity differs; no signal was sent")
        # Re-read process identity immediately before signalling the exact PID.
        if _process_identity(pid) != identity:
            raise AgentError("E_MIRROR_NOT_OWNED", "Mirror process changed before stop")
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        if legacy:
            record["stop_validation"]["signal"] = "SIGTERM"
        deadline = time.monotonic() + max(0, timeout_seconds)
        while time.monotonic() < deadline and _process_identity(pid) == identity:
            time.sleep(0.1)
        if _process_identity(pid) == identity:
            record["state"] = "stopping"
            _write_record(artifacts, record)
            return {"status": "stopping", "pid": pid, "window_id": window_id, "legacy_format": legacy}
    # Preserve any concurrently updated settings/binding on disk.
    current = load_config(config_path)
    if (current.window.pid, current.window.window_id) == (pid, window_id):
        save_config(config_path, current.model_copy(update={"window": WindowConfig()}))
    record["state"] = "stopped"
    _write_record(artifacts, record)
    return {
        "status": "stopped" if identity else "already_stopped",
        "pid": pid,
        "window_id": window_id,
        "legacy_format": legacy,
    }
