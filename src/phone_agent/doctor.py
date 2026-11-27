import json
import platform
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.config import AppConfig
from phone_agent.device.adb import AdbClient
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.device.cua_mcp import CuaMcpTransport
from phone_agent.native_resources import components, inspect_resource
from phone_agent.perception.rapid import check_rapid_ocr_installation


def doctor(
    config: AppConfig,
    output: Path | None = None,
    *,
    native_cache_dir: Path | None = None,
    transport: CuaMcpTransport | None = None,
) -> dict:
    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "host": {"platform": platform.platform(), "architecture": platform.machine()},
        "executables": {
            name: shutil.which(exe)
            for name, exe in {
                "adb": config.device.adb,
                "scrcpy": config.mirror.executable,
                "cua-driver": config.driver.executable,
            }.items()
        },
        "checks": {},
        "ready": False,
    }
    checks = report["checks"]
    for label, command in {
        "adb_version": [config.device.adb, "version"],
        "driver_version": [config.driver.executable, "--version"],
        "scrcpy_version": [config.mirror.executable, "--version"],
        "driver_permissions": [config.driver.executable, "permissions", "status", "--json"],
    }.items():
        try:
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=8
            )
            text = result.stdout.strip() or result.stderr.strip()
            try:
                text = json.loads(text)
            except ValueError:
                pass
            checks[label] = {"ok": result.returncode == 0, "result": text}
            if label == "driver_permissions":
                checks[label]["ok"] = (
                    isinstance(text, dict)
                    and text.get("accessibility") is True
                    and (text.get("screen_recording") is True)
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks[label] = {"ok": False, "error": str(exc)}
    try:
        devices = AdbClient(config.device.serial, config.device.adb, 5).devices()
        selected = [
            item
            for item in devices
            if item["state"] == "device"
            and (not config.device.serial or item["serial"] == config.device.serial)
        ]
        checks["devices"] = {"ok": len(selected) == 1, "devices": devices}
    except AgentError as exc:
        checks["devices"] = {"ok": False, "error": str(exc)}
    try:
        driver = CuaDriver(
            config.window.pid, config.window.window_id, config.driver.executable, 5, transport=transport
        )
        windows = driver.list_windows()
        candidates = [
            item
            for item in windows
            if "scrcpy" in item.get("app_name", "").lower()
            or item.get("title", "").startswith("Phone Agent ")
            or item.get("window_id") == config.window.window_id
        ]
        checks["windows"] = {"ok": True, "mirror_candidates": candidates}
        if config.window.pid and config.window.window_id:
            checks["binding"] = {"ok": bool(driver.ensure_target())}
        else:
            checks["binding"] = {"ok": False, "reason": "No exact mirror window bound"}
    except AgentError as exc:
        checks["windows"] = {"ok": False, "error": str(exc)}
        checks["binding"] = {"ok": False}
    checks["mapping"] = {
        "ok": config.window.content_rect is not None
        or config.window.borderless
        or config.window.content_calibration is not None
    }
    checks["uiautomator"] = {
        "configured": True,
        "mode": "existing_rpc" if config.device.uiautomator_endpoint else "builtin_stdout_dump",
        "live_verified": False,
        "endpoint": config.device.uiautomator_endpoint,
        "note": "Hierarchy acquisition is checked on observation; builtin dump needs device validation",
    }
    required = set()
    if platform.system() == "Darwin":
        required.add("clipboard")
    if config.perception.ocr_enabled and config.perception.ocr_backend == "macos_vision":
        required.add("vision_ocr")
    if config.mirror.macos_input_compat:
        required.add("sdl_ingress")
    resources = {}
    for component in components():
        try:
            resource = inspect_resource(component, cache_dir=native_cache_dir)
        except AgentError as exc:
            resource = {
                "component": component,
                "ready": False,
                **exc.as_dict(),
                "repair_command": f"phone-agent native-prepare {component}",
            }
        resources[component] = {**resource, "required": component in required}
    report["native_resources"] = resources
    probe = Path(__file__).with_name("device") / "window_event_probe.swift"
    report["diagnostic_resources"] = {
        "window_event_probe": {
            "purpose": "driver ingress diagnostics",
            "source_path": str(probe.resolve()),
            "source_available": probe.is_file(),
            "mode": "swift_source",
            "runtime_required": False,
            "note": "Used only by the explicit probe-driver command",
        }
    }
    checks["ocr"] = {
        "enabled": config.perception.ocr_enabled,
        "backend": config.perception.ocr_backend,
        "native_component": "vision_ocr" if config.perception.ocr_backend == "macos_vision" else None,
    }
    if config.perception.ocr_enabled and config.perception.ocr_backend == "rapidocr":
        try:
            check_rapid_ocr_installation()
        except AgentError as exc:
            checks["ocr"].update(
                ok=False,
                **exc.as_dict(),
                repair_command="Reinstall computer-phone-agent and its dependencies",
            )
        else:
            checks["ocr"]["ok"] = True
    report["installation_ready"] = (
        all(report["executables"].values())
        and all(checks[name].get("ok") for name in ("adb_version", "driver_version", "scrcpy_version"))
        and all(resources[name]["ready"] for name in required)
        and checks["ocr"].get("ok", True)
    )
    report["device_ready"] = checks["devices"].get("ok", False)
    report["mirror_ready"] = all(
        checks[name].get("ok") for name in ("binding", "mapping", "driver_permissions")
    )
    report["ready"] = all(report[key] for key in ("installation_ready", "device_ready", "mirror_ready"))
    report["live_input_verified"] = False
    report["next_steps"] = [
        *(resources[name]["repair_command"] for name in sorted(required) if not resources[name]["ready"]),
        *([checks["ocr"]["repair_command"]] if "repair_command" in checks["ocr"] else []),
        "Connect and authorize one Android device",
        "Start or bind a mirror with measured content geometry and explicitly selected input modes",
        "Observe through the built-in read-only hierarchy dump and configured OCR",
        "Use the persistent debug session or MCP for observation/action/verification",
    ]
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report
