"""Source checkout installation and real MCP checks with no Android access."""

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from phone_agent.agent_files import FileUpdate
from phone_agent.agent_onboarding import check_agent, resolve_paths, setup_agent
from phone_agent.common.errors import AgentError
from phone_agent.config import AppConfig

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "repo space 中文"
    shutil.copytree(ROOT / "skills/computer-phone-agent", root / "skills/computer-phone-agent")
    config = root / "config.yaml"
    config.write_text(
        yaml.safe_dump({"knowledge_root": str(root / "knowledge"), "device": {"adb": "offline-no-adb"}})
    )
    return root, config


@pytest.mark.parametrize("agent", ["codex", "hermes"])
async def test_install_check_and_real_stdio_probe_without_device(checkout, tmp_path, agent):
    root, config = checkout
    client = tmp_path / "profile" / ("client.toml" if agent == "codex" else "client.yaml")
    paths = resolve_paths(agent, config, client_config=client, skills_dir=tmp_path / "agent skills")
    assert not (await check_agent(paths))["configuration_ready"]
    first = setup_agent(paths)
    assert first["host_tools_loaded"] == "unverified"
    content = {Path(f["path"]): Path(f["path"]).read_bytes() for f in first["files"]}
    assert setup_agent(paths)["status"] == "unchanged"
    assert all(p.read_bytes() == text for p, text in content.items())
    result = await check_agent(paths, connect=True)
    assert result["configuration_ready"] is True, result
    assert result["mcp_connectivity"] == "connected", result
    assert result["mcp_probe"]["runtime_created"] is False
    assert result["host_tools_loaded"] == "unverified"
    assert not (root / "knowledge/Evidence/sessions").exists()


def test_config_conflict_prevents_partial_skill_install(checkout, tmp_path):
    root, config = checkout
    client = tmp_path / "client.toml"
    client.write_text('[mcp_servers.computer_phone_agent]\nurl = "https://example.invalid/mcp"\n')
    before = client.read_bytes()
    paths = resolve_paths("codex", config, client_config=client, skills_dir=tmp_path / "skills")
    with pytest.raises(AgentError):
        setup_agent(paths)
    assert client.read_bytes() == before
    assert not paths.skill_dir.exists()


async def test_mismatched_registration_is_not_launched(checkout, tmp_path, monkeypatch):
    root, config = checkout
    paths = resolve_paths(
        "codex", config, client_config=tmp_path / "client.toml", skills_dir=tmp_path / "skills"
    )
    setup_agent(paths)
    paths.client_config.write_text('[mcp_servers.computer_phone_agent]\ncommand = "unrelated-command"\n')
    probe = AsyncMock(side_effect=AssertionError("unrelated server must not launch"))
    monkeypatch.setattr("phone_agent.agent_onboarding.probe_registered_mcp", probe)
    result = await check_agent(paths, connect=True)
    assert result["configuration_ready"] is False
    assert result["mcp_connectivity"] == "not_checked"
    probe.assert_not_called()


async def test_missing_config_reports_setup_need_without_application(tmp_path):
    paths = resolve_paths("codex", tmp_path / "absent.yaml")
    result = await check_agent(paths)
    assert result["status"] == "needs_setup"


def test_file_updates_back_up_and_reject_changed_baseline(tmp_path):
    p = tmp_path / "client"
    p.write_text("original")
    p.chmod(0o640)
    update = FileUpdate(p, b"original", "replacement")
    result = update.apply()
    backup = Path(result["backup_path"])
    assert backup.read_bytes() == b"original"
    assert backup.stat().st_mode & 0o777 == 0o600
    assert p.stat().st_mode & 0o777 == 0o640
    assert update.apply()["status"] == "unchanged"
    conflict = FileUpdate(p, b"replacement", "next")
    p.write_text("user edit")
    with pytest.raises(AgentError):
        conflict.apply()
    assert p.read_text() == "user edit"


def test_cli_setup_bypasses_application_initialization(checkout, tmp_path, monkeypatch, capsys):
    from argparse import Namespace

    from phone_agent import cli

    root, config = checkout
    monkeypatch.setattr(cli, "Application", Mock(side_effect=AssertionError("no Runtime setup")))
    args = Namespace(
        command="agent-setup",
        agent="codex",
        config=config,
        project_root=root,
        client_config=tmp_path / "client.toml",
        skills_dir=tmp_path / "skills",
        replace=False,
    )
    assert asyncio.run(cli._run(args)) == 0
    assert json.loads(capsys.readouterr().out)["host_tools_loaded"] == "unverified"


