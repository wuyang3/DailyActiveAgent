"""Install the local Agent entry and verify MCP without starting phone adapters."""

import asyncio
import os
import re
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.config import load_config

SKILL_NAME = "computer-phone-agent"
CORE_TOOLS = {
    "act",
    "act_batch",
    "get_task_state",
    "start_session",
    "new_session",
    "stop",
    "start_mirror",
    "stop_mirror",
    "open_app",
    "get_page_state",
    "get_observation",
    "get_observation_image",
    "query_knowledge",
    "prepare_knowledge_update",
}


@dataclass(frozen=True)
class AgentPaths:
    agent: str
    project_root: Path
    config_path: Path
    client_config: Path
    skill_dir: Path


def _hermes_home(profile=None):
    home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
    root = home.parent.parent if home.parent.name == "profiles" else home
    if profile is None and home.parent.name == "profiles":
        return home
    if profile is None and (root / "active_profile").is_file():
        profile = (root / "active_profile").read_text(encoding="utf-8").strip() or "default"
    if profile is None or profile == "default":
        return root
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile) is None:
        raise AgentError("E_AGENT_PROFILE", "Hermes profile name is invalid")
    selected = root / "profiles" / profile
    if not selected.is_dir():
        raise AgentError("E_AGENT_PROFILE", "Hermes profile does not exist", profile=profile)
    return selected


def resolve_paths(agent, config_path, project_root=None, client_config=None, skills_dir=None, profile=None):
    if agent not in {"codex", "hermes"}:
        raise AgentError("E_INVALID_PARAMS", "Agent must be codex or hermes")
    config = Path(config_path).expanduser().resolve()
    root = Path(project_root).expanduser().resolve() if project_root else config.parent
    if agent == "codex":
        if profile is not None:
            raise AgentError("E_INVALID_PARAMS", "--profile is supported for Hermes")
        default_config, default_skills = root / ".codex/config.toml", root / ".agents/skills"
    else:
        hermes_root = (
            root
            if client_config is not None and skills_dir is not None and profile is None
            else _hermes_home(profile)
        )
        default_config, default_skills = hermes_root / "config.yaml", hermes_root / "skills"
    return AgentPaths(
        agent,
        root,
        config,
        Path(client_config).expanduser().resolve() if client_config else default_config.resolve(),
        (Path(skills_dir).expanduser().resolve() if skills_dir else default_skills.resolve()) / SKILL_NAME,
    )


def _validate_project(paths):
    protected = {
        paths.config_path,
        paths.project_root / "skills" / SKILL_NAME / "SKILL.md",
        paths.skill_dir / "SKILL.md",
        paths.skill_dir / "agent-install.json",
    }
    if paths.client_config in protected:
        raise AgentError("E_AGENT_SETUP_CONFLICT", "Client config overlaps the project config or Skill files")
    if not (paths.project_root / "skills" / SKILL_NAME / "SKILL.md").is_file():
        raise AgentError(
            "E_AGENT_PROJECT_MISSING",
            "Provide the checkout containing the project Skill with --project-root",
            project_root=str(paths.project_root),
        )
    load_config(paths.config_path)


def setup_agent(paths, *, replace=False):
    from phone_agent.agent_config import inspect_mcp_registration, prepare_mcp_registration
    from phone_agent.agent_skill import inspect_skill_install, prepare_skill_install

    _validate_project(paths)
    skill_files, skill = prepare_skill_install(
        paths.project_root, paths.config_path, paths.skill_dir, paths.agent, replace=replace
    )
    config_files, mcp = prepare_mcp_registration(
        paths.agent, paths.client_config, paths.config_path, replace=replace
    )
    completed = []
    try:
        for update in [*skill_files, *config_files]:
            completed.append(update.apply())
    except (AgentError, OSError) as exc:
        raise AgentError(
            "E_AGENT_SETUP_APPLY",
            "Agent setup stopped while applying files",
            completed_updates=completed,
            failed_path=str(update.path),
            cause=exc.code if isinstance(exc, AgentError) else type(exc).__name__,
        ) from exc
    skill.update(inspect_skill_install(paths.project_root, paths.config_path, paths.skill_dir, paths.agent))
    mcp.update(inspect_mcp_registration(paths.agent, paths.client_config, paths.config_path))
    return {
        "status": "updated" if any(x["status"] != "unchanged" for x in completed) else "unchanged",
        "agent": paths.agent,
        "project_root": str(paths.project_root),
        "config_path": str(paths.config_path),
        "configuration_ready": skill["ready"] and mcp["ready"],
        "skill": skill,
        "mcp": mcp,
        "files": completed,
        "host_tools_loaded": "unverified",
        "next_step": "Reload the target Agent and run agent-check --connect"
        if skill["ready"] and mcp["ready"]
        else "Run agent-check and resolve the reported configuration issue",
    }


async def probe_registered_mcp(entry, *, timeout_seconds=20):
    import json

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    started = time.perf_counter()
    env = {key: os.environ[key] for key in entry.get("env_vars", []) if key in os.environ}
    env.update(entry.get("env") or {})
    parameters = StdioServerParameters(
        command=entry["command"], args=entry.get("args", []), cwd=entry.get("cwd"), env=env or None
    )
    async with asyncio.timeout(timeout_seconds):
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(
                reader, writer, read_timeout_seconds=timedelta(seconds=timeout_seconds)
            ) as session:
                initialized = await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                missing = sorted(CORE_TOOLS - names)
                if missing:
                    return {"status": "failed", "reason": "missing_core_tools", "missing_tools": missing}
                response = await session.call_tool("get_task_state", {})
                if response.isError:
                    return {"status": "failed", "reason": "state_tool_error"}
                state = json.loads(next(c.text for c in response.content if c.type == "text"))
                if state.get("session_id") is not None or state.get("control_state") != "not_started":
                    return {"status": "failed", "reason": "service_initialized_runtime"}
    return {
        "status": "connected",
        "server": initialized.serverInfo.name,
        "tool_count": len(names),
        "tools": sorted(names),
        "runtime_created": False,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
    }


async def check_agent(paths, *, connect=False):
    from phone_agent.agent_config import inspect_mcp_registration, read_registered_server
    from phone_agent.agent_skill import inspect_skill_install

    checks = []
    try:
        _validate_project(paths)
        checks.append({"name": "project_config", "ready": True})
    except (AgentError, OSError, ValueError):
        checks.append(
            {
                "name": "project_config",
                "ready": False,
                "message": "Project Skill or config is missing or invalid",
            }
        )
    checks.append(
        {
            "name": "entry_skill",
            **inspect_skill_install(paths.project_root, paths.config_path, paths.skill_dir, paths.agent),
        }
    )
    checks.append(
        {
            "name": "mcp_registration",
            **inspect_mcp_registration(paths.agent, paths.client_config, paths.config_path),
        }
    )
    ready = all(check.get("ready", False) for check in checks)
    result = {
        "agent": paths.agent,
        "configuration_ready": ready,
        "checks": checks,
        "mcp_connectivity": "not_checked",
        "host_tools_loaded": "unverified",
    }
    if connect and ready:
        try:
            probe = await probe_registered_mcp(read_registered_server(paths.agent, paths.client_config))
        except Exception as exc:
            # Exception strings may include inherited environment or config content.
            probe = {"status": "failed", "reason": type(exc).__name__}
        result["mcp_connectivity"] = probe.pop("status")
        result["mcp_probe"] = probe
    result["status"] = (
        "mcp_connected"
        if result["mcp_connectivity"] == "connected"
        else "configuration_ready"
        if ready and not connect
        else "needs_setup"
    )
    return result
