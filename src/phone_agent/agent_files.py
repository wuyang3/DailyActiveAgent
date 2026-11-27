"""Small, checked file updates for local Agent installation."""

import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from phone_agent.common.errors import AgentError


@dataclass(frozen=True)
class FileUpdate:
    path: Path
    original: bytes | None
    content: str

    def apply(self) -> dict:
        actual = self.path.read_bytes() if self.path.exists() else None
        desired = self.content.encode("utf-8")
        if actual == desired:
            return {"path": str(self.path), "status": "unchanged"}
        if actual != self.original:
            raise AgentError(
                "E_AGENT_SETUP_CONFLICT", "File changed after setup was prepared", path=str(self.path)
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        mode = stat.S_IMODE(self.path.stat().st_mode) if actual is not None else 0o600
        backup = None
        if actual is not None:
            backup = self.path.with_name(self.path.name + ".bak_" + uuid4().hex)
            descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(actual)
        descriptor, temporary = tempfile.mkstemp(prefix="." + self.path.name + ".", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                os.fchmod(handle.fileno(), mode)
                handle.write(desired)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return {
            "path": str(self.path),
            "status": "updated" if actual is not None else "created",
            "backup_path": str(backup) if backup else None,
        }
