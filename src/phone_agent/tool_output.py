"""Pure output views for archived tool results.

Call ``present_tool_result(tool_name, result, result_ref=None, detail="summary")``
after archiving the original result. The caller owns archival and JSON response
serialization; this module performs no I/O and never mutates or aliases input.
Action, knowledge and structural observation tools have compact views. Observation
views use the reversible ``compact_v1`` encoding, including nested batch views.
Business data and unfamiliar fields survive unchanged; known diagnostic payloads
are folded. References with fragments use JSON Pointers into the archived result.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Literal

from pydantic import TypeAdapter, ValidationError

from phone_agent.common.models import ExpectedChange, Locator, Target, UiElement, UIFile, VerificationSpec
from phone_agent.observation_view import summarize_observation_view

__all__ = ["KNOWLEDGE_OUTPUT_TOOLS", "is_tool_result_reference", "is_ui_trial_result", "present_tool_result"]

KNOWLEDGE_OUTPUT_TOOLS = {"prepare_knowledge_update", "get_trial_state", "record_verification_witness"}

_SUMMARY_TOOLS = {"act", "act_batch", "run_skill"}
_OBSERVATION_TOOLS = {"observe", "get_page_state", "continue_observation"}
_MAPPING_RESULTS = {
    "reused",
    "pid",
    "window_id",
    "canvas_width",
    "canvas_height",
    "screen_width",
    "screen_height",
    "bounds",
    "content_rect",
    "content_bounds",
    "coordinates",
    "point",
    "end",
    "phone_point",
    "window_point",
    "mapped",
    "mapped_point",
    "mapped_end",
    "mapped_coordinates",
    "scale",
    "scale_x",
    "scale_y",
    "offset_x",
    "offset_y",
    "orientation",
    "mapping_signature",
    "transform",
}
_DRIVER_PAYLOADS = {
    "content",
    "raw",
    "raw_result",
    "raw_response",
    "stdout",
    "stderr",
    "stdout_preview",
    "stderr_preview",
    "windows",
    "window_tree",
    "window_state",
    "window_list",
    "apps",
    "active_apps",
    "screenshot",
    "image",
}
_SUCCESS = {"ok", "success", "delivered", "confirmed", "completed", "ready"}


def _pointer(path: tuple[str, ...]) -> str:
    return "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in path)


def _reference(result_ref: str | None, path: tuple[str, ...]) -> str | None:
    return (f"{result_ref}#{_pointer(path)}" if path else result_ref) if result_ref else None


def _failure(value: Any) -> bool:
    """Structured failures keep free-form driver text, including stderr reasons."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"error", "errors", "isError"} and item:
                return True
            if key in {"status", "driver_status", "verification", "effect"}:
                if isinstance(item, str) and item not in _SUCCESS:
                    return True
            if _failure(item):
                return True
    elif isinstance(value, list):
        return any(_failure(item) for item in value)
    return False


# Known diagnostic fields are centralized here. Everything else, including
# unfamiliar fields inside these records, remains inline at its original path.
_PLAN_CONFIG = {"config_hash", "asset_hash", "dump_mode"}
_BINDING_CONFIG = _PLAN_CONFIG | {
    "expected",
    "target",
    "source",
    "spec",
    "asset",
    "allowed_t0",
    "configured_order",
    "execution_order",
    "skipped_layers",
}
_TIMING_INTERNAL = {"schema_version", "clock", "unit", "started_at", "through", "span_count", "spans"}
_STAMP_KEYS = {"epoch", "seq"}


def _without(value: dict, names: set[str]) -> dict:
    return {key: item for key, item in value.items() if key not in names}


def _known_model(value: Any, model) -> bool:
    """Use the existing protocol schema; unfamiliar shapes remain inline."""
    if not isinstance(value, dict):
        return False
    try:
        model.model_validate(value)
    except (ValidationError, ValueError, TypeError):
        return False
    return True


