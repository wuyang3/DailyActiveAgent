"""Prepare local MCP registrations; the caller owns all file writes and probes."""

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import tomlkit
import yaml
from tomlkit.exceptions import ParseError
from tomlkit.items import InlineTable

from phone_agent.agent_files import FileUpdate
from phone_agent.common.errors import AgentError
from phone_agent.mcp_config import server_config

_SERVER = "computer_phone_agent"
_LAUNCH_FIELDS = ("command", "args", "cwd")
_TIMEOUTS = {
    "codex": {"startup_timeout_sec": 20, "tool_timeout_sec": 300},
    "hermes": {"connect_timeout": 20, "timeout": 300},
}
_REMOTE_FIELDS = (
    "url",
    "headers",
    "http_headers",
    "env_http_headers",
    "bearer_token",
    "bearer_token_env_var",
    "auth",
    "oauth",
)


@dataclass
class _ClientConfig:
    original: bytes | None
    text: str
    values: dict
    document: object


def _invalid(message: str, **details) -> AgentError:
    return AgentError("E_AGENT_CONFIG_INVALID", message, **details)


def _parse(agent: str, text: str) -> tuple[dict, object]:
    try:
        if agent == "codex":
            document = tomlkit.parse(text)
            return document.unwrap(), document
        document = yaml.compose(text, Loader=yaml.SafeLoader)
        values = yaml.safe_load(text)
    except (ParseError, yaml.YAMLError) as exc:
        # Parser messages can contain complete lines, including env and tokens.
        details = {"parser_error": type(exc).__name__}
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            details.update(line=mark.line + 1, column=mark.column + 1)
        elif isinstance(exc, ParseError):
            details.update(line=exc.line, column=exc.col)
        kind = "TOML" if agent == "codex" else "YAML"
        raise _invalid(f"Invalid {kind} client configuration", **details) from None
    if document is None or (
        isinstance(document, yaml.ScalarNode)
        and document.tag == "tag:yaml.org,2002:null"
        and document.value == ""
    ):
        return {}, document
    if not isinstance(values, dict) or not isinstance(document, yaml.MappingNode):
        raise _invalid("Client configuration must be a mapping")
    # Duplicate keys make a scoped update ambiguous even if safe_load accepts it.
    keys = [key.value for key, _ in document.value if isinstance(key, yaml.ScalarNode)]
    if len(keys) != len(set(keys)):
        raise _invalid("Client configuration has duplicate top-level keys")
    return values, document


def _load(agent: str, client_config: Path) -> _ClientConfig:
    if agent not in _TIMEOUTS:
        raise _invalid("Agent must be codex or hermes")
    try:
        original = client_config.read_bytes()
    except FileNotFoundError:
        original = None
    except OSError as exc:
        raise _invalid("Cannot read client configuration", io_error=type(exc).__name__) from None
    try:
        text = original.decode("utf-8") if original is not None else ""
    except UnicodeDecodeError:
        raise _invalid("Client configuration must use UTF-8") from None
    values, document = _parse(agent, text)
    servers = values.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise _invalid("mcp_servers must be a mapping")
    if _SERVER in servers and not isinstance(servers[_SERVER], dict):
        raise _invalid("mcp_servers.computer_phone_agent must be a mapping")
    return _ClientConfig(original, text, values, document)


def _mismatches(entry: dict, expected: dict) -> list[str]:
    fields = [key for key in _LAUNCH_FIELDS if entry.get(key) != expected[key]]
    fields.extend(key for key in _REMOTE_FIELDS if key in entry)
    fields.extend(key for key in ("transport", "type") if key in entry and entry[key] != "stdio")
    return fields


def _report(entry: dict | None, expected: dict, agent: str) -> dict:
    if entry is None:
        return {
            "ready": False,
            "status": "missing",
            "message": "computer_phone_agent MCP registration is missing",
            "mismatched_fields": [],
        }
    mismatches = _mismatches(entry, expected)
    disabled = entry.get("enabled") is False or entry.get("disabled") is True
    # Hermes accepts these quoted boolean values in addition to YAML booleans.
    enabled = entry.get("enabled")
    if agent == "hermes" and isinstance(enabled, str):
        disabled = disabled or enabled.strip().lower() in {"false", "0", "no", "off"}
    if disabled:
        status, message = "disabled", "computer_phone_agent MCP registration is disabled"
    elif mismatches:
        status, message = "conflict", "MCP launch fields differ; explicit replace is required"
    else:
        status, message = "ready", "computer_phone_agent MCP registration is ready"
    return {
        "ready": not disabled and not mismatches,
        "status": status,
        "message": message,
        "mismatched_fields": mismatches,
    }


def inspect_mcp_registration(agent: str, client_config: Path, config_path: Path) -> dict:
    """Return only public readiness diagnostics, with no client secrets or old values."""
    try:
        client = _load(agent, client_config.expanduser())
    except AgentError as exc:
        details = []
        if "parser_error" in exc.details:
            details.append(exc.details["parser_error"])
        if "line" in exc.details:
            details.append(f"line {exc.details['line']}, column {exc.details['column']}")
        location = " (" + "; ".join(details) + ")" if details else ""
        return {
            "ready": False,
            "status": "invalid",
            "message": str(exc) + location,
            "mismatched_fields": [],
        }
    if client.original is None:
        return {
            "ready": False,
            "status": "missing",
            "message": "Client configuration file is missing",
            "mismatched_fields": [],
        }
    entry = client.values.get("mcp_servers", {}).get(_SERVER)
    return _report(entry, server_config(config_path), agent)


