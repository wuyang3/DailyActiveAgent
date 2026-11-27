"""Delivered actions with inconclusive postconditions return control to the Agent."""

from copy import deepcopy

import pytest
from test_input_observation_reuse import Monitor
from test_runtime_learning import APP, request
from test_runtime_learning import make_runtime as make_runtime

from phone_agent.common.errors import AgentError
from phone_agent.common.models import AppOverride


@pytest.mark.parametrize("verification", ["suspected_noop", "unverifiable"])
async def test_unconfirmed_after_keeps_session_for_observation_and_new_action(
    make_runtime, monkeypatch, verification
):
    h = make_runtime()
    runtime = h.runtime
    monitor = runtime.input_monitor = Monitor()
    runtime.session.device_config.overrides[APP] = AppOverride(default_locator_policy=["T0", "T4"])
    ui = runtime._ui(APP)
    page = ui.pages[0]
    runtime.session.ui_cache[APP] = ui.model_copy(
        update={
            "pages": [
                page.model_copy(
                    update={
                        "elements": [
                            element.model_copy(update={"coordinate_learning": "fixed"})
                            for element in page.elements
                        ]
                    }
                )
            ]
        }
    )
    h.observer.effect = False
    elements = h.observer.scene_elements
    if verification == "unverifiable":
        monkeypatch.setattr(h.observer, "scene_elements", lambda: [] if h.observer.completed else elements())
    session = runtime.session
    generation = session.generation
    adjustments = deepcopy(session.effective_adjustments)
    learning_counts = dict(runtime.learning.counts)
    memory = {path: path.read_bytes() for path in h.store.root.glob("Memory/**/*.yaml")}

    result = await runtime.act(request())

    assert result["delivery_diagnostics"]["status"] == "delivered"
    assert result["status"] == "needs_agent_action", result
    assert result["verification"] == verification
    assert result["reason"] == (
        "postcondition_mismatch" if verification == "suspected_noop" else "verification_inconclusive"
    )
    assert "interruption" not in result and "field_mismatch" not in result
    assert len(h.driver.calls) == 1
    assert runtime.session is session and session.generation == generation
    assert session.control_state == "agent_active"
    assert runtime.input_monitor is monitor and monitor.state["ready"]
    assert monitor.state == {"epoch": "test", "seq": 2, "ready": True, "input_active": False}
    assert runtime._last_verified_after is None
    assert runtime.learning.counts == learning_counts
    assert session.effective_adjustments == adjustments
    assert {path: path.read_bytes() for path in h.store.root.glob("Memory/**/*.yaml")} == memory
    assert "learning_update" not in result
    record = session.actions[result["action_id"]]
    after = session.observations[result["observations"]["after"]]
    assert record["after"] == after.model_dump(mode="json")
    assert after.device_generation == generation

    # The Agent reads the actual scene before explicitly submitting a new action.
    observed = await runtime.observe(APP)
    assert observed.observation_id in session.observations
    assert len(h.driver.calls) == 1
    h.observer.reset_view()
    h.observer.effect = True
    monkeypatch.setattr(h.observer, "scene_elements", elements)
    monitor.state["seq"] += 2  # The fixture scene was changed outside Runtime.
    following = await runtime.act(request())
    assert following["status"] == "success", following
    assert following["action_id"] != result["action_id"]
    assert len(h.driver.calls) == 2
    assert runtime.session is session and session.generation == generation
    assert {result["action_id"], following["action_id"]} <= session.actions.keys()


@pytest.mark.parametrize("verification", ["suspected_noop", "unverifiable"])
async def test_batch_ends_on_ordinary_unconfirmed_result_without_stopping_session(
    make_runtime, monkeypatch, verification
):
    h = make_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    generation = h.runtime.session.generation
    h.observer.effect = False
    if verification == "unverifiable":
        elements = h.observer.scene_elements
        monkeypatch.setattr(h.observer, "scene_elements", lambda: [] if h.observer.completed else elements())
    result = await h.runtime.act_batch([request(), request()])
    assert result["status"] == "needs_agent_action", result
    assert result["stopped_index"] == 0
    assert result["counts"] == {"requested": 2, "executed": 1, "succeeded": 0}
    assert result["results"][0]["verification"] == verification
    assert len(h.driver.calls) == 1
    assert h.runtime.session.generation == generation
    assert h.runtime.session.control_state == "agent_active"
    assert monitor.state["ready"] and not monitor.state["input_active"]


@pytest.mark.parametrize("phase", ["uncertain_delivery", "verification_agent_error", "verification_error"])
async def test_delivery_uncertainty_and_verification_exceptions_still_stop_session(
    make_runtime, monkeypatch, phase
):
    h = make_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    generation = h.runtime.session.generation
    if phase == "uncertain_delivery":

        def fail_delivery(*args, **kwargs):
            raise AgentError("E_DRIVER_TIMEOUT", "Delivery result unavailable", possibly_delivered=True)

        monkeypatch.setattr(h.driver, "deliver", fail_delivery)
    else:

        async def fail_verification(*args, **kwargs):
            if phase == "verification_agent_error":
                raise AgentError("E_DEVICE_DISCONNECTED", "Device disconnected after delivery")
            raise RuntimeError("Unexpected verification failure")

        monkeypatch.setattr(h.runtime.verification, "observe", fail_verification)

    result = await h.runtime.act(request())
    assert result["status"] == "needs_takeover", result
    assert h.runtime.session.control_state == "needs_takeover"
    assert h.runtime.session.generation > generation
    assert not monitor.state["ready"]
    deliveries = len(h.driver.calls)
    blocked = await h.runtime.act(request())
    assert blocked["error"] == "E_TASK_STOPPED"
    assert len(h.driver.calls) == deliveries


async def test_user_stop_after_handoff_still_invalidates_session(make_runtime):
    h = make_runtime()
    monitor = h.runtime.input_monitor = Monitor()
    h.observer.effect = False
    result = await h.runtime.act(request())
    assert result["status"] == "needs_agent_action"
    generation = h.runtime.session.generation
    await h.runtime.stop()
    assert h.runtime.session.generation > generation
    assert not monitor.state["ready"]
    blocked = await h.runtime.act(request())
    assert blocked["error"] == "E_TASK_STOPPED"
    assert len(h.driver.calls) == 1
