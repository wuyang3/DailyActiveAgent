#!/usr/bin/env bash
set -euo pipefail

python_only=false
smoke=false
for arg in "$@"; do
    case "$arg" in
        --python-only) python_only=true ;;
        --offline) export UV_OFFLINE=1 ;;
        --smoke) smoke=true ;;
        -h|--help)
            cat <<'EOF'
Usage: scripts/install.sh [--python-only] [--offline] [--smoke]

Install locked Python 3.11 dependencies and create config.yaml once.
On macOS, also prepare the native clipboard and SDL helpers.
  --python-only  Skip native builds.
  --offline      Use an existing Python and uv cache without network access.
  --smoke        Run local image OCR and a temporary stdio MCP registration check.
See docs/install.md for host tools, permissions, and Agent setup.
EOF
            exit 0
            ;;
        *) printf 'Unknown option: %s\n' "$arg" >&2; exit 2 ;;
    esac
done

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
case "$(uname -s)" in
    Darwin) host=macos ;;
    Linux) host=linux ;;
    *) printf 'This installer targets macOS and Ubuntu. See docs/install.md.\n' >&2; exit 2 ;;
esac
if ! command -v uv >/dev/null 2>&1; then
    printf 'Install uv and put it on PATH. See docs/install.md.\n' >&2
    exit 2
fi

uv sync --locked --inexact --no-default-groups --python 3.11
venv=${UV_PROJECT_ENVIRONMENT:-.venv}
phone_agent="$venv/bin/phone-agent"

if [[ -e config.yaml || -L config.yaml ]]; then
    printf 'Using existing config.yaml\n'
else
    (
        umask 077
        set -o noclobber
        if [[ "$host" == macos ]]; then
            cat config.example.yaml
        else
            "$venv/bin/python" - <<'PY'
from pathlib import Path
import sys

import yaml

config = yaml.safe_load(Path("config.example.yaml").read_text(encoding="utf-8"))
config["mirror"]["macos_input_compat"] = False
yaml.safe_dump(config, sys.stdout, allow_unicode=True, sort_keys=False)
PY
        fi > config.yaml
    )
    printf 'Created config.yaml from config.example.yaml\n'
fi

if [[ "$host" == macos && "$python_only" == false ]]; then
    "$phone_agent" native-prepare clipboard sdl_ingress
fi

if [[ "$smoke" == true ]]; then
    "$venv/bin/python" - <<'PY'
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from PIL import Image, ImageDraw, ImageFont


with TemporaryDirectory(prefix="phone-agent-install-") as directory:
    work = Path(directory)
    config = yaml.safe_load(Path("config.example.yaml").read_text(encoding="utf-8"))
    config["device"]["adb"] = str(work / "no-adb")
    config["driver"]["executable"] = str(work / "no-driver")
    config["mirror"]["executable"] = str(work / "no-scrcpy")
    config["mirror"]["macos_input_compat"] = sys.platform == "darwin"
    config_path = work / "config.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    command = [sys.executable, "-m", "phone_agent", "--config", str(config_path)]

    image = Image.new("RGB", (640, 192), "white")
    ImageDraw.Draw(image).text((40, 52), "PHONE AGENT", font=ImageFont.load_default(size=68), fill="black")
    sample = work / "sample.png"
    image.save(sample)
    result = json.loads(subprocess.check_output([*command, "ocr", str(sample)], text=True))
    recognized = " ".join(element["text"] for element in result["elements"])
    if result["backend"] != "rapidocr" or "PHONE AGENT" not in recognized.upper():
        raise SystemExit(f"RapidOCR smoke failed. Recognized {recognized!r}.")
    print("RapidOCR recognized PHONE AGENT with the bundled models", flush=True)

    agent_args = [
        "--agent", "codex", "--project-root", str(Path.cwd()),
        "--client-config", str(work / "client.toml"), "--skills-dir", str(work / "skills"),
    ]
    subprocess.check_output([*command, "agent-setup", *agent_args], text=True)
    probe = json.loads(subprocess.check_output([*command, "agent-check", *agent_args, "--connect"], text=True))
    if probe["mcp_connectivity"] != "connected" or probe["mcp_probe"]["runtime_created"] is not False:
        raise SystemExit(f"MCP smoke failed. Probe result {probe!r}.")
    print(f"MCP stdio connected with {probe['mcp_probe']['tool_count']} tools and an idle task state")
PY
fi

printf 'Installed %s. See docs/install.md for host tools and the first connection.\n' "$phone_agent"
