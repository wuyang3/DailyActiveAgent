import re
import subprocess

from phone_agent.common.errors import AgentError
from phone_agent.common.read_deadline import read_timeout
from phone_agent.common.timing import timed

_TIMING_NAMES = {
    ("devices", "-l"): "adb.devices",
    ("exec-out", "screencap", "-p"): "adb.screenshot",
    ("exec-out", "uiautomator", "dump", "/proc/self/fd/1"): "adb.hierarchy",
    ("exec-out", "uiautomator", "dump", "--compressed", "/proc/self/fd/1"): "adb.hierarchy",
    ("shell", "dumpsys", "input_method"): "adb.keyboard",
    ("shell", "dumpsys", "window", "windows"): "adb.window_focus",
    ("shell", "dumpsys", "window", "displays"): "adb.window_focus",
    ("shell", "pm", "list", "packages", "-3"): "adb.packages",
}


def validate_hierarchy_mode(mode: str) -> None:
    if mode not in ("normal", "compressed"):
        raise AgentError("E_CONFIG", "Unknown hierarchy dump mode", mode=mode)


class AdbClient:
    def __init__(self, serial: str | None = None, executable: str = "adb", timeout: float = 5):
        self.serial = serial
        self.executable = executable
        self.timeout = timeout

    def _run(self, arguments: list[str], *, device: bool = True) -> bytes:
        command = [self.executable]
        if device:
            if not self.serial:
                self.serial = self.select_device()
            command += ["-s", self.serial]
        timing_name = _TIMING_NAMES.get(
            tuple(arguments), "adb.getprop" if arguments[:2] == ["shell", "getprop"] else "adb.command"
        )
        try:
            with timed(timing_name):
                result = subprocess.run(
                    command + arguments,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=read_timeout(self.timeout),
                )
                if result.returncode:
                    raise AgentError("E_DEVICE_READ", result.stderr.decode(errors="replace").strip())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AgentError("E_DEVICE_READ", str(exc)) from exc
        return result.stdout

    def devices(self) -> list[dict]:
        rows = self._run(["devices", "-l"], device=False).decode().splitlines()[1:]
        result = []
        for line in rows:
            fields = line.split()
            if len(fields) >= 2:
                result.append({"serial": fields[0], "state": fields[1], "details": " ".join(fields[2:])})
        return result

    def select_device(self) -> str:
        online = [item for item in self.devices() if item["state"] == "device"]
        if len(online) != 1:
            raise AgentError(
                "E_DEVICE_SELECTION", "Exactly one authorized device is required", devices=online
            )
        return online[0]["serial"]

    def screenshot(self) -> bytes:
        image = self._run(["exec-out", "screencap", "-p"])
        if not image.startswith(b"\x89PNG\r\n\x1a\n"):
            raise AgentError("E_DEVICE_READ", "Device screenshot is not a PNG")
        return image

    def input_capabilities(self) -> str:
        """Inspect kernel input devices; fixed read-only command, no root switch."""
        return self._run(["exec-out", "getevent", "-pl"]).decode(errors="replace")

    def open_input_events(self, device_path: str):
        """Open only a validated input-device event stream, with dedicated pipes."""
        if not re.fullmatch(r"/dev/input/event\d+", device_path):
            raise AgentError("E_READ_ONLY", "Invalid kernel input device path")
        if not self.serial:
            self.serial = self.select_device()
        try:
            return subprocess.Popen(
                [self.executable, "-s", self.serial, "exec-out", "getevent", "-lt", device_path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except OSError as exc:
            raise AgentError("E_DEVICE_READ", str(exc)) from exc

    def hierarchy(self, mode: str = "normal") -> str:
        # Android's built-in dump command writes only to its own stdout FD.
        # No pushed agent, APK, device file or interaction command is involved.
        validate_hierarchy_mode(mode)
        arguments = ["exec-out", "uiautomator", "dump"]
        if mode == "compressed":
            arguments.append("--compressed")
        arguments.append("/proc/self/fd/1")
        output = self._run(arguments).decode(errors="replace")
        match = re.search(r"(?:<\?xml[^>]*>\s*)?<hierarchy\b.*?</hierarchy>", output, re.DOTALL)
        if not match:
            raise AgentError(
                "E_T0_UNAVAILABLE", "Built-in hierarchy dump returned no XML", detail=output[-500:]
            )
        if re.search(r"(?m)^\s*Killed(?:\s|$)", output):
            raise AgentError("E_T0_UNAVAILABLE", "Built-in hierarchy dump was killed", detail=output[-500:])
        return match.group(0)

    def read(self, arguments: list[str]) -> str:
        # Explicit complete forms only. No generic user-provided shell command.
        allowed = (
            len(arguments) == 2
            and arguments[0] == "getprop"
            or arguments == ["dumpsys", "input_method"]
            or arguments == ["dumpsys", "input"]
            or arguments == ["dumpsys", "window", "windows"]
            or arguments == ["dumpsys", "window", "displays"]
            or arguments == ["pm", "list", "packages", "-3"]
        )
        if not allowed or any(
            any(c in value for c in (";", "|", "&", "\n", "`", "$")) for value in arguments
        ):
            raise AgentError("E_READ_ONLY", "ADB command is outside the read-only whitelist")
        return self._run(["shell", *arguments]).decode(errors="replace")

    def device_info(self) -> dict:
        return {
            key: self.read(["getprop", prop]).strip()
            for key, prop in {
                "model": "ro.product.model",
                "android_version": "ro.build.version.release",
                "brand": "ro.product.brand",
            }.items()
        }