def read_registered_server(agent: str, client_config: Path) -> dict | None:
    """Internal probe input. May contain secrets; never include this in public output."""
    client = _load(agent, client_config.expanduser())
    return deepcopy(client.values.get("mcp_servers", {}).get(_SERVER))


def _yaml_content_end(text: str, node: yaml.Node) -> int:
    """Block collection end marks consume following comments; keep those outside edits."""
    # Tokens retain the actual alias location; compose resolves aliases to old nodes.
    return max(
        token.end_mark.index
        for token in yaml.scan(text, Loader=yaml.SafeLoader)
        if node.start_mark.index <= token.start_mark.index < node.end_mark.index
        and not isinstance(token, yaml.BlockEndToken)
    )


def _yaml_dump(values: dict, *, flow: bool = False) -> str:
    return yaml.safe_dump(values, allow_unicode=True, sort_keys=False, default_flow_style=flow, width=1000)


def _render_hermes(client: _ClientConfig, servers: dict) -> str:
    root = client.document
    pair = None
    if isinstance(root, yaml.MappingNode):
        pair = next(((key, value) for key, value in root.value if key.value == "mcp_servers"), None)
    if pair is not None:
        key, value = pair
        if value.start_mark.index < key.end_mark.index:
            raise _invalid("Cannot safely update an aliased mcp_servers section")
        if root.flow_style or value.flow_style:
            # Replacing the value also preserves inline comments and root flow syntax.
            start, end = value.start_mark.index, value.end_mark.index
            replacement = _yaml_dump(servers, flow=True).rstrip("\n")
        else:
            start, end = key.start_mark.index, _yaml_content_end(client.text, value)
            replacement = _yaml_dump({"mcp_servers": servers})
            if not client.text[:end].endswith("\n"):
                replacement = replacement.rstrip("\n")
            indent = " " * key.start_mark.column
            replacement = replacement.replace("\n", "\n" + indent).rstrip(" ")
        return client.text[:start] + replacement + client.text[end:]
    if isinstance(root, yaml.MappingNode) and root.flow_style:
        position = root.end_mark.index - 1
        addition = _yaml_dump({"mcp_servers": servers}, flow=True).strip()[1:-1]
        return client.text[:position] + (", " if root.value else "") + addition + client.text[position:]
    position = root.end_mark.index if root is not None else len(client.text)
    prefix = client.text[:position]
    separator = "" if not prefix or prefix.endswith("\n") else "\n"
    indent = " " * root.start_mark.column if root is not None else ""
    addition = _yaml_dump({"mcp_servers": servers})
    addition = "".join(indent + line if line.strip() else line for line in addition.splitlines(keepends=True))
    return prefix + separator + addition + client.text[position:]


def _render_codex(client: _ClientConfig, entry: dict) -> str:
    document = client.document
    if "mcp_servers" not in document:
        document["mcp_servers"] = tomlkit.table()
    servers = document["mcp_servers"]
    if _SERVER not in servers:
        servers[_SERVER] = tomlkit.inline_table() if isinstance(servers, InlineTable) else tomlkit.table()
    target = servers[_SERVER]
    for key in list(target):
        if key not in entry:
            del target[key]
    for key, value in entry.items():
        if key not in target or target[key] != value:
            target[key] = value
    return tomlkit.dumps(document)


def prepare_mcp_registration(
    agent: str, client_config: Path, config_path: Path, replace: bool = False
) -> tuple[list[FileUpdate], dict]:
    """Plan a scoped registration update with a bytes baseline, without writing files.

    Invalid configuration raises E_AGENT_CONFIG_INVALID; a different launch raises
    E_AGENT_SETUP_CONFLICT unless replace=True. The report describes the planned
    configuration, retaining disabled state. Apply updates through FileUpdate.
    """
    client_config = client_config.expanduser().resolve()
    client = _load(agent, client_config)
    expected = server_config(config_path)
    servers = deepcopy(client.values.get("mcp_servers", {}))
    entry = servers.get(_SERVER)
    mismatches = _mismatches(entry, expected) if entry is not None else []
    if mismatches and not replace:
        raise AgentError(
            "E_AGENT_SETUP_CONFLICT",
            "MCP launch fields differ; explicit replace is required",
            mismatched_fields=mismatches,
        )
    entry = deepcopy(entry) if entry is not None else {}
    if mismatches:
        for key in _REMOTE_FIELDS:
            entry.pop(key, None)
        for key in ("transport", "type"):
            if key in entry and entry[key] != "stdio":
                del entry[key]
    entry.update(expected)
    for key, value in _TIMEOUTS[agent].items():
        entry.setdefault(key, value)
    servers[_SERVER] = entry
    report = _report(entry, expected, agent)
    planned = deepcopy(client.values)
    planned["mcp_servers"] = servers
    if planned == client.values:
        return [], report
    content = _render_codex(client, entry) if agent == "codex" else _render_hermes(client, servers)
    # Reparse the complete document, including other MCP servers and model values.
    actual, _ = _parse(agent, content)
    if actual != planned:
        raise _invalid("Cannot safely update MCP registration while preserving other settings")
    return [FileUpdate(path=client_config, original=client.original, content=content)], report