def _plan_view(value: dict) -> dict:
    output = dict(value)
    for key in _PLAN_CONFIG:
        if key in value and (value[key] is None or isinstance(value[key], str)):
            del output[key]
    images = value.get("image_references")
    image_fields = {"asset_hash", "reference_ref", "reference_png_sha256", "preparation_ms", "cache_hit"}
    if isinstance(images, list) and all(
        isinstance(image, dict) and image.keys() <= image_fields for image in images
    ):
        output.pop("image_references", None)
    bindings = value.get("bindings")
    if isinstance(bindings, list):
        # Unknown bindings retain their complete configuration and context.
        if all(
            isinstance(b, dict)
            and not (b.keys() - _BINDING_CONFIG)
            and _known_model(b.get("expected"), ExpectedChange)
            and _known_model(b.get("target"), Target)
            for b in bindings
        ):
            output.pop("bindings", None)
    attempts = value.get("attempts")
    if isinstance(attempts, list):
        output["attempts"] = [
            _without(attempt, {"resource_reads"})
            if isinstance(attempt, dict) and not _failure(attempt)
            else attempt
            for attempt in attempts
        ]
    branches = value.get("branches")
    if isinstance(branches, list):
        output["branches"] = [
            _plan_view(branch) if isinstance(branch, dict) else branch for branch in branches
        ]
    return output


def _input_stamp(value: Any, *, active: bool | None = None) -> bool:
    keys = _STAMP_KEYS if active is None else _STAMP_KEYS | {"input_active", "ready"}
    return (
        isinstance(value, dict)
        and value.keys() == keys
        and isinstance(value["epoch"], str)
        and bool(value["epoch"])
        and type(value["seq"]) is int
        and value["seq"] >= 0
        and (active is None or (value["ready"] is True and value["input_active"] is active))
    )


def _reuse_view(value: dict) -> dict:
    check, submission = value.get("input_check"), value.get("submission")
    if check is not None:
        if not isinstance(check, dict) or check.get("matched") is not True:
            return value
        stamp, current = check.get("input_stamp"), check.get("current")
        if (
            not _input_stamp(stamp)
            or not _input_stamp(current, active=False)
            or any(stamp[key] != current[key] for key in _STAMP_KEYS)
        ):
            return value
    if submission is not None:
        if not isinstance(submission, dict):
            return value
        expected = submission.get("expected_stamp")
        states = [submission.get(key) for key in ("before", "started", "ended")]
        if (
            not _input_stamp(expected)
            or not all(
                _input_stamp(state, active=active) for state, active in zip(states, (False, True, False))
            )
            or any(state["epoch"] != expected["epoch"] for state in states)
            or states[0]["seq"] != expected["seq"]
        ):
            return value
    output = _without(value, {"before_from"})
    if isinstance(check, dict):
        output["input_check"] = _without(check, {"input_stamp", "current", "checked_at", "observation_id"})
    if isinstance(submission, dict):
        remaining = _without(
            submission, {"observation_id", "expected_stamp", "before", "started", "ended", "elapsed_ms"}
        )
        if remaining:
            output["submission"] = remaining
        else:
            output.pop("submission", None)
    return output


def _successful_learning(value: dict) -> dict:
    if value.get("error") or value.get("status") not in {"session_applied", "success", "persisted"}:
        return value
    storage = value.get("storage")
    if (
        not isinstance(storage, dict)
        or storage.get("status") not in _SUCCESS
        or storage.get("audit_status") not in (None, "recorded")
        or storage.get("audit_error")
        or storage.get("memory_written") is False
        or _failure(storage)
    ):
        return value
    output = dict(value)
    output["storage"] = _without(
        storage, {"payload", "path", "content_hash_before", "audit_path", "action_id"}
    )
    return output


def _successful_driver(value: dict) -> dict:
    if value.get("status") not in _SUCCESS or _failure(value):
        return value
    output = _without(value, {"press_duration_control"})
    details = value.get("diagnostics")
    if isinstance(details, dict):
        if details.get("stderr"):
            return value
        remaining = _without(details, _DRIVER_PAYLOADS | {"transport"})
        if remaining:
            output["diagnostics"] = remaining
        else:
            output.pop("diagnostics", None)
    return output


