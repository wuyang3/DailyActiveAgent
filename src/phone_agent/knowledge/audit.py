"""Small immutable audit records, separate from Memory and raw observations."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from phone_agent.common.errors import AgentError

from .files import atomic_write, digest, within, yaml_bytes


def error_summary(error: Exception) -> dict:
    # ValidationError messages may contain complete input values. Audit only the
    # error type/code, leaving detailed diagnostics on the original exception.
    return {
        "type": type(error).__name__,
        "code": error.code
        if isinstance(error, AgentError)
        else "E_STORAGE_IO"
        if isinstance(error, OSError)
        else "E_INTERNAL",
    }


class WriteAudit:
    """Run inside the store lock. Audit failure never changes a Memory outcome.

    Success dictionaries gain audit_status/audit_path/memory_written. Failure
    exceptions retain their type and gain these attributes plus before/after
    hashes; AgentError also exposes the metadata in its structured details.
    """

    def __init__(self, root: Path, operation: str, target: dict, expected_hash: str | None = None, **refs):
        self.root = root
        self.result: dict | None = None
        self.record: dict[str, Any] = {
            "audit_id": uuid4().hex,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "operation": operation,
            "target": self.references(target),
            "path": None,
            "expected_hash": expected_hash[:512] if isinstance(expected_hash, str) else None,
            "before_hash": None,
            "after_hash": None,
            "hashes_known": False,
            "memory_written": False,
            "outcome": "success",
            "evidence_refs": self.references(refs),
        }

    @staticmethod
    def references(values: dict) -> dict:
        return {key: value[:512] if isinstance(value, str) else None for key, value in values.items()}

    def track(self, path: Path, previous: bytes | None):
        before = digest(previous) if previous is not None else None
        self.record.update(
            path=str(path.relative_to(self.root)),
            before_hash=before,
            after_hash=before,
            hashes_known=True,
        )

    def written(self, content: bytes):
        self.record.update(after_hash=digest(content), memory_written=True)

    def returning(self, result: dict) -> dict:
        self.result = result
        return result

    def __enter__(self):
        return self

    def __exit__(self, exception_type, exception, traceback):
        if exception is not None:
            self.record["outcome"] = (
                "partial"
                if self.record["memory_written"]
                else "rejected"
                if isinstance(exception, AgentError)
                else "failed"
            )
            self.record["error"] = error_summary(exception)
        metadata = {"memory_written": self.record["memory_written"]}
        try:
            path = within(self.root, "Evidence", "audit", f"{self.record['audit_id']}.yaml")
            atomic_write(self.root, path, yaml_bytes(self.record))
            metadata.update(audit_status="recorded", audit_path=str(path))
        except Exception as audit_error:
            metadata.update(
                audit_status="failed",
                audit_path=None,
                audit_error={"code": "E_AUDIT_WRITE_FAILED", "cause": error_summary(audit_error)},
            )
        if self.result is not None:
            self.result.update(metadata)
        if exception is not None:
            failure_metadata = {
                **metadata,
                "content_hash_before": self.record["before_hash"],
                "content_hash_after": self.record["after_hash"],
                "hashes_known": self.record["hashes_known"],
            }
            for key, value in failure_metadata.items():
                setattr(exception, key, value)
            if isinstance(exception, AgentError):
                exception.details.update(failure_metadata)
        return False
