"""Exercise Skill plans and real file application without a device or client process."""

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from phone_agent.agent_files import FileUpdate
from phone_agent.agent_skill import inspect_skill_install, prepare_skill_install
from phone_agent.common.errors import AgentError
from phone_agent.mcp_config import server_config

_REPOSITORY = Path(__file__).resolve().parents[1]
_RELATIVE_SOURCE = Path("skills/computer-phone-agent/SKILL.md")


@pytest.fixture
def installation(tmp_path):
    root = tmp_path / "中文 项目's repo"
    source = root / _RELATIVE_SOURCE
    source.parent.mkdir(parents=True)
    source.write_bytes((_REPOSITORY / _RELATIVE_SOURCE).read_bytes())
    references = source.parent / "references"
    references.mkdir()
    (references / "mcp-and-batch.md").write_text("仓库原始 reference\n", encoding="utf-8")
    config = root / "配置 文件.yaml"
    config.write_text("device: {}\n", encoding="utf-8")
    return root, config, tmp_path / "Agent 技能" / "computer-phone-agent", "codex"


def _apply(updates):
    return [update.apply() for update in updates]


def _install(arguments):
    updates, report = prepare_skill_install(*arguments)
    _apply(updates)
    return report


@pytest.mark.parametrize("agent", ["codex", "hermes"])
def test_prepare_writes_nothing_and_real_apply_is_idempotent(installation, agent):
    root, config, directory, _ = installation
    arguments = root, config, directory, agent
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    updates, report = prepare_skill_install(*arguments)
    assert len(updates) == 2
    assert all(isinstance(update, FileUpdate) and update.original is None for update in updates)
    assert report["status"] == "prepared"
    assert not directory.exists()
    assert before == {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert inspect_skill_install(*arguments)["status"] == "missing"

    results = _apply(updates)
    assert all(result["status"] == "created" for result in results)
    assert {path.name for path in directory.iterdir()} == {"SKILL.md", "agent-install.json"}
    manifest = json.loads((directory / "agent-install.json").read_text())
    assert manifest == {
        "schema_version": 1,
        "agent": agent,
        "project_root": str(root.resolve()),
        "config_path": str(config.resolve()),
        "source_skill": str((root / _RELATIVE_SOURCE).resolve()),
        "managed_files": {"SKILL.md": hashlib.sha256((directory / "SKILL.md").read_bytes()).hexdigest()},
    }
    updates, report = prepare_skill_install(*arguments)
    assert updates == []
    assert report["ready"] and not report["changed"]
    assert inspect_skill_install(*arguments)["ready"]


def test_shim_keeps_source_metadata_and_absolute_reference_base_from_any_cwd(
    installation, tmp_path, monkeypatch
):
    root, config, directory, _ = installation
    elsewhere = tmp_path / "任意 cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    _install(installation)
    source = root / _RELATIVE_SOURCE
    text = (directory / "SKILL.md").read_text(encoding="utf-8")
    _, frontmatter, body = text.split("---", 2)
    metadata = yaml.safe_load(source.read_text(encoding="utf-8").split("---", 2)[1])
    assert yaml.safe_load(frontmatter) == {key: metadata[key] for key in ("name", "description")}
    locations = json.loads(body.split("```json\n", 1)[1].split("```", 1)[0])
    assert Path(locations["source_skill"]).read_bytes() == source.read_bytes()
    reference = Path(locations["source_skill"]).parent / "references/mcp-and-batch.md"
    assert reference.read_text(encoding="utf-8") == "仓库原始 reference\n"
    assert locations["project_root"] == str(root)
    assert locations["config_path"] == str(config)
    assert "computer_phone_agent" in body
    assert "query_knowledge" in body
    assert "权威 Skill 所在目录" in body
    assert shlex.split(f"cd -- {shlex.quote(str(root))}") == ["cd", "--", str(root)]
    assert f"cd -- {shlex.quote(str(root))}" in body
    assert f"--config {shlex.quote(str(config))}" in body
    assert "## 选择执行方式" not in body
    assert inspect_skill_install(*installation)["ready"]


def test_source_body_updates_need_no_install_updates(installation):
    root, _, directory, _ = installation
    _install(installation)
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    source = root / _RELATIVE_SOURCE
    with source.open("a", encoding="utf-8") as handle:
        handle.write("\n新权威正文，仅在源文件更新。\n")
    updates, report = prepare_skill_install(*installation)
    assert updates == [] and report["ready"]
    assert before == {path.name: path.read_bytes() for path in directory.iterdir()}


def test_shim_cli_launches_without_activated_venv_and_follows_authoritative_references(tmp_path, monkeypatch):
    directory = tmp_path / "独立 安装入口"
    config = _REPOSITORY / "config.example.yaml"
    _install((_REPOSITORY, config, directory, "codex"))
    elsewhere = tmp_path / "任意 cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    text = (directory / "SKILL.md").read_text(encoding="utf-8")
    locations = json.loads(text.split("```json\n", 1)[1].split("```", 1)[0])
    source = Path(locations["source_skill"])
    authority = source.read_text(encoding="utf-8")
    reference = re.search(r"\[Agent安装与检查\]\(([^)]+)\)", authority).group(1)
    assert "agent-setup --agent codex" in (source.parent / reference).read_text(encoding="utf-8")
    command = shlex.split(re.search(r"再调用 `([^`]+)`", text).group(1))
    expected = server_config(config)
    assert command == [expected["command"], *expected["args"][:-1]]
    cwd = Path(locations["project_root"])
    result = subprocess.run(
        [*command, "agent-check", "--help"],
        cwd=cwd,
        env={**os.environ, "PATH": "/usr/bin:/bin"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--agent" in result.stdout


def test_shim_quotes_interpreter_and_config_paths_with_spaces(installation, monkeypatch):
    root, config, _, _ = installation
    prefix = root / "虚拟 环境's"
    executable = prefix / "bin/python"
    executable.parent.mkdir(parents=True)
    executable.symlink_to(sys.executable)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    updates, _ = prepare_skill_install(*installation)
    text = next(update.content for update in updates if update.path.name == "SKILL.md")
    command = shlex.split(re.search(r"再调用 `([^`]+)`", text).group(1))
    assert command == [str(executable), "-m", "phone_agent", "--config", str(config)]


def test_shim_install_unchanged_between_python_and_python3_aliases(installation, monkeypatch):
    root, config, directory, _ = installation
    prefix = root / "venv"
    interpreter = prefix / "bin/python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "executable", str(prefix / "bin/python3"))
    _install(installation)
    monkeypatch.setattr(sys, "executable", str(interpreter))
    assert prepare_skill_install(*installation)[0] == []
    text = (directory / "SKILL.md").read_text(encoding="utf-8")
    command = shlex.split(re.search(r"再调用 `([^`]+)`", text).group(1))
    assert command[0] == server_config(config)["command"] == str(interpreter)


def test_source_metadata_update_plans_managed_files_and_defers_backup(installation):
    root, _, directory, _ = installation
    _install(installation)
    original = (directory / "SKILL.md").read_bytes()
    source = root / _RELATIVE_SOURCE
    source.write_text(source.read_text(encoding="utf-8").replace("description: ", "description: 更新说明："))
    updates, _ = prepare_skill_install(*installation)
    assert len(updates) == 2
    assert (directory / "SKILL.md").read_bytes() == original
    assert not list(directory.glob("*.bak_*"))
    results = _apply(updates)
    backup = next(result["backup_path"] for result in results if result["path"].endswith("SKILL.md"))
    assert Path(backup).read_bytes() == original
    assert inspect_skill_install(*installation)["ready"]


@pytest.mark.parametrize("managed", [False, True])
def test_conflicting_user_skill_needs_replace_and_preserves_other_files(installation, managed):
    _, _, directory, _ = installation
    if managed:
        _install(installation)
    else:
        directory.mkdir(parents=True)
    skill = directory / "SKILL.md"
    skill.write_text("用户自己的 Skill\n", encoding="utf-8")
    extra = directory / "notes.txt"
    extra.write_bytes(b"keep user data")
    original = skill.read_bytes()
    assert inspect_skill_install(*installation)["status"] == ("modified" if managed else "unmanaged")
    with pytest.raises(AgentError) as caught:
        prepare_skill_install(*installation)
    assert caught.value.code == "E_AGENT_SETUP_CONFLICT"
    assert skill.read_bytes() == original
    updates, _ = prepare_skill_install(*installation, replace=True)
    assert not list(directory.glob("*.bak_*"))
    assert next(update for update in updates if update.path == skill).original == original
    results = _apply(updates)
    skill_result = next(result for result in results if result["path"] == str(skill))
    assert Path(skill_result["backup_path"]).read_bytes() == original
    assert extra.read_bytes() == b"keep user data"
    assert inspect_skill_install(*installation)["ready"]


def test_move_requires_explicit_rebinding_and_backs_up_old_entry(installation, tmp_path):
    root, config, directory, agent = installation
    _install(installation)
    old_skill = (directory / "SKILL.md").read_bytes()
    moved = tmp_path / "移动 后的项目"
    root.rename(moved)
    arguments = moved, moved / config.name, directory, agent
    assert inspect_skill_install(*installation)["status"] == "source_missing"
    assert inspect_skill_install(*arguments)["status"] == "binding_mismatch"
    with pytest.raises(AgentError) as caught:
        prepare_skill_install(*arguments)
    assert caught.value.code == "E_AGENT_SETUP_CONFLICT"
    updates, _ = prepare_skill_install(*arguments, replace=True)
    assert (directory / "SKILL.md").read_bytes() == old_skill
    results = _apply(updates)
    backup = next(result["backup_path"] for result in results if result["path"].endswith("SKILL.md"))
    assert Path(backup).read_bytes() == old_skill
    assert inspect_skill_install(*arguments)["ready"]
    assert prepare_skill_install(*arguments)[0] == []


@pytest.mark.parametrize("binding", ["agent", "project_root", "config_path", "source_skill"])
def test_inspection_checks_every_manifest_binding(installation, binding):
    _, _, directory, _ = installation
    _install(installation)
    manifest = directory / "agent-install.json"
    data = json.loads(manifest.read_text())
    data[binding] += "-other"
    manifest.write_text(json.dumps(data))
    state = inspect_skill_install(*installation)
    assert not state["ready"] and state["status"] == "binding_mismatch"
    with pytest.raises(AgentError):
        prepare_skill_install(*installation)


@pytest.mark.parametrize(
    "content",
    [b"not-json", b"\xff", b"[]", b'{"schema_version": 2}', b'{"schema_version": true}'],
)
def test_invalid_manifest_conflicts_and_replace_repairs(installation, content):
    _, _, directory, _ = installation
    _install(installation)
    manifest = directory / "agent-install.json"
    manifest.write_bytes(content)
    assert inspect_skill_install(*installation)["status"] == "invalid_manifest"
    with pytest.raises(AgentError):
        prepare_skill_install(*installation)
    results = _apply(prepare_skill_install(*installation, replace=True)[0])
    backup = next(result["backup_path"] for result in results if result["path"] == str(manifest))
    assert Path(backup).read_bytes() == content
    assert inspect_skill_install(*installation)["ready"]


def test_missing_managed_file_and_invalid_hash_are_reported(installation):
    _, _, directory, _ = installation
    _install(installation)
    (directory / "SKILL.md").unlink()
    assert inspect_skill_install(*installation)["status"] == "missing_skill"
    with pytest.raises(AgentError):
        prepare_skill_install(*installation)
    _apply(prepare_skill_install(*installation, replace=True)[0])
    manifest = directory / "agent-install.json"
    data = json.loads(manifest.read_text())
    data["managed_files"]["SKILL.md"] = "invalid"
    manifest.write_text(json.dumps(data))
    assert inspect_skill_install(*installation)["status"] == "invalid_manifest"


@pytest.mark.parametrize("content", [None, "no frontmatter", "---\nname: example\n---\n", "---\n[]\n---\n"])
def test_source_errors_are_agent_errors_without_creating_install(installation, content):
    root, _, directory, _ = installation
    source = root / _RELATIVE_SOURCE
    if content is None:
        source.unlink()
    else:
        source.write_text(content)
    with pytest.raises(AgentError) as caught:
        prepare_skill_install(*installation)
    assert caught.value.code == "E_AGENT_SETUP_INPUT"
    assert not directory.exists()


def test_real_yaml_frontmatter_handles_folded_description_and_extra_metadata(installation):
    root, _, directory, _ = installation
    (root / _RELATIVE_SOURCE).write_text(
        "---\nname: computer-phone-agent\ndescription: >-\n  中文说明：\n  with spaces and # symbols\n"
        "license: local\n---\n原始正文\n",
        encoding="utf-8",
    )
    _install(installation)
    metadata = yaml.safe_load((directory / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[1])
    assert metadata == {"name": "computer-phone-agent", "description": "中文说明： with spaces and # symbols"}


def test_original_source_cannot_be_replaced(installation):
    root, config, _, agent = installation
    source = root / _RELATIVE_SOURCE
    original = source.read_bytes()
    with pytest.raises(AgentError) as caught:
        prepare_skill_install(root, config, source.parent, agent, replace=True)
    assert caught.value.code == "E_AGENT_SETUP_CONFLICT"
    assert source.read_bytes() == original


@pytest.mark.parametrize("operation", [prepare_skill_install, inspect_skill_install])
def test_invalid_agent_and_unreadable_install_file_are_agent_errors(installation, operation):
    root, config, directory, _ = installation
    with pytest.raises(AgentError) as caught:
        operation(root, config, directory, "unsupported")
    assert caught.value.code == "E_AGENT_SETUP_INPUT"
    (directory / "SKILL.md").mkdir(parents=True)
    with pytest.raises(AgentError) as caught:
        operation(*installation)
    assert caught.value.code == "E_AGENT_SETUP_IO"


def test_apply_detects_concurrent_user_edit(installation):
    _, _, directory, _ = installation
    _install(installation)
    (directory / "SKILL.md").write_bytes(b"first edit")
    updates, _ = prepare_skill_install(*installation, replace=True)
    (directory / "SKILL.md").write_bytes(b"concurrent edit")
    with pytest.raises(AgentError) as caught:
        updates[0].apply()
    assert caught.value.code == "E_AGENT_SETUP_CONFLICT"
    assert (directory / "SKILL.md").read_bytes() == b"concurrent edit"


def test_import_prepare_inspect_need_no_device_modules(installation, tmp_path):
    script = """
import importlib.abc
import sys
from pathlib import Path

class RejectDeviceImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        blocked = (
            'phone_agent.app', 'phone_agent.runtime', 'phone_agent.device',
            'phone_agent.perception', 'phone_agent.drivers', 'phone_agent.server',
            'uiautomator2', 'adbutils',
        )
        if any(fullname == prefix or fullname.startswith(prefix + '.') for prefix in blocked):
            raise AssertionError('Unexpected device dependency: ' + fullname)

sys.meta_path.insert(0, RejectDeviceImports())
from phone_agent.agent_skill import prepare_skill_install, inspect_skill_install
arguments = (*map(Path, sys.argv[1:4]), sys.argv[4])
updates, report = prepare_skill_install(*arguments)
assert len(updates) == 2
assert inspect_skill_install(*arguments)['status'] == 'missing'
"""
    result = subprocess.run(
        [sys.executable, "-c", script, *map(str, installation)],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert not installation[2].exists()