def _success_action(value: dict, result_ref: str, path: tuple[str, ...]) -> dict:
    output = dict(value)
    for key in (
        "resolved",
        "verification_plan",
        "observation_reuse",
        "window_mapping",
        "delivery_diagnostics",
        "timings",
        "learning_update",
        "clipboard_diagnostics",
    ):
        item = value.get(key)
        if not isinstance(item, dict):
            continue
        if key == "resolved":
            output[key] = dict(item)
            for field, model in (("matched_locator", Locator), ("anchor_element", UiElement)):
                if field in item and (item[field] is None or _known_model(item[field], model)):
                    output[key].pop(field)
        elif key == "verification_plan":
            output[key] = _plan_view(item)
        elif key == "observation_reuse":
            output[key] = _reuse_view(item)
        elif key == "window_mapping" and not _failure(item):
            output[key] = _without(item, _MAPPING_RESULTS | {"screenshot_ref", "window_tree"})
        elif key == "delivery_diagnostics":
            output[key] = _successful_driver(item)
        elif key == "timings":
            output[key] = _without(item, _TIMING_INTERNAL)
        elif key == "learning_update":
            output[key] = _successful_learning(item)
        elif key == "clipboard_diagnostics" and item.get("status") == "restored" and not item.get("error"):
            output[key] = _without(
                item, {"itemCount", "typeCount", "changeCount", "writtenChangeCount", "reason"}
            )
    if output != value:
        output.setdefault("diagnostic_ref", _reference(result_ref, path))
    return output


def _action_view(value: Any, result_ref: str | None, path: tuple[str, ...]) -> Any:
    if not isinstance(value, dict):
        return value
    success = (
        value.get("status") == "success"
        and bool(value.get("action_id"))
        and bool(result_ref)
        and not value.get("error")
        and value.get("possibly_delivered") is not True
    )
    if success:
        output = _success_action(value, result_ref, path)
    else:
        # Failure diagnostics remain complete. Only independent timing spans
        # use the existing archived-detail contract.
        output = dict(value)
        for key, item in value.items():
            child = (*path, key)
            if key == "timings" and isinstance(item, dict) and result_ref:
                output[key] = _without(item, {"spans"})
                if "spans" in item:
                    if isinstance(item["spans"], list):
                        output[key].setdefault("span_count", len(item["spans"]))
                    output[key].setdefault(
                        "timing_ref", value.get("timing_ref") or _reference(result_ref, child)
                    )
    if isinstance(value.get("observation_view"), dict):
        output["observation_view"] = summarize_observation_view(
            value["observation_view"], result_ref=_reference(result_ref, (*path, "observation_view"))
        )
    return output


def _is_action(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("action_id"), str)
        and isinstance(value.get("status"), str)
    )


def _execution_view(value: Any, result_ref: str | None, path: tuple[str, ...], kind: str) -> Any:
    if not isinstance(value, dict):
        return value
    if kind == "act" or _is_action(value):
        return _action_view(value, result_ref, path)
    output = dict(value)
    if kind == "act_batch" or "batch_id" in value:
        if isinstance(value.get("results"), list):
            output["results"] = [
                _action_view(action, result_ref, (*path, "results", str(index)))
                for index, action in enumerate(value["results"])
            ]
    elif kind in {"run_skill", "skill_result"}:
        # These are the script execution protocol's explicit receipt positions.
        if kind == "run_skill" and isinstance(value.get("result"), dict):
            output["result"] = _execution_view(value["result"], result_ref, (*path, "result"), "skill_result")
        if isinstance(value.get("steps"), list):
            steps = []
            for index, step in enumerate(value["steps"]):
                step_path = (*path, "steps", str(index))
                if _is_action(step):
                    step = _action_view(step, result_ref, step_path)
                elif isinstance(step, dict) and (
                    _is_action(step.get("result"))
                    or isinstance(step.get("result"), dict)
                    and "batch_id" in step["result"]
                ):
                    step = {
                        **step,
                        "result": _execution_view(
                            step["result"], result_ref, (*step_path, "result"), "run_skill"
                        ),
                    }
                steps.append(step)
            output["steps"] = steps
        if _is_action(value.get("last_action")):
            output["last_action"] = _action_view(value["last_action"], result_ref, (*path, "last_action"))
    if isinstance(value.get("observation_view"), dict):
        output["observation_view"] = summarize_observation_view(
            value["observation_view"], result_ref=_reference(result_ref, (*path, "observation_view"))
        )
    return output


