"""Constrained paths, safe YAML, and atomic file replacement."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from phone_agent.common.errors import AgentError


def identifier(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value in {".", ".."}
        or value != value.strip()
        or any(c in value for c in "/\\\x00")
        or any(ord(c) < 32 for c in value)
        or ":" in value
    ):
        raise AgentError("E_INVALID_PATH", "Expected a single nonempty identifier", identifier=value)
    return value


def within(root: Path, *parts: str) -> Path:
    """Reject symlinks as well as escapes, including dangling symlinks."""
    path = root.joinpath(*parts)
    if not path.is_relative_to(root):
        raise AgentError("E_INVALID_PATH", "Path escapes the knowledge root")
    current = root
    for part in path.relative_to(root).parts:
        if part in {".", ".."}:
            raise AgentError("E_INVALID_PATH", "Relative path traversal is forbidden")
        current = current / part
        if current.is_symlink():
            raise AgentError("E_INVALID_PATH", "Symlinks are forbidden in knowledge paths", path=str(current))
    if not path.resolve().is_relative_to(root):
        raise AgentError("E_INVALID_PATH", "Path escapes the knowledge root")
    return path


def relative_parts(value: str) -> tuple[str, ...]:
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or "\x00" in value
        or re.match(r"^[A-Za-z]:", value)
    ):
        raise AgentError("E_INVALID_PATH", "Invalid relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")):
        raise AgentError("E_INVALID_PATH", "Expected a contained relative path", path=value)
    for part in path.parts:
        identifier(part)
    return path.parts


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_bytes(root: Path, path: Path) -> bytes | None:
    within(root, str(path.relative_to(root)))
    if not path.exists():
        return None
    if not path.is_file():
        raise AgentError("E_INVALID_PATH", "Expected a regular file", path=str(path))
    return path.read_bytes()


def yaml_load(data: bytes | str) -> Any:
    try:
        return yaml.safe_load(data)
    except (yaml.YAMLError, UnicodeError, ValueError) as exc:
        raise AgentError("E_SCHEMA_MISMATCH", "Invalid safe YAML", reason=str(exc)) from exc


def yaml_bytes(payload: Any) -> bytes:
    try:
        return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False).encode("utf-8")
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        raise AgentError(
            "E_SCHEMA_MISMATCH", "Payload cannot be serialized to YAML", reason=str(exc)
        ) from exc


def atomic_write(root: Path, path: Path, content: bytes) -> None:
    within(root, str(path.relative_to(root)))
    path.parent.mkdir(parents=True, exist_ok=True)
    within(root, str(path.relative_to(root)))
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            temporary = stream.name
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
