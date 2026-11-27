"""Archive original tool returns and share compact presentation across transports."""

from copy import deepcopy
from pathlib import Path

from phone_agent.common.errors import AgentError
from phone_agent.tool_output import (
    KNOWLEDGE_OUTPUT_TOOLS,
    is_tool_result_reference,
    is_ui_trial_result,
    present_tool_result,
)


def archive_tool_result(store, session_id, tool, result, *, detail="summary", context=None):
    if detail not in ("summary", "full"):
        raise ValueError("detail must be 'summary' or 'full'")
    knowledge = tool in KNOWLEDGE_OUTPUT_TOOLS or tool == "run_skill" and is_ui_trial_result(result)
    if tool not in {"act", "act_batch", "run_skill"} and not knowledge:
        return present_tool_result(tool, result, detail=detail)
    if tool == "record_verification_witness":
        if result.get("output_archive_error"):
            return present_tool_result(tool, result, detail="full")
        evidence_ref = result.get("evidence_ref")
        if result.get("status") == "recorded" and is_tool_result_reference(evidence_ref):
            path = Path(evidence_ref)
            sessions = store.root / "Evidence" / "sessions"
            # Runtime persists the full receipt before accepting the witness.
            if path.parent.parent == sessions and path.parent.name == result.get("session_id"):
                return present_tool_result(tool, result, result_ref=evidence_ref, detail=detail)
    if session_id is None:
        if not knowledge:
            raise AgentError("E_SESSION_NOT_STARTED", "No Runtime session owns this result")
        # A storage namespace, not a Runtime session. Offline knowledge output
        # must remain readable without creating adapters or input listeners.
        session_id = "knowledge_output"
    try:
        result_ref = store.write_evidence(session_id, "tool_result", result)
        if knowledge and not is_tool_result_reference(result_ref):
            raise ValueError("Store did not return a tool result reference")
    except (AgentError, OSError, ValueError, TypeError, AttributeError) as exc:
        view = deepcopy(result)
        view["output_archive_error"] = (
            exc.as_dict()
            if isinstance(exc, AgentError)
            else {"error": "E_OUTPUT_ARCHIVE", "message": str(exc)}
        )
        return present_tool_result(tool, view, detail="full")
    # Presentation owns the detached copy. The store has already serialized the
    # original; trust its atomic-write/read contract without parsing it again.
    if not knowledge:
        view = deepcopy(result)
        for key, value in (context or {}).items():
            view.setdefault(key, value)
    if knowledge:
        return present_tool_result(tool, result, result_ref=result_ref, detail=detail, context=context)
    return present_tool_result(tool, view, result_ref=result_ref, detail=detail)