def _observation_result_view(result: dict[str, Any]) -> dict[str, Any]:
    output = dict(result)
    observation_id = output.get("observation_id")
    if isinstance(observation_id, str) and observation_id:
        output.setdefault("observation_ref", {"tool": "get_observation", "observation_id": observation_id})
    return summarize_observation_view(output)


def is_ui_trial_result(result: dict[str, Any]) -> bool:
    """Recognize the top-level UI trial receipt, outside business skill results."""
    return all(
        isinstance(result.get(key), str) and result[key]
        for key in ("trial_id", "session_id", "pending_id", "pending_hash")
    ) and isinstance(result.get("targets"), list)


def is_tool_result_reference(value: Any) -> bool:
    """Check the read API's path shape; the trusted store writer owns persistence.

    No filesystem reads or YAML parsing occur here. Legacy witness and pending
    filenames cannot authorize knowledge projection.
    """
    if not isinstance(value, str) or "#" in value or "\\" in value:
        return False
    parts = value.split("/")
    if (
        len(parts) < 4
        or parts[-4:-2] != ["Evidence", "sessions"]
        or not parts[-2]
        or any(part in {".", ".."} for part in parts)
        or not parts[-1].startswith("tool_result_")
        or not parts[-1].endswith(".yaml")
    ):
        return False
    return True


def _knowledge_targets(value: Any, result_ref: str, path: tuple[str, ...]) -> Any:
    if not isinstance(value, list):
        return value
    output = []
    for index, target in enumerate(value):
        if (
            isinstance(target, dict)
            and target.get("target_type") == "ui"
            and "payload_ref" not in target
            and _known_model(target.get("payload"), UIFile)
        ):
            target = {
                **_without(target, {"payload"}),
                "payload_ref": _reference(result_ref, (*path, str(index), "payload")),
            }
        output.append(target)
    return output


def _planned_changes(result: dict, result_ref: str) -> list[dict]:
    """Show the addressed definitions from the supplied plan, without a baseline read.

    These are candidate values, not an inferred diff or verification conclusion.
    Unknown plan variants remain available verbatim in action_plan and payload_ref.
    """
    targets, plans = result.get("targets"), result.get("action_plan")
    if not isinstance(targets, list) or not isinstance(plans, list):
        return []
    changes = []
    fields = {
        "page_detection": "detection",
        "verification_spec": "verification",
        "page_update": "interruption",
    }
    for plan in plans:
        if not isinstance(plan, dict) or not isinstance(plan.get("kind"), str):
            continue
        for index, target in enumerate(targets):
            if not isinstance(target, dict) or target.get("target_id") != plan.get("target_id"):
                continue
            payload = target.get("payload")
            if target.get("target_type") != "ui" or not _known_model(payload, UIFile):
                continue
            for page_index, page in enumerate(payload["pages"]):
                if page["page_id"] != plan.get("page_id"):
                    continue
                owner, path = page, ("targets", str(index), "payload", "pages", str(page_index))
                if plan.get("element_id") is not None:
                    matches = [
                        (i, e)
                        for i, e in enumerate(page["elements"])
                        if e["element_id"] == plan["element_id"]
                    ]
                    if len(matches) != 1:
                        continue
                    element_index, owner = matches[0]
                    path = (*path, "elements", str(element_index))
                field = fields.get(plan.get("kind"))
                if field is not None:
                    if field not in owner:
                        continue
                    owner, path = owner[field], (*path, field)
                elif plan.get("kind") not in {"page_add", "element_add", "element_update"}:
                    continue
                changes.append(
                    {
                        **{
                            key: plan[key]
                            for key in ("step_id", "target_id", "kind", "page_id", "element_id")
                            if key in plan
                        },
                        "value": owner,
                        "value_ref": _reference(result_ref, path),
                    }
                )
    return changes


