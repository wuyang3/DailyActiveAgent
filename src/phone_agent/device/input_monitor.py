"""Device-local input continuity state, with owned read-only source lifetimes.

Public action methods only touch memory. Startup does the fixed capability read,
opens getevent before the one InputReader snapshot, and replays the owned mirror
journal. A missing channel stays unready. Gaps are terminal for that instance;
create a new monitor after reconnect/restart. No timer ever releases held input.
"""

import copy
import json
import os
import select
import selectors
import stat
import subprocess
import threading
import uuid
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.device.input_events import (
    MirrorEventParser,
    TouchEventParser,
    parse_input_capabilities,
    parse_touch_state,
)

_MAX_BUFFER = 262144


class _ProcessWatch:
    """Watch the exact process lifetime, including exit followed by PID reuse."""

    def __init__(self, pid):
        self.queue = None
        self.pidfd = None
        if hasattr(select, "kqueue"):
            self.queue = select.kqueue()
            try:
                self.queue.control(
                    [
                        select.kevent(
                            pid,
                            filter=select.KQ_FILTER_PROC,
                            flags=select.KQ_EV_ADD,
                            fflags=select.KQ_NOTE_EXIT,
                        )
                    ],
                    0,
                    0,
                )
            except Exception:
                self.queue.close()
                raise
        elif hasattr(os, "pidfd_open"):
            self.pidfd = os.pidfd_open(pid)
        else:
            raise OSError("Exact mirror process lifetime notifications are unavailable")

    def alive(self):
        if self.queue is not None:
            return not self.queue.control([], 1, 0)
        return not select.select([self.pidfd], [], [], 0)[0]

    def close(self):
        if self.queue is not None:
            self.queue.close()
        if self.pidfd is not None:
            os.close(self.pidfd)


