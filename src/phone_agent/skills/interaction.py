"""Small business-flow helpers; every interaction remains a Runtime action."""

from __future__ import annotations

from phone_agent.common.errors import AgentError
from phone_agent.common.models import ExpectedChange, Observation, Target


async def dismiss_popup_once(
    runtime,
    current: Observation,
    *,
    target: Target | dict,
    expected_change: ExpectedChange | dict,
    step_id: str,
    attempted: set[str],
) -> dict:
    """Close one known blocking popup using its existing observation and knowledge.

    The caller owns ``attempted`` for its business invocation and gives each
    popup encounter a stable step ID. No detection scan, retry, or extra result
    capture is added here. Runtime prepares the fixed verification method and
    enforces its usual locating, freshness, mapping and delivery contracts.
    """
    target = Target.model_validate(target)
    expected = ExpectedChange.model_validate(expected_change)
    if not step_id.strip():
        raise AgentError("E_POPUP_STEP", "Popup dismissal requires a stable step_id")
    if not current.page_id or target.page_id != current.page_id:
        raise AgentError("E_POPUP_CONTEXT", "Popup target must address the observed popup page")
    if not target.element_id or target.coordinates is not None or target.index is not None:
        raise AgentError("E_POPUP_TARGET", "Popup close requires a unique named semantic target")
    ui = runtime._ui(target.app_id)
    if not ui.app_package or current.app_package != ui.app_package:
        raise AgentError("E_POPUP_CONTEXT", "Popup observation belongs to a different application")
    stored = runtime.session.observations.get(current.observation_id)
    if (
        stored is None
        or stored.model_dump() != current.model_dump()
        or current.device_generation != runtime.session.generation
    ):
        raise AgentError("E_STALE_OBSERVATION", "Popup observation is outside the current session")
    if expected.type == "page_id":
        if not expected.value or expected.value == current.page_id:
            raise AgentError("E_POPUP_POSTCONDITION", "Popup close must identify the restored page")
    elif expected.type == "element_absent":
        marker = expected.target
        if (
            marker is None
            or not marker.element_id
            or marker.coordinates is not None
            or marker.index is not None
            or marker.app_id != target.app_id
            or marker.page_id != current.page_id
            or marker.element_id == target.element_id
        ):
            raise AgentError(
                "E_POPUP_POSTCONDITION", "Popup close requires an explicit popup marker disappearance"
            )
    else:
        raise AgentError(
            "E_POPUP_POSTCONDITION", "Popup close requires restored-page or popup-marker verification"
        )
    if step_id in attempted:
        return {
            "status": "needs_agent_execution",
            "reason": "popup_already_attempted",
            "step_id": step_id,
            "observation_id": current.observation_id,
        }
    attempted.add(step_id)
    return await runtime.act(
        {
            "action_type": "tap",
            "target": target.model_dump(mode="json", exclude_none=True),
            "expected_change": expected.model_dump(mode="json", exclude_none=True),
            "step_id": step_id,
        }
    )
