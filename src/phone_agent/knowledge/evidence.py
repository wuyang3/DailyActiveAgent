"""Safe YAML and persistence timing for session Evidence only.

KnowledgeStore owns payload normalization, identifiers, paths and its lock.
These helpers preserve the existing lock and atomic-write protocol. Memory,
pending candidates and audits retain their existing serializers and loaders.
"""

from __future__ import annotations

from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path
from typing import Any

import yaml

from phone_agent.common.errors import AgentError
from phone_agent.common.timing import timed

from .files import atomic_write, read_bytes, relative_parts, within


def evidence_yaml_load(payload: bytes | str) -> Any:
    """Parse Evidence using the available safe loader and the existing error map.

    The caller still owns source/path/hash validation. Parser selection depends
    only on C-extension availability; parse errors do not change the selection.
    """
    with timed("knowledge.evidence.parse"):
        try:
            loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
            return yaml.load(payload, Loader=loader)
        except (yaml.YAMLError, UnicodeError, ValueError) as exc:
            raise AgentError("E_SCHEMA_MISMATCH", "Invalid safe YAML", reason=str(exc)) from exc


def evidence_yaml_bytes(payload: Any) -> bytes:
    """Serialize a normalized Evidence payload using the available safe dumper.

    Loaded values retain their meaning; C and Python emitters can differ in
    Unicode escaping. Keep byte-sensitive Memory/CAS serialization separate.
    """
    with timed("knowledge.evidence.serialize"):
        try:
            dumper = getattr(yaml, "CSafeDumper", yaml.SafeDumper)
            return yaml.dump(payload, Dumper=dumper, allow_unicode=True, sort_keys=False).encode("utf-8")
        except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
            raise AgentError(
                "E_SCHEMA_MISMATCH", "Payload cannot be serialized to YAML", reason=str(exc)
            ) from exc


@contextmanager
def evidence_lock(lock: AbstractContextManager):
    """Time entry into the store's existing lock, excluding body and release.

    ExitStack preserves the original context manager's exception and cleanup
    behavior, including failure during acquisition and errors in the body.
    """
    with ExitStack() as stack:
        with timed("knowledge.evidence.lock_wait"):
            stack.enter_context(lock)
        yield


def atomic_write_evidence(root: Path, path: Path, content: bytes) -> None:
    """Time the unchanged path checks, flush/fsync and atomic replacement."""
    with timed("knowledge.evidence.atomic_write"):
        atomic_write(root, path, content)


def read_tool_result(root: Path, result_ref: str) -> dict:
    """Read a tool result, timing record or JSON Pointer, without a live session."""
    if not isinstance(result_ref, str) or not result_ref:
        raise AgentError("E_INVALID_PATH", "Expected a tool result reference")
    filename, separator, pointer = result_ref.partition("#")
    path = Path(filename)
    if path.is_absolute():
        try:
            filename = str(path.relative_to(root))
        except ValueError as exc:
            raise AgentError("E_INVALID_PATH", "Tool result is outside the knowledge root") from exc
    parts = relative_parts(filename)
    if (
        len(parts) != 4
        or parts[:2] != ("Evidence", "sessions")
        or not parts[-1].startswith(("tool_result_", "timing_"))
        or not parts[-1].endswith(".yaml")
    ):
        raise AgentError("E_INVALID_PATH", "Expected a tool result or timing record in Evidence/sessions")
    path = within(root, *parts)
    try:
        content = read_bytes(root, path)
    except OSError as exc:
        raise AgentError("E_EVIDENCE_READ", "Cannot read tool result", reason=str(exc)) from exc
    if content is None:
        raise AgentError("E_FILE_NOT_FOUND", "Tool result does not exist", path=str(path))
    value = evidence_yaml_load(content)
    if not isinstance(value, dict):
        raise AgentError("E_SCHEMA_MISMATCH", "Archived tool result must be a mapping", path=str(path))
    if pointer:
        if not pointer.startswith("/"):
            raise AgentError("E_INVALID_REFERENCE", "Expected a JSON Pointer fragment", pointer=pointer)
        for token in pointer[1:].split("/"):
            # Validate escapes before decoding; ~01 denotes the literal key ~1.
            rest = token.replace("~0", "").replace("~1", "")
            if "~" in rest:
                raise AgentError("E_INVALID_REFERENCE", "Invalid JSON Pointer escape", pointer=pointer)
            key = token.replace("~1", "/").replace("~0", "~")
            if isinstance(value, dict) and key in value:
                value = value[key]
            elif (
                isinstance(value, list)
                and key.isascii()
                and key.isdecimal()
                and (key == "0" or not key.startswith("0"))
                and len(key) <= len(str(len(value)))
                and int(key) < len(value)
            ):
                value = value[int(key)]
            else:
                raise AgentError("E_INVALID_REFERENCE", "JSON Pointer does not resolve", pointer=pointer)
    return {"result_ref": str(path) + (f"#{pointer}" if separator else ""), "result": value}