class InputMonitor:
    def __init__(
        self,
        adb=None,
        mirror_record_path=None,
        mirror_log_path=None,
        expected_pid=None,
        expected_window_id=None,
        *,
        touch_device=None,
    ):
        self.adb = adb
        self.mirror_record_path = Path(mirror_record_path) if mirror_record_path is not None else None
        self.mirror_log_path = Path(mirror_log_path) if mirror_log_path is not None else None
        self.expected_pid, self.expected_window_id = expected_pid, expected_window_id
        self.touch_device = copy.deepcopy(touch_device)
        self._lock = threading.RLock()
        self._lifecycle = threading.Lock()
        self._epoch, self._seq = uuid.uuid4().hex, 0
        self._ready = {"phone": False, "mirror": False}
        self._active = {"phone": False, "mirror": False}
        self._failed = set()
        self._runtime_tokens = set()
        self._stop_event = threading.Event()
        self._started = False
        self._threads = []
        self._phone = None
        self._mirror = None
        self._diagnostics = {"phone": {"status": "not_started"}, "mirror": {"status": "not_started"}}

    @property
    def startup_diagnostics(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._diagnostics)

    def _snapshot(self):
        return {
            "epoch": self._epoch,
            "seq": self._seq,
            "input_active": bool(any(self._active.values()) or self._runtime_tokens),
            "ready": bool(all(self._ready.values()) and not self._stop_event.is_set()),
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot()

    def _match(self, stamp):
        state = self._snapshot()
        return bool(
            isinstance(stamp, dict)
            and type(stamp.get("seq")) is int
            and stamp.get("epoch") == state["epoch"]
            and stamp["seq"] == state["seq"]
            and state["ready"]
            and not state["input_active"]
        )

    def match(self, stamp) -> bool:
        with self._lock:
            return self._match(stamp)

    def begin_runtime_input(self, expected_stamp: dict | None = None):
        with self._lock:
            if (
                self._stop_event.is_set()
                or any(self._active.values())
                or (expected_stamp is not None and not self._match(expected_stamp))
            ):
                raise AgentError(
                    "E_STALE_OBSERVATION",
                    "Input state changed before delivery",
                    possibly_delivered=False,
                    input_state=self._snapshot(),
                )
            before = self._snapshot()
            identifier = uuid.uuid4().hex
            self._runtime_tokens.add(identifier)
            self._seq += 1
            return {"token": identifier, "before": before, "started": self._snapshot()}

    def end_runtime_input(self, token):
        with self._lock:
            identifier = token.get("token") if isinstance(token, dict) else token
            if identifier in self._runtime_tokens:
                self._runtime_tokens.remove(identifier)
                self._seq += 1
            return self._snapshot()

    def _state(self, source, *, active, ready, boundary=False):
        with self._lock:
            if self._stop_event.is_set() or source in self._failed:
                return
            if boundary or bool(active) != self._active[source]:
                self._seq += 1
            self._active[source], self._ready[source] = bool(active), bool(ready)
            self._diagnostics[source]["status"] = "ready" if ready else "awaiting_initial_idle"

    def _lost(self, source, reason):
        with self._lock:
            if source in self._failed or self._stop_event.is_set():
                return
            self._failed.add(source)
            self._epoch = uuid.uuid4().hex
            self._seq += 1
            self._ready[source] = False
            self._diagnostics[source].update(status="unavailable", reason=str(reason))
            # Preserve all known holds and Runtime tokens until their own end.

    def start(self) -> None:
        with self._lifecycle:
            if self._started or self._stop_event.is_set():
                return
            self._started = True
            for source, setup, worker in (
                ("phone", self._start_phone, self._phone_loop),
                ("mirror", self._start_mirror, self._mirror_loop),
            ):
                try:
                    setup()
                except Exception as exc:
                    self._lost(source, exc)
                    self._close_source(source)
                    continue
                thread = threading.Thread(target=worker, name=f"phone-agent-input-{source}", daemon=True)
                self._threads.append(thread)
                thread.start()

    def _start_phone(self):
        if self.adb is None:
            raise OSError("ADB input source is unavailable")
        device = self.touch_device
        if device is None:
            devices = parse_input_capabilities(self.adb.input_capabilities())
            eligible = [
                d
                for d in devices
                if all(d.get(k) for k in ("touchscreen", "multitouch_slots", "tracking_ids"))
            ]
            if len(eligible) != 1:
                raise OSError("Exactly one verified Type-B touchscreen is required")
            device = eligible[0]
        if not all(device.get(k) for k in ("touchscreen", "multitouch_slots", "tracking_ids")):
            raise OSError("Selected input device lacks Type-B capabilities")
        process = self.adb.open_input_events(device["path"])
        source = {"process": process, "selector": selectors.DefaultSelector(), "buffer": b""}
        self._phone = source
        for label in ("stdout", "stderr"):
            stream = getattr(process, label)
            os.set_blocking(stream.fileno(), False)
            source["selector"].register(stream, selectors.EVENT_READ, label)
        raw = self.adb.read(["dumpsys", "input"])
        initial = parse_touch_state(raw, device["path"])
        source["parser"] = TouchEventParser(initial_idle=initial["known"] and not initial["input_active"])
        with self._lock:
            self._diagnostics["phone"].update(
                path=device["path"], initial_state=initial, initial_state_raw=raw, process_pid=process.pid
            )
        self._state("phone", active=initial["input_active"], ready=False)
        self._drain_phone(0)
        self._publish_phone()

    def _publish_phone(self):
        source = self._phone
        if source["process"].poll() is not None:
            raise OSError("getevent exited")
        parser = source["parser"]
        self._state(
            "phone",
            active=bool(parser.slots) if parser.known else self._active["phone"],
            ready=parser.known and not source["buffer"],
        )

    def _drain_phone(self, timeout):
        source = self._phone
        for key, _ in source["selector"].select(timeout):
            while True:
                try:
                    block = os.read(key.fd, 16384)
                except BlockingIOError:
                    break
                if not block:
                    raise OSError(f"getevent {key.data} EOF")
                if key.data == "stderr":
                    raise OSError("getevent stderr: " + block.decode(errors="replace")[:500])
                source["buffer"] += block
                if len(source["buffer"]) > _MAX_BUFFER:
                    raise OSError("getevent line buffer overflow")
                while b"\n" in source["buffer"]:
                    line, source["buffer"] = source["buffer"].split(b"\n", 1)
                    event = source["parser"].feed(line.decode(errors="strict"))
                    if not event:
                        continue
                    if event["event"] == "stream_gap":
                        raise OSError("getevent stream gap")
                    self._state(
                        "phone",
                        active=event["input_active"],
                        ready=False,
                        boundary=event["event"] in ("start", "end", "idle"),
                    )

    def _phone_loop(self):
        try:
            while not self._stop_event.is_set():
                self._drain_phone(0.05)
                self._publish_phone()
        except Exception as exc:
            self._lost("phone", exc)
        finally:
            self._close_source("phone")

    def _mirror_record(self):
        record = json.loads(self.mirror_record_path.read_text())
        if (
            record.get("owner") != "phone_agent"
            or record.get("state") != "running"
            or type(self.expected_pid) is not int
            or type(self.expected_window_id) is not int
            or record.get("pid") != self.expected_pid
            or record.get("window_id") != self.expected_window_id
            or not record.get("instance_id")
            or not isinstance(record.get("title"), str)
            or (getattr(self.adb, "serial", None) and record.get("serial") != self.adb.serial)
        ):
            raise OSError("Managed mirror identity changed or is unavailable")
        return record

    def _start_mirror(self):
        if self.mirror_record_path is None or self.mirror_log_path is None:
            raise OSError("Managed mirror paths are unavailable")
        record = self._mirror_record()
        journal = self.mirror_log_path.open("rb")
        self._mirror = {"journal": journal, "watch": None, "buffer": b"", "offset": 0}
        if not stat.S_ISREG(os.fstat(journal.fileno()).st_mode):
            raise OSError("Mirror journal must be a regular file")
        self._mirror.update(
            identity=(os.fstat(journal.fileno()).st_dev, os.fstat(journal.fileno()).st_ino),
            parser=MirrorEventParser(self.expected_pid, self.expected_window_id, record["title"]),
            record=record,
            record_mtime=self.mirror_record_path.stat().st_mtime_ns,
        )
        self._mirror["watch"] = _ProcessWatch(self.expected_pid)
        identity = subprocess.run(
            ["/bin/ps", "-ww", "-p", str(self.expected_pid), "-o", "lstart=", "-o", "args="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        actual = " ".join(identity.stdout.split())
        if identity.returncode or not actual or actual != record.get("process_identity"):
            raise OSError("Managed mirror process birth/command differs from its record")
        self._drain_mirror()

    def _drain_mirror(self):
        source = self._mirror
        current = self.mirror_log_path.stat()
        if (current.st_dev, current.st_ino) != source["identity"] or current.st_size < source["offset"]:
            raise OSError("Mirror journal replaced or truncated")
        if not source["watch"].alive():
            raise OSError("Managed mirror process exited")
        mtime = self.mirror_record_path.stat().st_mtime_ns
        if mtime != source["record_mtime"]:
            if self._mirror_record() != source["record"]:
                raise OSError("Managed mirror record changed")
            source["record_mtime"] = mtime
        while block := source["journal"].read(16384):
            source["offset"] += len(block)
            source["buffer"] += block
            if len(source["buffer"]) > _MAX_BUFFER:
                raise OSError("Mirror line buffer overflow")
            while b"\n" in source["buffer"]:
                line, source["buffer"] = source["buffer"].split(b"\n", 1)
                if not line.strip():
                    continue
                event = source["parser"].feed(json.loads(line))
                if not event:
                    continue
                if event["event"] == "stream_gap":
                    raise OSError(event["reason"])
                self._state(
                    "mirror",
                    active=source["parser"].active,
                    ready=False,
                    boundary=event["event"] in ("start", "end"),
                )
        parser = source["parser"]
        self._state("mirror", active=parser.active, ready=parser.ready and not source["buffer"])
        with self._lock:
            self._diagnostics["mirror"].update(
                pid=self.expected_pid,
                window_id=self.expected_window_id,
                installed=parser.installed,
                initial_idle=parser.initial_idle,
                log_ref=str(self.mirror_log_path),
                consumed_bytes=source["offset"],
            )

    def _mirror_loop(self):
        try:
            while not self._stop_event.wait(0.02):
                self._drain_mirror()
        except Exception as exc:
            self._lost("mirror", exc)
        finally:
            self._close_source("mirror")

    def _close_source(self, name):
        # Called by the owning worker, or synchronously if its startup failed.
        source = self._phone if name == "phone" else self._mirror
        if source is None:
            return
        if name == "mirror":
            source["journal"].close()
            if source["watch"] is not None:
                source["watch"].close()
        else:
            process = source["process"]
            try:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=0.5)
            finally:
                source["selector"].close()
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()

    def stop(self):
        with self._lifecycle:
            with self._lock:
                if self._stop_event.is_set():
                    return
                self._stop_event.set()
                self._epoch = uuid.uuid4().hex
                self._seq += 1
                self._ready = {"phone": False, "mirror": False}
            for thread in self._threads:
                if thread is not threading.current_thread():
                    thread.join(timeout=2)


def start_input_monitor(adb, *, mirror_dir: Path, pid: int | None, window_id: int | None) -> InputMonitor:
    """Synchronous bootstrap; channel failures stay unready with diagnostics."""
    monitor = InputMonitor(
        adb, Path(mirror_dir) / "mirror.json", Path(mirror_dir) / "ingress.jsonl", pid, window_id
    )
    monitor.start()
    return monitor
