"""Prepare a small, managed Agent Skill entry without writing files or starting devices."""

import hashlib
import json
import shlex
from pathlib import Path

import yaml

from phone_agent.agent_files import FileUpdate
from phone_agent.common.errors import AgentError
from phone_agent.mcp_config import server_config

_SOURCE = Path("skills/computer-phone-agent/SKILL.md")
_MANIFEST = "agent-install.json"


def _paths(project_root: Path, config_path: Path, skill_dir: Path, agent: str) -> dict:
    if agent not in {"codex", "hermes"}:
        raise AgentError("E_AGENT_SETUP_INPUT", "Agent must be codex or hermes", agent=agent)
    try:
        root, config, directory = (
            path.expanduser().resolve() for path in (project_root, config_path, skill_dir)
        )
        source = root / _SOURCE
        skill = directory / "SKILL.md"
        if skill.resolve() == source.resolve():
            raise AgentError("E_AGENT_SETUP_CONFLICT", "Installation would overwrite the source Skill")
    except (OSError, RuntimeError) as exc:
        raise AgentError("E_AGENT_SETUP_INPUT", "Cannot resolve Skill installation paths") from exc
    return {
        "agent": agent,
        "project_root": str(root),
        "config_path": str(config),
        "source_skill": str(source),
        "skill_path": str(skill),
        "manifest_path": str(directory / _MANIFEST),
    }


def _read_optional(path: Path) -> bytes | None:
    if path.is_symlink():
        raise AgentError("E_AGENT_SETUP_CONFLICT", "Managed file is a symbolic link", path=str(path))
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AgentError("E_AGENT_SETUP_IO", "Cannot read Skill installation file", path=str(path)) from exc


def _metadata(source: Path) -> dict:
    try:
        lines = source.read_text(encoding="utf-8-sig").splitlines()
        if not lines or lines[0].strip() != "---":
            raise ValueError("Missing frontmatter")
        end = next(index for index in range(1, len(lines)) if lines[index].strip() in {"---", "..."})
        data = yaml.safe_load("\n".join(lines[1:end]))
        if not isinstance(data, dict) or any(
            not isinstance(data.get(key), str) or not data[key].strip() for key in ("name", "description")
        ):
            raise ValueError("Frontmatter requires name and description strings")
    except (OSError, UnicodeError, ValueError, StopIteration, yaml.YAMLError) as exc:
        raise AgentError(
            "E_AGENT_SETUP_INPUT", "Cannot read source Skill name and description", source_skill=str(source)
        ) from exc
    return {key: data[key] for key in ("name", "description")}


def _render(info: dict, metadata: dict) -> str:
    header = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip()
    launch = server_config(Path(info["config_path"]))
    command = shlex.join([launch["command"], *launch["args"][:-1]])
    locations = json.dumps(
        {key: info[key] for key in ("project_root", "config_path", "source_skill")},
        ensure_ascii=False,
        indent=2,
    )
    return (
        f"---\n{header}\n---\n\n"
        "# 本地 Agent 使用入口\n\n"
        "必须先读取下列 source_skill 绝对路径的权威 Skill，并遵守其中指令。\n"
        "references/ 及其他相对引用均以该权威 Skill 所在目录为基准读取。\n"
        "仓库更新后直接读取最新正文；业务 Skill 通过 query_knowledge 读取。\n\n"
        f"```json\n{locations}\n```\n\n"
        "优先使用 MCP server `computer_phone_agent`。\n"
        f"使用 CLI 时先执行 `cd -- {shlex.quote(info['project_root'])}`，"
        f"再调用 `{command}` 并追加所需子命令。\n"
    )


def _inspect(info: dict, skill: bytes | None, manifest: bytes | None) -> dict:
    def result(status: str, message: str) -> dict:
        return {**info, "ready": status == "ready", "status": status, "message": message}

    if skill is None and manifest is None:
        return result("missing", "Skill installation is missing")
    if manifest is None:
        return result("unmanaged", "An unmanaged Skill already exists; use --replace to back up and replace")
    try:
        data = json.loads(manifest)
        if (
            not isinstance(data, dict)
            or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1
            or not isinstance(data.get("managed_files"), dict)
            or set(data["managed_files"]) != {"SKILL.md"}
        ):
            raise ValueError("Unsupported manifest")
        digest = data["managed_files"]["SKILL.md"]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError("Invalid managed Skill hash")
        for key in ("agent", "project_root", "config_path", "source_skill"):
            if not isinstance(data.get(key), str) or not data[key]:
                raise ValueError("Invalid manifest binding")
    except (ValueError, UnicodeError) as exc:
        return result("invalid_manifest", f"Invalid Skill manifest: {exc}; use --replace to repair")
    if any(data[key] != info[key] for key in ("agent", "project_root", "config_path", "source_skill")):
        return result(
            "binding_mismatch", "Skill is bound to different paths or Agent; use --replace to rebind"
        )
    if skill is None:
        return result("missing_skill", "Managed SKILL.md is missing; use --replace to repair")
    if hashlib.sha256(skill).hexdigest() != digest:
        return result("modified", "Managed SKILL.md was edited; use --replace to back up and replace")
    if not Path(info["source_skill"]).is_file():
        return result("source_missing", "The bound source Skill is missing")
    return result("ready", "Managed Skill and source binding are ready")


def inspect_skill_install(project_root: Path, config_path: Path, skill_dir: Path, agent: str) -> dict:
    """Check the manifest, binding, managed bytes and source without device imports or writes."""
    info = _paths(project_root, config_path, skill_dir, agent)
    return _inspect(
        info, _read_optional(Path(info["skill_path"])), _read_optional(Path(info["manifest_path"]))
    )


def prepare_skill_install(
    project_root: Path, config_path: Path, skill_dir: Path, agent: str, replace: bool = False
) -> tuple[list[FileUpdate], dict]:
    """Plan only SKILL.md and agent-install.json; applying FileUpdates owns backups and writes.

    Paths resolve from the caller's cwd. ``skill_dir`` is the directory containing SKILL.md.
    """
    info = _paths(project_root, config_path, skill_dir, agent)
    content = _render(info, _metadata(Path(info["source_skill"])))
    skill_path, manifest_path = Path(info["skill_path"]), Path(info["manifest_path"])
    original_skill, original_manifest = _read_optional(skill_path), _read_optional(manifest_path)
    state = _inspect(info, original_skill, original_manifest)
    if state["status"] not in {"missing", "ready"} and not replace:
        raise AgentError("E_AGENT_SETUP_CONFLICT", state["message"], **info, status=state["status"])
    manifest = {
        "schema_version": 1,
        **{key: info[key] for key in ("agent", "project_root", "config_path", "source_skill")},
        "managed_files": {"SKILL.md": hashlib.sha256(content.encode("utf-8")).hexdigest()},
    }
    updates = [
        FileUpdate(path, original, desired)
        for path, original, desired in (
            (skill_path, original_skill, content),
            (manifest_path, original_manifest, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"),
        )
        if original != desired.encode("utf-8")
    ]
    return updates, {
        **info,
        "ready": not updates,
        "status": "prepared" if updates else "ready",
        "message": "Skill updates prepared for apply" if updates else "Skill installation is unchanged",
        "changed": bool(updates),
    }
