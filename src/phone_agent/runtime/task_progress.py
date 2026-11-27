"""Append-only Agent task notes and registered Runtime facts, without device I/O.

These records are historical context. Reading them neither creates a session nor
qualifies an old observation/origin for use in a new session. Agent state remains
an assertion even when it contains keys such as ``verification`` or ``confirmed``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue, ValidationError

from phone_agent.common.errors import AgentError
from phone_agent.common.models import Observation
from phone_agent.knowledge.evidence import evidence_yaml_load
from phone_agent.knowledge.files import identifier, read_bytes, relative_parts, within
from phone_agent.knowledge.store import KnowledgeStore
from phone_agent.runtime.session import Session

_Identifier = Annotated[str, AfterValidator(identifier)]


class _Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class _ObservationFact(_Schema):
    observation_id: _Identifier
    device_generation: int = Field(ge=1)
    captured_at: float
    app_package: str | None
    page_id: str | None
    screenshot_ref: str | None
    xml_ref: str | None


class _ActionFact(_Schema):
    action_id: _Identifier
    action_type: str
    session_generation: int | None
    status: str
    verification: str
    verification_scope: str | None
    delivery_status: str | None
    possibly_delivered: bool | None
    error: str | None
    observations: dict[Literal["before", "after"], _Identifier | None]


class _RuntimeFacts(_Schema):
    control_state: str
    observations: list[_ObservationFact]
    actions: list[_ActionFact]


class _TaskProgress(_Schema):
    schema_version: Literal["1.0"]
    task_id: _Identifier
    session_id: _Identifier
    device_id: _Identifier
    generation: int = Field(ge=1)
    agent_state: dict[str, JsonValue]
    runtime_facts: _RuntimeFacts
    previous_ref: str | None


def _validated(payload) -> dict:
    try:
        record = _TaskProgress.model_validate(payload).model_dump(mode="json")
    except ValidationError as exc:
        raise AgentError("E_SCHEMA_MISMATCH", "Invalid task progress record", reason=str(exc)) from exc
    for kind in ("observations", "actions"):
        id_key = "observation_id" if kind == "observations" else "action_id"
        ids = [item[id_key] for item in record["runtime_facts"][kind]]
        if len(ids) != len(set(ids)):
            raise AgentError("E_SCHEMA_MISMATCH", "Duplicate task progress fact IDs", kind=kind)
    return record


def _progress_path(store: KnowledgeStore, evidence_ref: str) -> Path:
    if not isinstance(evidence_ref, str):
        raise AgentError("E_INVALID_PATH", "Expected a task progress Evidence reference")
    relative = evidence_ref
    if Path(evidence_ref).is_absolute():
        prefix = str(store.root).rstrip("/") + "/"
        if not evidence_ref.startswith(prefix):
            raise AgentError("E_INVALID_PATH", "Task progress reference escapes the knowledge root")
        relative = evidence_ref[len(prefix) :]
    parts = relative_parts(relative)
    if (
        len(parts) != 4
        or parts[:2] != ("Evidence", "sessions")
        or not parts[3].startswith("task_progress_")
        or not parts[3].endswith(".yaml")
        or parts[3] == "task_progress_.yaml"
    ):
        raise AgentError("E_INVALID_PATH", "Expected Evidence/sessions/<session>/task_progress_*.yaml")
    return within(store.root, *parts)


def _load_record(store: KnowledgeStore, evidence_ref: str) -> tuple[Path, dict]:
    path = _progress_path(store, evidence_ref)
    try:
        content = read_bytes(store.root, path)
    except OSError as exc:
        raise AgentError("E_STORAGE_IO", "Cannot read task progress Evidence", reason=str(exc)) from exc
    if content is None:
        raise AgentError("E_FILE_NOT_FOUND", "Task progress Evidence is missing", evidence_ref=str(path))
    record = _validated(evidence_yaml_load(content))
    if record["session_id"] != path.parent.name:
        raise AgentError("E_EVIDENCE_BINDING", "Task progress session differs from its Evidence path")
    if record["previous_ref"] is not None:
        record["previous_ref"] = str(_progress_path(store, record["previous_ref"]))
    return path, record


def _check_previous(record: dict, previous: dict) -> None:
    if any(record[key] != previous[key] for key in ("task_id", "device_id")):
        raise AgentError(
            "E_EVIDENCE_BINDING", "Previous task progress must have the same task_id and device_id"
        )


def read_task_progress(store: KnowledgeStore, evidence_ref: str) -> dict:
    """Read a record and check its direct predecessor; requires no live Runtime.

    References may be absolute store paths or relative to ``store.root``. The
    returned ``previous_ref`` can be read explicitly to follow the history.
    Path/type/schema errors raise AgentError, as do missing records and I/O errors.
    """
    path, record = _load_record(store, evidence_ref)
    if record["previous_ref"] is not None:
        previous_path, previous = _load_record(store, record["previous_ref"])
        if path == previous_path:
            raise AgentError("E_EVIDENCE_BINDING", "Task progress cannot reference itself")
        _check_previous(record, previous)
    return {"status": "success", "evidence_ref": str(path), **record}


def _reference_ids(values: list[str] | None, kind: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise AgentError("E_SCHEMA_MISMATCH", "Task progress references must be lists", kind=kind)
    ids = [identifier(value) for value in values]
    if len(ids) != len(set(ids)):
        raise AgentError("E_SCHEMA_MISMATCH", "Duplicate task progress reference IDs", kind=kind)
    return ids


def _observation_fact(session: Session, observation_id: str) -> dict:
    observation = session.observations.get(observation_id)
    if observation is None:
        raise AgentError(
            "E_OBSERVATION_NOT_FOUND",
            "Observation is absent from the current session",
            observation_id=observation_id,
            session_id=session.session_id,
        )
    if (
        not isinstance(observation, Observation)
        or observation.observation_id != observation_id
        or observation.diagnostics.get("device_id", session.device_id) != session.device_id
    ):
        raise AgentError("E_EVIDENCE_BINDING", "Observation registration differs from its ID/device")
    return observation.model_dump(mode="json", include=set(_ObservationFact.model_fields))


def _action_fact(session: Session, action_id: str) -> dict:
    action = session.actions.get(action_id)
    if action is None:
        raise AgentError(
            "E_ACTION_NOT_FOUND",
            "Action is absent from the current session",
            action_id=action_id,
            session_id=session.session_id,
        )
    if (
        not isinstance(action, dict)
        or not isinstance(action.get("request"), dict)
        or not isinstance(action.get("result"), dict)
    ):
        raise AgentError("E_SCHEMA_MISMATCH", "Invalid registered Runtime action", action_id=action_id)
    request, result = action["request"], action["result"]
    if result.get("action_id") != action_id or request.get("session_id") not in (None, session.session_id):
        raise AgentError("E_EVIDENCE_BINDING", "Action registration differs from its ID/session")
    delivery = result.get("delivery_diagnostics", {})
    details = result.get("details", {})
    if not isinstance(delivery, dict) or not isinstance(details, dict):
        raise AgentError("E_SCHEMA_MISMATCH", "Invalid Runtime action delivery diagnostics")
    return {
        "action_id": action_id,
        "action_type": request.get("action_type"),
        "session_generation": request.get("session_generation"),
        "status": result.get("status"),
        "verification": result.get("verification"),
        "verification_scope": result.get("verification_scope"),
        "delivery_status": delivery.get("status"),
        "possibly_delivered": result.get("possibly_delivered", details.get("possibly_delivered")),
        "error": result.get("error"),
        "observations": result.get("observations", {}),
    }


def record_task_progress(
    store: KnowledgeStore,
    session: Session,
    task_id: str,
    state: dict,
    *,
    observation_ids: list[str] | None = None,
    action_ids: list[str] | None = None,
    previous_ref: str | None = None,
) -> dict:
    """Append a detached snapshot using only current-session registered IDs.

    Stopped sessions and their earlier generations remain valid for archival.
    Agent state accepts a JSON object, including arbitrary nested Agent assertions.
    Missing delivery information stays null; no verification/delivery is inferred.
    The session's registrations, control state and Memory are left untouched.
    """
    task_id = identifier(task_id)
    observation_ids = _reference_ids(observation_ids, "observations")
    action_ids = _reference_ids(action_ids, "actions")
    record = _validated(
        {
            "schema_version": "1.0",
            "task_id": task_id,
            "session_id": session.session_id,
            "device_id": session.device_id,
            "generation": session.generation,
            "agent_state": state,
            "runtime_facts": {
                "control_state": session.control_state,
                "observations": [_observation_fact(session, item) for item in observation_ids],
                "actions": [_action_fact(session, item) for item in action_ids],
            },
            "previous_ref": previous_ref,
        }
    )
    if previous_ref is not None:
        previous = read_task_progress(store, previous_ref)
        _check_previous(record, previous)
        record["previous_ref"] = previous["evidence_ref"]
    try:
        evidence_ref = store.write_evidence(session.session_id, "task_progress", record)
    except OSError as exc:
        raise AgentError("E_STORAGE_IO", "Cannot write task progress Evidence", reason=str(exc)) from exc
    return {"status": "success", "evidence_ref": evidence_ref, **record}
