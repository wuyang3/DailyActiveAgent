"""Read-only U0 capability probe. No Runtime actions or device configuration."""

import json
import os
import resource
import selectors
import time
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.device.adb import AdbClient
from phone_agent.device.input_events import TouchEventParser, parse_input_capabilities


def probe_input_capabilities(config, output_dir: Path) -> dict:
    adb = AdbClient(config.device.serial, config.device.adb, config.device.read_timeout_seconds)
    raw = adb.input_capabilities()
    devices = parse_input_capabilities(raw)
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_path = output_dir / "input-capabilities.txt"
    raw_path.write_text(raw)
    result = {
        "stage": "U0",
        "probe": "input_capabilities",
        "status": "touch_device_found" if any(d["touchscreen"] for d in devices) else "unavailable",
        "captured_at": time.time(),
        "serial": adb.serial,
        "devices": devices,
        "raw_ref": str(raw_path),
        "touch_stream_verified": False,
    }
    (output_dir / "input-capabilities.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    )
    return result


def probe_input_state(config, output_dir: Path) -> dict:
    """Archive InputReader's read-only state for initial-contact investigation."""
    adb = AdbClient(config.device.serial, config.device.adb, config.device.read_timeout_seconds)
    raw = adb.read(["dumpsys", "input"])
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_path = output_dir / "input-reader-state.txt"
    raw_path.write_text(raw)
    return {"stage": "U0", "probe": "input_reader_state", "serial": adb.serial, "raw_ref": str(raw_path)}


def probe_touch_stream(config, output_dir: Path, device_path: str, seconds: float) -> dict:
    if not 0 < seconds <= 900:
        raise AgentError("E_CONFIG", "Probe duration must be within (0,900] seconds")
    capabilities = probe_input_capabilities(config, output_dir)
    selected = [d for d in capabilities["devices"] if d["path"] == device_path and d["touchscreen"]]
    if len(selected) != 1 or not selected[0]["tracking_ids"]:
        raise AgentError("E_PRECONDITION", "Probe requires a discovered Type-B touchscreen")
    adb = AdbClient(capabilities["serial"], config.device.adb, config.device.read_timeout_seconds)
    process = adb.open_input_events(device_path)
    parser = TouchEventParser()
    started, cpu_start = time.monotonic(), time.process_time()
    child_start = resource.getrusage(resource.RUSAGE_CHILDREN)
    events, buffers, byte_counts = [], {}, {"stdout": 0, "stderr": 0}
    summary_path = output_dir / "touch-stream.json"
    summary_path.write_text(
        json.dumps({"status": "listening", "pid": process.pid, "probe_pid": os.getpid(), "seconds": seconds})
    )
    print(
        json.dumps({"stage": "U0", "status": "listening", "node": device_path, "seconds": seconds}),
        flush=True,
    )
    try:
        with (
            selectors.DefaultSelector() as selector,
            (output_dir / "touch-raw.txt").open("wb") as raw,
            (output_dir / "touch-stderr.txt").open("wb") as errors,
            (output_dir / "touch-events.jsonl").open("w") as parsed,
        ):
            for label, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, label)
                buffers[label] = b""
            while selector.get_map() and time.monotonic() - started < seconds:
                for key, _ in selector.select(timeout=0.1):
                    block = os.read(key.fd, 16384)
                    label = key.data
                    if not block:
                        selector.unregister(key.fileobj)
                        continue
                    byte_counts[label] += len(block)
                    (raw if label == "stdout" else errors).write(block)
                    if label != "stdout":
                        continue
                    buffers[label] += block
                    while b"\n" in buffers[label]:
                        line, buffers[label] = buffers[label].split(b"\n", 1)
                        before = time.perf_counter()
                        event = parser.feed(line.decode(errors="replace"))
                        if event:
                            event.update(
                                received_monotonic=time.monotonic(),
                                parser_us=(time.perf_counter() - before) * 1e6,
                            )
                            events.append(event)
                            parsed.write(json.dumps(event) + "\n")
                            parsed.flush()
                    if len(buffers[label]) > 65536:
                        raise AgentError("E_DEVICE_READ", "Unexpected oversized input-event record")
    finally:
        natural_exit = process.poll()
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2)
        except Exception:
            process.kill()
            process.wait(timeout=2)
        for stream in (process.stdout, process.stderr):
            stream.close()
    child_end = resource.getrusage(resource.RUSAGE_CHILDREN)
    starts = sum(e["event"] == "start" for e in events)
    ends = sum(e["event"] == "end" for e in events)
    result = {
        "stage": "U0",
        "probe": "touch_stream",
        "status": "touch_stream_observed" if starts and ends else "no_complete_touch_observed",
        "serial": adb.serial,
        "node": device_path,
        "pid": process.pid,
        "probe_pid": os.getpid(),
        "elapsed_seconds": time.monotonic() - started,
        "events": events,
        "starts": starts,
        "ends": ends,
        "stream_gap": any(e["event"] == "stream_gap" for e in events),
        "input_active_at_end": bool(parser.slots),
        "stream_exited_before_cleanup": natural_exit,
        "ended_early": time.monotonic() - started < seconds,
        "bytes": byte_counts,
        "probe_host_cpu_ms": (time.process_time() - cpu_start) * 1000,
        "adb_client_cpu_ms": (
            (child_end.ru_utime + child_end.ru_stime) - (child_start.ru_utime + child_start.ru_stime)
        )
        * 1000,
        "phone_cpu_measured": False,
        "events_ref": str(output_dir / "touch-events.jsonl"),
    }
    summary_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result