def _witness_view(result: dict, result_ref: str) -> dict:
    output = dict(result)
    observation = result.get("observation")
    if isinstance(observation, dict):
        output["observation"] = summarize_observation_view(
            observation, result_ref=_reference(result_ref, ("observation",))
        )
    # Fold only known bindings; unfamiliar binding fields stay visible. Keep
    # plan hashes, method, attempts, sources and failure reasons at their paths.
    for key in ("verification_plan", "confirmed_bindings"):
        value = result.get(key)
        if key == "verification_plan":
            if not isinstance(value, dict):
                continue
            bindings = value.get("bindings")
        else:
            bindings = value
        if isinstance(bindings, list) and bindings and all(_known_witness_binding(b) for b in bindings):
            if key == "verification_plan":
                if "bindings_ref" not in value:
                    output[key] = {
                        **_without(value, {"bindings"}),
                        "bindings_ref": _reference(result_ref, (key, "bindings")),
                    }
            elif "confirmed_bindings_ref" not in result:
                output.pop(key)
                output["confirmed_bindings_ref"] = _reference(result_ref, (key,))
    return output


def _known_witness_binding(binding: Any) -> bool:
    if (
        not isinstance(binding, dict)
        or not binding.keys() <= _BINDING_CONFIG | {"dump_mode"}
        or not _known_model(binding.get("expected"), ExpectedChange)
        or not _known_model(binding.get("target"), Target)
        or binding.get("asset") is not None
    ):
        return False
    for key in _PLAN_CONFIG:
        if key in binding and binding[key] is not None and not isinstance(binding[key], str):
            return False
    if "allowed_t0" in binding and type(binding["allowed_t0"]) is not bool:
        return False
    for key in ("configured_order", "execution_order"):
        if key in binding and not (
            isinstance(binding[key], list) and all(isinstance(tier, str) for tier in binding[key])
        ):
            return False
    if "skipped_layers" in binding and not (
        isinstance(binding["skipped_layers"], list)
        and all(
            isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, str) for v in pair)
            for pair in binding["skipped_layers"]
        )
    ):
        return False
    source = binding.get("source")
    if (
        not isinstance(source, dict)
        or not source.keys() <= {"scope", "app_id", "page_id", "element_id", "path"}
        or not all(value is None or isinstance(value, str) for value in source.values())
    ):
        return False
    try:
        TypeAdapter(VerificationSpec).validate_python(binding.get("spec"))
    except (ValidationError, ValueError, TypeError):
        return False
    return True


def _knowledge_view(tool: str, result: dict, result_ref: str, context: dict | None) -> dict:
    if tool == "record_verification_witness":
        return _witness_view(result, result_ref)
    output = dict(result)
    for key in ("targets", "overlay"):
        if key in result:
            output[key] = _knowledge_targets(result[key], result_ref, (key,))
    if tool == "prepare_knowledge_update" and "changes" not in result:
        updates = (context or {}).get("updates")
        changes = updates if isinstance(updates, list) and updates else _planned_changes(result, result_ref)
        if changes:
            output["changes"] = deepcopy(changes)
    return output


def present_tool_result(
    tool_name: str,
    result: dict[str, Any],
    result_ref: str | None = None,
    detail: Literal["summary", "full"] = "summary",
    *,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a detached JSON-ready view with original business field hierarchy.

    ``result_ref`` points to the original, already archived result. ``summary``
    encodes observation views as ``compact_v1`` with explicit element defaults
    and array bounds. ``full`` and other tools return the complete structure.
    Evidence references survive; a supplied result_ref is attached at the root.
    Invalid detail values raise ValueError before doing any work.
    """
    if detail not in ("summary", "full"):
        raise ValueError("detail must be 'summary' or 'full'")
    output = deepcopy(result)
    if detail == "summary":
        if tool_name in KNOWLEDGE_OUTPUT_TOOLS or tool_name == "run_skill" and is_ui_trial_result(result):
            archive_ref = result_ref or result.get("result_ref")
            if is_tool_result_reference(archive_ref):
                output = _knowledge_view(tool_name, output, archive_ref, context)
        elif tool_name in _SUMMARY_TOOLS:
            archive_ref = result_ref or result.get("result_ref")
            archive_ref = archive_ref if isinstance(archive_ref, str) and archive_ref.strip() else None
            output = _execution_view(output, archive_ref, (), tool_name)
        elif tool_name == "open_app":
            output = _execution_view(output, None, (), "open_app")
        elif tool_name in _OBSERVATION_TOOLS:
            output = _observation_result_view(output)
    if result_ref is not None:
        output["result_ref"] = result_ref
    return output
