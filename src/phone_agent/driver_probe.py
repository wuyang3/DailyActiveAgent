"""Isolate driver event delivery in a temporary native window, without a phone."""

import hashlib
import json
import os
import platform
import subprocess
import tempfile
import time
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.config import AppConfig
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.device.cua_mcp import CuaMcpTransport


def _events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def run_probe(
    config: AppConfig,
    output: Path,
    backend: str = "native",
    sdl_prefix: Path = Path("/usr/local"),
    compatibility_library: Path | None = None,
    text: str | None = None,
    keys: list[str] | None = None,
    hold_ms: int | None = None,
    *,
    transport: CuaMcpTransport | None = None,
) -> dict:
    """Send one click and one drag only to the child diagnostic window."""
    if platform.system() != "Darwin":
        raise AgentError("E_PLATFORM", "The native event probe requires macOS")
    if hold_ms is not None and not 50 <= hold_ms <= 10000:
        raise AgentError("E_CONFIG", "Probe hold duration must be between 50 and 10000ms")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).with_name("device") / (
        "sdl_event_probe.c" if backend == "sdl" else "window_event_probe.swift"
    )
    cache = Path(tempfile.gettempdir()) / "phone-agent-native-probe"
    cache.mkdir(exist_ok=True)
    executable = cache / (
        "probe_" + hashlib.sha256(source.read_bytes() + str(sdl_prefix).encode()).hexdigest()[:16]
    )
    if not executable.exists():
        command = (
            [
                "/usr/bin/clang",
                str(source),
                "-I" + str(sdl_prefix / "include"),
                "-L" + str(sdl_prefix / "lib"),
                "-lSDL3",
                "-Wl,-rpath," + str(sdl_prefix / "lib"),
                "-o",
                str(executable),
            ]
            if backend == "sdl"
            else [
                "/usr/bin/swiftc",
                "-module-cache-path",
                str(cache / "modules"),
                str(source),
                "-o",
                str(executable),
            ]
        )
        compile_result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if compile_result.returncode:
            raise AgentError(
                "E_PROBE_BUILD", "Native probe compilation failed", diagnostic=compile_result.stderr[-3000:]
            )
    events_path = output / "events.jsonl"
    events_path.unlink(missing_ok=True)
    with (output / "process.log").open("w") as log:
        environment = {
            **os.environ,
            "SDL_WINDOW_ACTIVATE_WHEN_SHOWN": "0",
            "SDL_WINDOW_ACTIVATE_WHEN_RAISED": "0",
        }
        if compatibility_library:
            inspector = CuaDriver(
                None, None, config.driver.executable, config.driver.timeout_seconds, transport=transport
            )
            if compatibility_library == Path("auto"):
                from phone_agent.device.macos_compat import compatibility_environment

                environment = {
                    **environment,
                    **compatibility_environment(
                        inspector,
                        "Phone Agent Driver Probe",
                        output,
                        target_executable=executable,
                    ),
                }
            else:
                permissions = inspector.structured(inspector.call("check_permissions", {"prompt": False}))
                source_pid = permissions.get("source", {}).get("pid")
                if not source_pid:
                    raise AgentError("E_PROBE_START", "Cannot identify the cua-driver daemon")
                environment = {
                    **environment,
                    "DYLD_INSERT_LIBRARIES": str(compatibility_library.resolve()),
                    "PHONE_AGENT_CUA_SOURCE_PID": str(source_pid),
                    "PHONE_AGENT_CUA_WINDOW_TITLE": "Phone Agent Driver Probe",
                    "PHONE_AGENT_CUA_TARGET_EXECUTABLE": str(executable.resolve()),
                    "PHONE_AGENT_CUA_INGRESS_LOG": str(output / "ingress.jsonl"),
                }
        process = subprocess.Popen(
            [str(executable), str(events_path)], stdout=log, stderr=log, env=environment
        )
        try:
            ready = None
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and process.poll() is None:
                ready = next((v for v in _events(events_path) if v.get("event") == "ready"), None)
                if ready:
                    break
                time.sleep(0.1)
            if not ready or ready["pid"] != process.pid:
                raise AgentError("E_PROBE_START", "Native diagnostic window did not become ready")
            driver = CuaDriver(
                process.pid,
                ready.get("window_id"),
                config.driver.executable,
                config.driver.timeout_seconds,
                transport=transport,
            )
            if backend == "sdl":
                windows = [v for v in driver.list_windows() if v.get("title") == ready["window_title"]]
                if len(windows) != 1:
                    raise AgentError("E_PROBE_START", "Cannot bind the unique SDL probe window")
                driver.window_id = windows[0]["window_id"]
            driver.capture_window(output / "before.png")
            before = driver.desktop_state()
            click = driver.deliver("tap", (120, 120))
            time.sleep(0.2)
            after_click = _events(events_path)
            driver.capture_window(output / "after-click.png")
            drag = driver.deliver("swipe", (120, 120), end=(260, 240), duration_ms=400)
            time.sleep(0.2)
            final_events = _events(events_path)
            driver.capture_window(output / "after-drag.png")
            hold = None
            events_after_hold = None
            if hold_ms is not None:
                hold = driver.deliver("long_press", (120, 120), duration_ms=hold_ms)
                time.sleep(0.2)
                events_after_hold = _events(events_path)
            keyboard = None
            events_after_text = None
            if text is not None:
                # Preserve the focus produced by the click/drag experiment. No
                # extra click, app activation or makeKeyWindow before typing.
                try:
                    keyboard = driver.structured(
                        driver.call(
                            "type_text",
                            {**driver._keyboard_target(), "text": text, "delay_ms": 30},
                        )
                    )
                except AgentError as exc:
                    keyboard = exc.as_dict()
                time.sleep(0.2)
                events_after_text = _events(events_path)
                driver.capture_window(output / "after-text.png")
            hotkey = None
            events_after_hotkey = None
            if keys:
                hotkey = driver.structured(driver.call("hotkey", {**driver._keyboard_target(), "keys": keys}))
                time.sleep(0.2)
                events_after_hotkey = _events(events_path)
            result = {
                "target": "isolated_" + backend + "_test_window",
                "pid": process.pid,
                "window_id": driver.window_id,
                "desktop_before": before,
                "desktop_after": driver.desktop_state(),
                "click_ack": click,
                "events_after_click": after_click,
                "drag_ack": drag,
                "events": final_events,
            }
            if text is not None:
                result.update(keyboard_ack=keyboard, events_after_text=events_after_text)
            if keys:
                result.update(hotkey_ack=hotkey, events_after_hotkey=events_after_hotkey)
            if hold_ms is not None:
                result.update(hold_ack=hold, events_after_hold=events_after_hold)
            (output / "report.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
            return result
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