def test_cli_setup_works_from_unrelated_working_directory(checkout, tmp_path):
    root, config = checkout
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "phone_agent",
            "--config",
            str(config),
            "agent-setup",
            "--agent",
            "codex",
            "--client-config",
            str(tmp_path / "client.toml"),
            "--skills-dir",
            str(tmp_path / "skills"),
        ],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stderr + run.stdout
    assert json.loads(run.stdout)["status"] == "updated"
    assert not (root / "knowledge/Evidence/sessions").exists()


def test_mac_configuration_example_is_loadable():
    config = AppConfig.model_validate(yaml.safe_load((ROOT / "config.example.yaml").read_text()))
    assert config.device.serial is None
    assert config.mirror.macos_input_compat is True
    assert config.perception.ocr_enabled and config.perception.ocr_backend == "rapidocr"


def test_hermes_profile_home_is_respected(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profile"))
    paths = resolve_paths("hermes", tmp_path / "repo/config.yaml")
    assert paths.client_config == tmp_path / "profile/config.yaml"
    assert paths.skill_dir == tmp_path / "profile/skills/computer-phone-agent"


def test_client_config_cannot_overwrite_project_config(checkout, tmp_path):
    root, config = checkout
    before = config.read_bytes()
    paths = resolve_paths("hermes", config, client_config=config, skills_dir=tmp_path / "skills")
    with pytest.raises(AgentError, match="overlaps"):
        setup_agent(paths, replace=True)
    assert config.read_bytes() == before
    assert not paths.skill_dir.exists()


def test_console_entry_and_module_share_the_same_interpreter_binding(checkout, tmp_path):
    root, config = checkout
    command = Path(sys.prefix) / "bin/phone-agent"
    common = ["--config", str(config), "mcp-config", "--format", "json"]
    module = subprocess.run(
        [sys.executable, "-m", "phone_agent", *common],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    console = subprocess.run(
        [str(command), *common], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True
    )
    assert json.loads(module.stdout) == json.loads(console.stdout)
    entry = json.loads(console.stdout)["mcpServers"]["computer_phone_agent"]
    assert Path(entry["command"]).parent.parent == Path(sys.prefix)


def test_hermes_active_profile_matches_native_cli(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    active = home / "profiles/finance"
    active.mkdir(parents=True)
    (home / "active_profile").write_text("finance\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    paths = resolve_paths("hermes", tmp_path / "repo/config.yaml")
    assert paths.client_config == active / "config.yaml"
    assert paths.skill_dir == active / "skills/computer-phone-agent"
    default = resolve_paths("hermes", tmp_path / "repo/config.yaml", profile="default")
    assert default.client_config == home / "config.yaml"
    monkeypatch.setenv("HERMES_HOME", str(active))
    assert resolve_paths("hermes", tmp_path / "repo/config.yaml").client_config == active / "config.yaml"


def test_invalid_or_missing_profile_is_not_created(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for profile in ("../other", "missing"):
        with pytest.raises(AgentError):
            resolve_paths("hermes", tmp_path / "config.yaml", profile=profile)
    assert not (tmp_path / "profiles").exists()


def test_explicit_paths_do_not_depend_on_a_stale_active_profile(tmp_path, monkeypatch):
    (tmp_path / "active_profile").write_text("removed-profile")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    client = tmp_path / "custom/client.yaml"
    skills = tmp_path / "custom/skills"
    paths = resolve_paths("hermes", tmp_path / "project/config.yaml", client_config=client, skills_dir=skills)
    assert paths.client_config == client
    assert paths.skill_dir == skills / "computer-phone-agent"


def test_apply_failure_reports_actual_partial_updates(checkout, tmp_path, monkeypatch):
    root, config = checkout
    paths = resolve_paths(
        "codex", config, client_config=tmp_path / "client.toml", skills_dir=tmp_path / "skills"
    )
    apply = FileUpdate.apply

    def fail_client(self):
        if self.path == paths.client_config:
            raise OSError("simulated write failure")
        return apply(self)

    monkeypatch.setattr(FileUpdate, "apply", fail_client)
    with pytest.raises(AgentError) as caught:
        setup_agent(paths)
    assert caught.value.code == "E_AGENT_SETUP_APPLY"
    assert len(caught.value.details["completed_updates"]) == 2
    assert (paths.skill_dir / "SKILL.md").is_file()
    assert not paths.client_config.exists()
