"""A bounded, memory-only host pasteboard lease; no driver or device operations.

Usage: ``with MacClipboardLease(text) as lease: ...``. After exit,
``lease.result`` contains restored/skipped metadata. Clipboard contents never
appear in argv, files, logs, exceptions or returned metadata.
"""

from __future__ import annotations

import json
import math
import os
import platform
import selectors
import subprocess
import threading
import time
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.native_resources import resolve_resource

_LEASE_LOCK = threading.Lock()
_TERMINAL = {"restored", "skipped", "error"}


def _resolve_helper(cache_dir: Path | None = None) -> Path:
    return resolve_resource("clipboard", cache_dir=cache_dir)


class MacClipboardLease:
    """Temporarily replace the host string, restoring only the owned changeCount.

    The context manager is single-use. A body exception is propagated after a
    restoration attempt; inspect ``result`` for restoration failure metadata.
    Startup timeout covers pipe input and ready acknowledgement. Prepare the
    helper explicitly with ``phone-agent native-prepare clipboard`` before use.
    Cleanup allows two extra one-second waits for cooperative termination and
    forced child reaping.
    """

    def __init__(
        self,
        text: str,
        *,
        startup_timeout: float = 10,
        release_timeout: float = 3,
        cache_dir: Path | None = None,
    ):
        if not isinstance(text, str):
            raise TypeError("clipboard text must be a string")
        for value in (startup_timeout, release_timeout):
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError("clipboard timeouts must be positive and finite")
        self._text: str | None = text
        self.startup_timeout = startup_timeout
        self.release_timeout = release_timeout
        self.cache_dir = cache_dir
        self.ready: dict | None = None
        self.result: dict | None = None
        self._process: subprocess.Popen | None = None
        self._buffer = bytearray()
        self._state = "new"
        self._owns_lock = False

    def _send(self, data: bytes, deadline: float) -> None:
        stream = self._process.stdin
        os.set_blocking(stream.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(stream, selectors.EVENT_WRITE)
            offset = 0
            while offset < len(data):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise AgentError("E_CLIPBOARD_TIMEOUT", "Clipboard helper input timed out")
                try:
                    offset += os.write(stream.fileno(), data[offset : offset + 65536])
                except BlockingIOError:
                    continue

    def _read(self, deadline: float) -> dict:
        stream = self._process.stdout
        with selectors.DefaultSelector() as selector:
            selector.register(stream, selectors.EVENT_READ)
            while True:
                if b"\n" in self._buffer:
                    line, _, rest = self._buffer.partition(b"\n")
                    self._buffer = bytearray(rest)
                    try:
                        value = json.loads(line)
                    except (ValueError, UnicodeError) as exc:
                        raise AgentError("E_CLIPBOARD_PROTOCOL", "Invalid clipboard helper metadata") from exc
                    if not isinstance(value, dict):
                        raise AgentError("E_CLIPBOARD_PROTOCOL", "Clipboard metadata must be an object")
                    return value
                if len(self._buffer) > 16384:
                    raise AgentError("E_CLIPBOARD_PROTOCOL", "Clipboard helper metadata exceeds its limit")
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise AgentError("E_CLIPBOARD_TIMEOUT", "Clipboard helper response timed out")
                chunk = os.read(stream.fileno(), 4096)
                if not chunk:
                    raise AgentError(
                        "E_CLIPBOARD_EXITED", "Clipboard helper exited before reporting its result"
                    )
                self._buffer.extend(chunk)

    def __enter__(self) -> MacClipboardLease:
        if self._state != "new":
            raise AgentError("E_CLIPBOARD_STATE", "Clipboard leases are single-use")
        if platform.system() != "Darwin":
            raise AgentError("E_PLATFORM", "Host clipboard leases require macOS")
        if not _LEASE_LOCK.acquire(blocking=False):
            raise AgentError("E_CLIPBOARD_BUSY", "Another host clipboard lease is active")
        self._owns_lock = True
        self._state = "opening"
        try:
            executable = _resolve_helper(self.cache_dir)
            self._process = subprocess.Popen(
                [str(executable)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            deadline = time.monotonic() + self.startup_timeout
            self._send(json.dumps({"text": self._text}, ensure_ascii=True).encode("utf-8") + b"\n", deadline)
            self._text = None
            self.ready = self._read(deadline)
            if self.ready.get("status") != "ready" or type(self.ready.get("changeCount")) is not int:
                if self.ready.get("status") in _TERMINAL:
                    self.result = self.ready
                raise AgentError("E_CLIPBOARD_START", "Clipboard helper did not acquire a pasteboard lease")
            if self._process.poll() is not None:
                raise AgentError("E_CLIPBOARD_EXITED", "Clipboard helper exited after startup")
            self._state = "active"
            return self
        except BaseException as exc:
            self._finish(suppress=True)
            if isinstance(exc, (OSError, ValueError)):
                raise AgentError("E_CLIPBOARD_START", "Cannot start the clipboard helper") from exc
            raise
        finally:
            self._text = None

    def _reap(self) -> bool:
        """Cooperative SIGTERM is handled by Swift as a restore request."""
        process = self._process
        if process is None:
            return True
        if process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    return False
            except ProcessLookupError:
                pass
        return process.poll() is not None

    def _finish(self, *, suppress: bool) -> dict:
        if self._state == "closed":
            return self.result or {"status": "error", "reason": "not_started"}
        failure: BaseException | None = None
        try:
            if self._process is not None:
                if self._process.stdin is not None and not self._process.stdin.closed:
                    self._process.stdin.close()  # EOF restores even when the Python body raised.
                deadline = time.monotonic() + self.release_timeout
                if self.result is None:
                    while True:
                        message = self._read(deadline)
                        if message.get("status") in _TERMINAL:
                            self.result = message
                            break
                        if message.get("status") != "ready":
                            raise AgentError("E_CLIPBOARD_PROTOCOL", "Unexpected clipboard helper state")
                self._process.wait(timeout=max(0.001, deadline - time.monotonic()))
                if self.result.get("status") == "error" or self._process.returncode:
                    raise AgentError("E_CLIPBOARD_RESTORE", "Clipboard helper reported a failed restoration")
        except BaseException as exc:
            failure = exc
            if self.result is None:
                self.result = {"status": "error", "reason": "helper_cleanup_failed"}
        finally:
            try:
                if not self._reap():
                    self.result = {"status": "error", "reason": "helper_not_reaped"}
                    failure = AgentError("E_CLIPBOARD_RESTORE", "Clipboard helper did not stop")
            finally:
                if self._process is not None:
                    for stream in (self._process.stdin, self._process.stdout):
                        if stream is not None:
                            stream.close()
                self._state = "closed"
                self._buffer.clear()
                if self._owns_lock:
                    _LEASE_LOCK.release()
                    self._owns_lock = False
        if failure is not None and not suppress:
            raise AgentError(
                "E_CLIPBOARD_RESTORE", "Clipboard helper did not complete cleanly", result=self.result
            ) from failure
        return self.result or {"status": "error", "reason": "not_started"}

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self._finish(suppress=exc_type is not None)
        return False
