"""Static project rules used by local checks and CI. No device is contacted."""

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_METHODS = {
    "click",
    "click_exists",
    "long_click",
    "swipe",
    "swipe_ext",
    "fling",
    "gesture",
    "send_keys",
    "set_text",
    "clear_text",
    "set_fastinput_ime",
    "watcher",
    "screen_on",
    "screen_off",
    "unlock",
    "push",
    "pull",
    "install",
    "uninstall",
}
SHELL_ACTION = re.compile(r"\b(input|am\s+(?:start|force-stop)|pm\s+clear|settings\s+put|svc)\b")
OCR_METHODS = {"read_candidates", "read_region_candidates", "recognize", "recognize_with_hints"}
OCR_MODULES = {"ocr", "native_ocr", "paddle_ocr", "rapid"}


def check_source(source: str, relative: str) -> list[str]:
    tree = ast.parse(source, filename=relative)
    issues = []
    module_path = relative.removeprefix("src/phone_agent/")
    layer = "skills" if relative.startswith("knowledge/Memory/skills/") else module_path.split("/")[0]
    for node in ast.walk(tree):
        modules = []
        if isinstance(node, ast.Import):
            modules = [item.name for item in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or "", *[f"{node.module}.{item.name}" for item in node.names]]
        for module in modules:
            if layer == "skills" and module.startswith("phone_agent.perception"):
                if OCR_MODULES.intersection(module.split(".")):
                    issues.append(f"{relative}:{node.lineno}: business bypasses Runtime perception")
            if module.startswith("uiautomator2") and module_path != "device/uiautomator.py":
                issues.append(f"{relative}:{node.lineno}: SDK import outside the read-only adapter")
            parts = module.split(".")
            project_layer = parts[1] if parts[0] == "phone_agent" and len(parts) > 1 else None
            if (
                layer == "common"
                and project_layer
                and project_layer != "common"
                or layer == "knowledge"
                and project_layer == "perception"
                or layer == "perception"
                and project_layer == "knowledge"
            ):
                issues.append(f"{relative}:{node.lineno}: forbidden layer dependency: {module}")
        if (
            layer == "skills"
            and isinstance(node, ast.Attribute)
            and node.attr in OCR_METHODS | {"ocr_backend"}
        ):
            issues.append(f"{relative}:{node.lineno}: business bypasses Runtime perception")
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        method = node.func.attr
        if method in FORBIDDEN_METHODS and module_path != "device/cua_driver.py":
            issues.append(f"{relative}:{node.lineno}: forbidden action API: {method}")
        if method == "shell" and any(
            isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and SHELL_ACTION.search(value.value)
            for argument in node.args
            for value in ast.walk(argument)
        ):
            issues.append(f"{relative}:{node.lineno}: interaction shell command")
        if method == "write_learning" and module_path != "runtime/coordinate_learning.py":
            issues.append(f"{relative}:{node.lineno}: learning write outside verified Runtime path")
    return list(dict.fromkeys(issues))


def main():
    base = ROOT / "src" / "phone_agent"
    issues = [
        issue
        for path in base.rglob("*.py")
        for issue in check_source(path.read_text(), path.relative_to(base).as_posix())
    ]
    issues.extend(
        issue
        for path in (ROOT / "knowledge" / "Memory" / "skills").glob("*/scripts/**/*.py")
        for issue in check_source(path.read_text(), path.relative_to(ROOT).as_posix())
    )
    print(json.dumps({"issues": issues, "passed": not issues}, ensure_ascii=False, indent=2))
    return int(bool(issues))


if __name__ == "__main__":
    sys.exit(main())
