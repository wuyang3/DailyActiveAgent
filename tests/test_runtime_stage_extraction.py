"""Keep partial action evidence when a later verification poll fails."""

from test_runtime_learning import make_runtime as make_runtime
from test_runtime_learning import request

from phone_agent.common.errors import AgentError


async def test_later_verification_failure_keeps_first_observation(make_runtime, monkeypatch):
    h = make_runtime()
    observe = h.runtime.verification.observe
    acquired = []
    inside = False

    async def fail_after_first(*args, **kwargs):
        nonlocal inside
        if inside or not h.driver.calls:
            return await observe(*args, **kwargs)
        if acquired:
            raise AgentError("E_TEST_OBSERVATION", "Later read failed")
        inside = True
        try:
            after, _ = await observe(*args, **kwargs)
        finally:
            inside = False
        acquired.append(after)
        return after, "unverifiable"

    monkeypatch.setattr(h.runtime.verification, "observe", fail_after_first)
    result = await h.runtime.act(
        request(expected_change={"type": "text_present", "value": "搜索已完成", "timeout_ms": 1000})
    )
    assert result["status"] == "needs_takeover", result
    assert result["error"] == "E_TEST_OBSERVATION"
    assert h.runtime.session.control_state != "agent_active"
    assert "learning_update" not in result
    record = h.runtime.session.actions[result["action_id"]]
    assert record["after"] == acquired[0].model_dump(mode="json")
    assert record["verification_observations"] == [record["after"]]
