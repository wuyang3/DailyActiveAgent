"""Prepare fixed image references once per immutable asset in a Runtime session."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.perception.verification_image import (
    ImageReferencePreparationError,
    prepare_verification_image_reference,
)


def asset_key(asset) -> str:
    value = json.dumps(asset.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()


class ImageReferenceCache:
    def __init__(self, knowledge_root: Path):
        self.evidence_root = (knowledge_root / "Evidence").resolve()
        self._entries = {}

    def get(self, asset):
        return self._entries.get(asset_key(asset), {}).get("reference")

    def prepare(self, asset) -> dict:
        key = asset_key(asset)
        if key in self._entries:
            return {**self._entries[key]["diagnostics"], "cache_hit": True, "preparation_ms": 0.0}
        paths = []
        for ref in asset.evidence_refs:
            path = Path(ref)
            if path.suffix.lower() != ".png":
                continue
            if not path.is_absolute():
                # Relative references are rooted at the knowledge directory.
                path = self.evidence_root.parent / path
            path = path.resolve()
            if not path.is_relative_to(self.evidence_root):
                raise AgentError(
                    "E_PRECONDITION",
                    "Image reference must be inside Evidence",
                    reason="reference_path_outside_evidence",
                    reference_ref=ref,
                )
            paths.append(path)
            break
        if not paths:
            raise AgentError(
                "E_PRECONDITION",
                "Fixed image verification needs its reference PNG",
                reason="reference_png_missing",
                asset_hash=key,
            )
        # A validated asset's crop hashes bind its explicit reference, without
        # selecting a different comparison mode or acquiring a phone resource.
        path = paths[0]
        try:
            reference = prepare_verification_image_reference(asset, path)
        except ImageReferencePreparationError as exc:
            raise AgentError(
                "E_PRECONDITION",
                "Fixed image reference needs preparation",
                reason=exc.reason,
                patch_index=exc.patch_index,
                reference_ref=str(path),
            ) from exc
        diagnostics = {
            "asset_hash": key,
            "reference_ref": str(path),
            "reference_png_sha256": reference.reference_png_sha256,
            "preparation_ms": reference.preparation_ms,
            "cache_hit": False,
        }
        self._entries[key] = {"reference": reference, "diagnostics": diagnostics}
        return diagnostics
