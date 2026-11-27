"""Pure action contracts shared by model, Application and transport validation."""

from __future__ import annotations

from copy import deepcopy

from pydantic import ValidationError

from phone_agent.common.errors import AgentError


def origin_required_error() -> AgentError:
    return AgentError(
        "E_INVALID_PARAMS",
        "Direct coordinates and explicit gesture end require an origin observation",
        reason="origin_required",
        required_fields=["origin"],
        possibly_delivered=False,
    )


def require_action_origin(request) -> None:
    if (request.target.coordinates is not None or request.end is not None) and request.origin is None:
        raise origin_required_error()


def require_gesture_end(target, action_type, end=None) -> None:
    if action_type in {"scroll", "swipe"} and target.coordinates is not None and end is None:
        raise AgentError(
            "E_INVALID_PARAMS",
            "A gesture with an explicit start requires act with an end and a matching origin",
            reason="gesture_end_required",
            required_fields=["end", "origin"],
            possibly_delivered=False,
        )


def action_validation_error(error: ValidationError) -> AgentError:
    errors = error.errors(include_context=False, include_input=False, include_url=False)
    if any(
        item["loc"][-1:] == ("origin",) and (item["type"] == "missing" or item.get("input") is None)
        for item in error.errors(include_context=False, include_url=False)
    ):
        return origin_required_error()
    return AgentError(
        "E_INVALID_PARAMS",
        "Invalid action parameters",
        reason="invalid_action_request",
        errors=errors,
        possibly_delivered=False,
    )


def validate_action_request(value):
    # Local imports keep the model's shared invariant free of an import cycle.
    from phone_agent.common.models import ActionRequest

    original = value if isinstance(value, ActionRequest) else None
    raw = original.model_dump() if original is not None else value
    try:
        validated = ActionRequest.model_validate(raw)
    except ValidationError as exc:
        raise action_validation_error(exc) from exc
    # Script execution binds an immutable, already valid request by identity.
    # Revalidate copies too, then retain that binding when all values agree.
    return original if original is not None and original == validated else validated


def validate_action_batch(actions):
    from phone_agent.common.models import ActionBatchRequest

    try:
        return ActionBatchRequest.model_validate({"actions": actions})
    except ValidationError as exc:
        raise action_validation_error(exc) from exc


def validate_knowledge_target(target, ui, override) -> None:
    """Validate named knowledge references without consulting the live device."""
    if target.element_id is None:
        return
    details = {
        "app_id": target.app_id,
        "page_id": target.page_id,
        "element_id": target.element_id,
        "possibly_delivered": False,
    }
    if target.page_id is None:
        raise AgentError("E_PAGE_REQUIRED", "Named element actions require page_id", **details)
    page = next((page for page in ui.pages if page.page_id == target.page_id), None)
    if page is None:
        raise AgentError(
            "E_UNKNOWN_PAGE",
            "The requested page is not defined in the effective knowledge",
            available_page_ids=[page.page_id for page in ui.pages],
            **details,
        )
    available = dict.fromkeys(element.element_id for element in page.elements)
    for group in (override.locator_overrides, override.coordinate_overrides):
        available.update(dict.fromkeys(group.get(target.page_id, {})))
    if target.element_id not in available:
        raise AgentError(
            "E_UNKNOWN_ELEMENT",
            "The requested element is not defined in the effective page knowledge",
            available_element_ids=list(available),
            **details,
        )


def summarize_ambiguous_candidates(result, observation, action_type):
    """Project the matcher's ordered candidate set, including legacy error nesting.

    Observation nodes are deliberately never searched: their indices address a
    different set. The caller supplies the final registered matching observation.
    """
    node, layer, visited = result, None, set()
    while isinstance(node, dict) and id(node) not in visited:
        visited.add(id(node))
        layer = node.get("layer") or layer
        candidates = node.get("candidates")
        if isinstance(candidates, list):
            break
        node = candidates if isinstance(candidates, dict) else node.get("details")
    else:
        return None
    if not candidates or any(not isinstance(item, dict) for item in candidates):
        return None
    return {
        "layer": layer,
        "count": len(candidates),
        "origin": {
            "observation_id": observation.observation_id,
            "device_generation": observation.device_generation,
            "action_type": action_type,
        },
        "candidates": [
            {
                "index": index,
                "label": item.get("text") or item.get("content_desc") or item.get("resource_id") or "",
                "bounds": deepcopy(item.get("bounds")),
                "source": item.get("source") or layer,
                **{
                    key: item[key]
                    for key in ("clickable", "enabled", "visible", "checkable", "checked", "selected")
                    if key in item
                },
            }
            for index, item in enumerate(candidates)
        ],
    }


def compact_candidate_errors(value, result_ref, path=()):
    """Reference archived nested matcher errors once a shallow summary is present."""
    if isinstance(value, list):
        return [compact_candidate_errors(item, result_ref, (*path, str(i))) for i, item in enumerate(value)]
    if not isinstance(value, dict):
        return value
    output = {key: compact_candidate_errors(item, result_ref, (*path, key)) for key, item in value.items()}
    if (
        result_ref
        and value.get("error") == "E_AMBIGUOUS_TARGET"
        and isinstance(value.get("candidate_summary"), dict)
        and isinstance(value.get("details"), dict)
        and "candidates" in value["details"]
    ):
        details = {key: item for key, item in output["details"].items() if key != "candidates"}
        pointer = "/" + "/".join(
            part.replace("~", "~0").replace("/", "~1") for part in (*path, "details", "candidates")
        )
        output["details"] = {**details, "candidates_ref": result_ref + "#" + pointer}
    return output
