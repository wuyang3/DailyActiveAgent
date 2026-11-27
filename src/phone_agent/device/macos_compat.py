"""Resolve an explicitly prepared compatibility adapter for an owned SDL window."""

import json
import platform
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.native_resources import resolve_resource


def compatibility_environment(
    driver: CuaDriver,
    window_title: str,
    artifacts: Path,
    *,
    target_executable: Path,
    cache_dir: Path | None = None,
) -> dict[str, str]:
    if platform.system() != "Darwin":
        raise AgentError("E_CONFIG", "The cua/SDL compatibility adapter requires macOS")
    library = resolve_resource("sdl_ingress", cache_dir=cache_dir)
    permissions = driver.structured(driver.call("check_permissions", {"prompt": False}))
    source = permissions.get("source", {})
    pid = source.get("pid")
    if source.get("attribution") != "driver-daemon" or not isinstance(pid, int) or pid <= 0:
        raise AgentError("E_DRIVER_UNAVAILABLE", "Cannot identify the driver daemon for window ingress")
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "ingress.jsonl").unlink(missing_ok=True)
    return {
        "DYLD_INSERT_LIBRARIES": str(library),
        "PHONE_AGENT_CUA_SOURCE_PID": str(pid),
        "PHONE_AGENT_CUA_WINDOW_TITLE": window_title,
        "PHONE_AGENT_CUA_TARGET_EXECUTABLE": str(target_executable.resolve()),
        "PHONE_AGENT_CUA_INGRESS_LOG": str((artifacts / "ingress.jsonl").resolve()),
    }


def verify_ingress_ready(artifacts: Path, source_pid: int, window_title: str) -> dict:
    """Confirm the requested adapter actually loaded in the launched process."""
    path = artifacts / "ingress.jsonl"
    try:
        records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError) as exc:
        raise AgentError(
            "E_COMPAT_NOT_READY", "No readable ingress startup acknowledgement", path=str(path)
        ) from exc
    ready = next(
        (
            record
            for record in records
            if record.get("action") == "ready"
            and record.get("source_pid") == source_pid
            and record.get("window_title") == window_title
        ),
        None,
    )
    if ready is None:
        raise AgentError("E_COMPAT_NOT_READY", "Ingress acknowledgement differs from this mirror instance")
    if ready.get("adapter_version", 1) >= 2 and not ready.get("keyboard_receiver_available"):
        raise AgentError("E_COMPAT_NOT_READY", "Required SDL keyboard receiver symbols are unavailable")
    return ready
