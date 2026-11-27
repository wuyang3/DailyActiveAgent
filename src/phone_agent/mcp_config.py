"""Render local stdio declarations without starting a device or changing clients."""

import json
import sys
from pathlib import Path

import yaml


def server_config(config_path: Path) -> dict:
    # Console scripts may use python3 while -m uses python. Keep the venv
    # prefix and choose one launch path; resolving its symlink loses the venv.
    interpreter = Path(sys.prefix) / ("python.exe" if sys.platform == "win32" else "bin/python")
    if not interpreter.is_file():
        interpreter = Path(sys.executable)
    return {
        "command": str(interpreter.absolute()),
        "args": ["-m", "phone_agent", "--config", str(config_path.expanduser().resolve()), "serve"],
        "cwd": str(config_path.expanduser().resolve().parent),
    }


def render_mcp_config(config_path: Path, format: str = "json") -> str:
    server = server_config(config_path)
    if format == "json":
        return (
            json.dumps({"mcpServers": {"computer_phone_agent": server}}, ensure_ascii=False, indent=2) + "\n"
        )
    if format == "codex":
        values = {**server, "startup_timeout_sec": 20, "tool_timeout_sec": 300}
        return (
            "[mcp_servers.computer_phone_agent]\n"
            + "\n".join(f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in values.items())
            + "\n"
        )
    if format == "hermes":
        return yaml.safe_dump(
            {"mcp_servers": {"computer_phone_agent": {**server, "connect_timeout": 20, "timeout": 300}}},
            allow_unicode=True,
            sort_keys=False,
        )
    raise ValueError("format must be json, codex or hermes")
