"""Markdown frontmatter schemas and contained Skill references."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError, model_validator

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Model

from .files import relative_parts, within, yaml_bytes, yaml_load


def contract_hash(value: Any) -> str:
    """Stable JSON identity shared by the typed binding and Runtime receipts."""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


class ScriptExecutionBinding(Model):
    params_schema: dict[str, Any]
    params_schema_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_manifest: dict[str, Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(min_length=1)
    code_identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def consistent(self):
        if contract_hash(self.params_schema) != self.params_schema_hash:
            raise ValueError("Script parameter schema hash differs")
        return self


class BuiltinSkillBinding(Model):
    runner: Literal["buy_meituan_takeout"]
    scopes: list[Literal["preview", "submit"]] = Field(min_length=1)
    phases: list[str] = Field(min_length=1)
    free_coupon_branches: list[Literal["new_claim", "already_claimed", "received_popup"]] = Field(
        default_factory=list
    )
    params_schema: dict[str, Any]
    params_schema_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_manifest: dict[str, str] = Field(min_length=1)
    code_identity: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def consistent(self):
        if len(set(self.scopes)) != len(self.scopes) or len(set(self.phases)) != len(self.phases):
            raise ValueError("Builtin scopes and phases must be distinct")
        if "submit" in self.scopes and "preview" not in self.scopes:
            raise ValueError("Submit publication requires separate preview coverage")
        if any(not phase.strip() or phase != phase.strip() for phase in self.phases):
            raise ValueError("Builtin phases must be nonempty names")
        if len(set(self.free_coupon_branches)) != len(self.free_coupon_branches):
            raise ValueError("Free coupon branches must be distinct")
        if ("claim_free_coupons" in self.phases) != bool(self.free_coupon_branches):
            raise ValueError("Free coupon phase requires explicit branch declarations")
        if contract_hash(self.params_schema) != self.params_schema_hash:
            raise ValueError("Builtin parameter schema hash differs")
        if any(
            len(value) != 64 or any(c not in "0123456789abcdef" for c in value)
            for value in self.source_manifest.values()
        ):
            raise ValueError("Source manifest requires SHA256 digests")
        return self


class SkillMetadata(Model):
    name: str = Field(min_length=1)
    description: str = ""
    args: dict[str, Any] = Field(default_factory=dict)
    references: list[str] = Field(default_factory=list)
    script: str | None = None
    builtin: BuiltinSkillBinding | None = None
    execution: ScriptExecutionBinding | None = None

    @model_validator(mode="after")
    def execution_binding(self):
        if self.execution is not None:
            if self.builtin is not None:
                raise ValueError("Script execution and builtin bindings are mutually exclusive")
            if self.script is None or not self.script.strip():
                raise ValueError("Script execution requires a nonempty script")
            if self.args:
                raise ValueError("Script parameters are defined by params_schema exclusively")
        if self.builtin is not None and (self.script is not None or self.name != self.builtin.runner):
            raise ValueError("Builtin execution requires its allowlisted Skill name and excludes script")
        if self.builtin is not None and self.args:
            raise ValueError("Builtin parameters are defined by params_schema exclusively")
        return self


class KnowledgeMetadata(Model):
    app_id: str
    app_package: str | None = None
    knowledge_type: Literal["business_rule", "game_mechanic", "popup_meaning", "general"] = "general"
    app_version_constraint: str | None = None


def parse_markdown(payload: Any) -> tuple[dict, str]:
    if isinstance(payload, str):
        lines = payload.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            raise AgentError("E_SCHEMA_MISMATCH", "Markdown requires YAML frontmatter")
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is None:
            raise AgentError("E_SCHEMA_MISMATCH", "Unclosed Markdown frontmatter")
        metadata = yaml_load("".join(lines[1:end]))
        body = "".join(lines[end + 1 :])
    elif isinstance(payload, dict):
        data = dict(payload)
        body = data.pop("body", "")
        if "frontmatter" in data:
            metadata = data.pop("frontmatter")
            if data:
                raise AgentError("E_SCHEMA_MISMATCH", "Unexpected fields outside frontmatter")
        else:
            metadata = data
    else:
        raise AgentError("E_SCHEMA_MISMATCH", "Expected Markdown or a frontmatter/body mapping")
    if not isinstance(metadata, dict) or not isinstance(body, str):
        raise AgentError("E_SCHEMA_MISMATCH", "Frontmatter must be a mapping and body must be text")
    return metadata, body


def validate_markdown(root: Path, target_type: str, target_id: str, payload: Any) -> tuple[dict, bytes]:
    metadata, body = parse_markdown(payload)
    schema = SkillMetadata if target_type == "skill" else KnowledgeMetadata
    try:
        model = schema.model_validate(metadata)
    except ValidationError as exc:
        raise AgentError("E_SCHEMA_MISMATCH", "Invalid Markdown frontmatter", reason=str(exc)) from exc
    data = model.model_dump(mode="json")
    if target_type == "skill":
        # Preserve canonical bytes of existing script/manual and legacy builtin Skills.
        for field in ("builtin", "execution"):
            if data[field] is None:
                data.pop(field)
    identity = data["name" if target_type == "skill" else "app_id"]
    if identity != target_id:
        raise AgentError("E_SEMANTIC_VIOLATION", "Frontmatter identity differs from target identifier")
    if target_type == "skill":
        skill_dir = within(root, "Memory", "skills", target_id)
        if data["script"] is not None:
            script = relative_parts(data["script"])
            if len(script) < 2 or script[0] != "scripts" or not script[-1].endswith(".py"):
                raise AgentError("E_INVALID_PATH", "Skill script must be a Python file under scripts/")
            within(root, str(skill_dir.relative_to(root)), *script)
        for reference in data["references"]:
            parts = relative_parts(reference)
            if len(parts) != 3 or parts[0] != "apps" or parts[2] not in {"ui.yaml", "knowledge.md"}:
                raise AgentError(
                    "E_INVALID_PATH", "Skill references must address apps/<app_id>/ui.yaml or knowledge.md"
                )
            within(root, "Memory", *parts)
    canonical = {"frontmatter": data, "body": body}
    content = b"---\n" + yaml_bytes(data) + b"---\n" + body.encode("utf-8")
    return canonical, content
