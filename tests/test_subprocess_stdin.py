"""Real offline children cannot consume queued CLI/MCP protocol input.

The parent reads fd 0 one byte at a time so Python read-ahead cannot hide the
bug. Fake executables deliberately drain their own stdin before answering.
No installed adb, cua-driver, device, desktop, or network is used.
"""

import json
import os
import subprocess
import sys
import textwrap

import pytest
from PIL import Image

FAKE_EXECUTABLE = """\
import json
import os
import sys

received = sys.stdin.buffer.read()
arguments = sys.argv[1:]
with open(os.environ["PROTOCOL_STDIN_AUDIT"], "a", encoding="utf-8") as output:
    output.write(json.dumps({"stdin": received.decode("utf-8"), "argv": arguments}) + "\\n")
if arguments == ["devices", "-l"]:
    print("List of devices attached\\nfixture-device device product:offline")
elif os.environ.get("PROTOCOL_FAKE_KIND") == "ocr":
    print(json.dumps({"coordinate_space": "image_px_top_left", "image_width": 40, "image_height": 60,
                      "observations": [{"text": "离线文本", "confidence": 0.95, "bounds": [1, 2, 12, 14]}]}))
else:
    print(json.dumps({"ok": True, "argv": arguments}))
"""

PROTOCOL_PARENT = """\
import json
import os
import subprocess
import sys
from pathlib import Path

from phone_agent.device.adb import AdbClient
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.perception.ocr import MacVisionOCRBackend

mode, executable, control = sys.argv[1:]
if control == "inherit":
    # Negative control reinstates the old inheritance in a real grandchild.
    original_popen = subprocess.Popen
    def inherited_popen(*args, **kwargs):
        kwargs.pop("stdin", None)
        return original_popen(*args, **kwargs)
    subprocess.Popen = inherited_popen

def protocol_line():
    # Buffered readline could retain the queued commands in the parent's
    # userspace buffer, making an inherited-stdin transport appear safe.
    data = bytearray()
    while True:
        char = os.read(0, 1)
        if not char:
            return bytes(data)
        data.extend(char)
        if char == b"\\n":
            return bytes(data)

seen = []
responses = []
while line := protocol_line():
    command = json.loads(line)
    seen.append(command["tool"])
    if command["tool"] == "act":
        if mode in {"adb", "adb_auto"}:
            serial = "fixture-device" if mode == "adb" else None
            client = AdbClient(serial, executable=executable)
            response = json.loads(client.read(["getprop", "ro.product.model"]))
        elif mode == "ocr":
            image = Path(os.environ["PROTOCOL_OCR_IMAGE"])
            elements = MacVisionOCRBackend(enabled=True)._recognize(Path(executable), image)
            assert len(elements) == 1 and elements[0].text == "离线文本" and elements[0].source == "T1"
            response = {"ok": True, "argv": [str(image)]}
        else:
            response = CuaDriver(1, 2, executable=executable).call("list_windows", {"pid": 1})
        responses.append(response)
print(json.dumps({"seen": seen, "responses": responses}))
"""


@pytest.mark.parametrize("mode", ["adb", "adb_auto", "driver", "ocr"])
@pytest.mark.parametrize("control", ["isolated", "inherit"])
def test_transport_children_preserve_queued_protocol_input(tmp_path, mode, control):
    executable = tmp_path / "offline-transport"
    executable.write_text(f"#!{sys.executable}\n" + textwrap.dedent(FAKE_EXECUTABLE), encoding="utf-8")
    executable.chmod(0o700)
    audit = tmp_path / "child-stdin.jsonl"
    image = tmp_path / "input.png"
    if mode == "ocr":
        Image.new("RGB", (40, 60), "white").save(image)
    commands = [{"tool": tool} for tool in ("act", "observe", "get_task_state")]
    protocol = "".join(json.dumps(command) + "\n" for command in commands)
    process = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(PROTOCOL_PARENT), mode, str(executable), control],
        input=protocol,
        capture_output=True,
        text=True,
        timeout=15,
        env={
            **os.environ,
            "PROTOCOL_STDIN_AUDIT": str(audit),
            "PROTOCOL_FAKE_KIND": mode,
            "PROTOCOL_OCR_IMAGE": str(image),
        },
        check=True,
    )
    result = json.loads(process.stdout)
    children = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    assert len(children) == (2 if mode == "adb_auto" else 1)
    assert result["responses"][0]["ok"] is True
    expected_arguments = {
        "adb": ["-s", "fixture-device", "shell", "getprop", "ro.product.model"],
        "adb_auto": ["-s", "fixture-device", "shell", "getprop", "ro.product.model"],
        "driver": ["call", "list_windows", '{"pid": 1}'],
        "ocr": [str(image)],
    }
    assert children[-1]["argv"] == expected_arguments[mode]
    if control == "isolated":
        assert all(child["stdin"] == "" for child in children)
        assert result["seen"] == ["act", "observe", "get_task_state"]
    else:
        assert children[0]["stdin"] == "".join(json.dumps(command) + "\n" for command in commands[1:])
        assert result["seen"] == ["act"]
