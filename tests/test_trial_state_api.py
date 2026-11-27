"""Trial previews use Runtime's public read API and retain final commit checks."""

from collections import Counter
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml
from test_local_knowledge_tools import APP, DEVICE, PAGE, SKILL, STEP, all_bytes, pending
from test_local_knowledge_tools import app as app

from phone_agent.runtime import verification_learning
from phone_agent.runtime.verification_learning import _action_hash


def test_application_forwards_trial_state_through_public_runtime_api(app):
    class PublicRuntime:
        __slots__ = ("get_trial_state",)

    runtime = PublicRuntime()
    expected = {"trial_id": "public_trial", "ready_to_finalize": False, "targets": []}
    runtime.get_trial_state = Mock(return_value=expected)
    app._runtime = runtime

    assert app.get_trial_state("public_trial") is expected
    runtime.get_trial_state.assert_called_once_with("public_trial")
    app.runtime.assert_not_called()


@pytest.mark.parametrize("entry", ["application", "runtime"])
@pytest.mark.parametrize("missing", ["none", "trial", "all"])
def test_trial_preview_preserves_session_context_and_storage(app, monkeypatch, entry, missing):
    _, trial = pending(app)
    runtime = app._runtime
    if missing == "trial":
        runtime._verification_learning_contexts.pop(trial["trial_id"])
    elif missing == "all":
        del runtime._verification_learning_contexts

    class NoDeviceReads:
        def __getattr__(self, name):
            pytest.fail(f"Trial preview attempted device access: {name}")

    runtime.observer = runtime.driver = runtime.cascade = runtime.input_monitor = NoDeviceReads()
    for name in ("_verification_context", "_ui", "finalize_trial", "_activate_verification_target"):
        monkeypatch.setattr(runtime, name, Mock(side_effect=AssertionError(f"Preview called {name}")))
    before = all_bytes(app.store.root)
    session_before = deepcopy(runtime.session)
    contexts_before = deepcopy(getattr(runtime, "_verification_learning_contexts", None))
    snapshot_before = runtime.trials.snapshot(trial["trial_id"])
    reader = app if entry == "application" else runtime

    result = reader.get_trial_state(trial["trial_id"])

    assert result == app.get_trial_state(trial["trial_id"])
    assert result["session_generation"] == runtime.session.generation
    assert result["control_state"] == runtime.session.control_state
    assert result["dependencies"] == {"ui_update": []}
    assert result["ready_to_finalize"] is False
    assert result["targets"][0]["verification_reason"] == (
        "independent_verification_witness_missing" if missing == "none" else "verification_context_missing"
    )
    assert runtime.session == session_before
    assert getattr(runtime, "_verification_learning_contexts", None) == contexts_before
    assert hasattr(runtime, "_verification_learning_contexts") == (missing != "all")
    assert runtime.trials.snapshot(trial["trial_id"]) == snapshot_before
    assert all_bytes(app.store.root) == before
    result["targets"][0]["required_steps"].append("untrusted_change")
    result["missing_witnesses"].clear()
    assert runtime.trials.snapshot(trial["trial_id"]) == snapshot_before
    assert getattr(runtime, "_verification_learning_contexts", None) == contexts_before
    app.runtime.assert_not_called()


def ready_trial(app, *, two_targets=False):
    if two_targets:
        ui = app.store.query_knowledge("ui", APP)
        device = app.store.query_knowledge("device", DEVICE)
        ui["payload"]["pages"][0]["verification"] = {"method": "page_policy", "params": {}}
        created = app.store.create_pending(
            {
                "skill_id": SKILL,
                "app_id": APP,
                "device_id": DEVICE,
                "base_hashes": {"ui": ui["content_hash"], "device": device["content_hash"]},
                "targets": [
                    {
                        "target_id": "ui_update",
                        "target_type": "ui",
                        "app_id": APP,
                        "payload": ui["payload"],
                        "verification_requirements": {"required_steps": [STEP]},
                    },
                    {
                        "target_id": "device_update",
                        "target_type": "device",
                        "device_id": DEVICE,
                        "payload": {
                            "device_id": DEVICE,
                            "overrides": {APP: {"page_t0_dump_mode": {PAGE: "normal"}}},
                        },
                        "dependencies": ["ui_update"],
                        "verification_requirements": {"required_steps": [STEP]},
                    },
                ],
            }
        )
        trial = app._runtime.start_trial(SKILL, created["pending_id"])
    else:
        _, trial = pending(app)
    runtime = app._runtime
    observation = runtime.session.observations["source"].model_dump(mode="json")
    record = {
        "request": {
            "trial_id": trial["trial_id"],
            "step_id": STEP,
            "target": {"app_id": APP, "page_id": PAGE},
            "expected_change": {"type": "page_id", "value": PAGE},
        },
        "result": {"status": "success", "verification": "confirmed", "observations": {"after": "source"}},
        "before": observation,
        "after": observation,
    }
    runtime.session.actions["verified_action"] = record
    targets = [target["target_id"] for target in trial["targets"]]
    runtime.trials.note_action(
        trial["trial_id"], STEP, "verified_action", targets, "confirmed", ["source"], True
    )
    covered_units = {"ui_update": [["ui", APP, PAGE, None]]}
    if two_targets:
        covered_units["device_update"] = [["mode", APP, PAGE]]
    runtime._verification_learning_contexts[trial["trial_id"]]["witnesses"]["verified_action"] = [
        {
            "verification": "confirmed",
            "pending_hash": trial["pending_hash"],
            "action_hash": _action_hash(record),
            "original_after": "source",
            "method": "T0",
            "covered_units": covered_units,
            "observation": observation,
        }
    ]
    return trial


def test_two_target_preview_reads_and_reviews_once_per_query(app, monkeypatch):
    trial = ready_trial(app, two_targets=True)
    runtime = app._runtime
    context = runtime._verification_learning_contexts[trial["trial_id"]]
    # Two independent methods for the same action still need only one action hash.
    second = deepcopy(context["witnesses"]["verified_action"][0])
    second["method"] = "T1"
    for node in second["observation"]["elements"]:
        node["source"] = "T1"
    context["witnesses"]["verified_action"].append(second)
    paths = [
        Path(app.store.load_pending(trial["pending_id"])["path"]),
        Path(app.store.query_knowledge("ui", APP)["path"]),
        Path(app.store.query_knowledge("device", DEVICE)["path"]),
    ]
    disk_before = all_bytes(app.store.root)
    session_before, context_before = deepcopy(runtime.session), deepcopy(context)
    reads = Counter()
    read_bytes = Path.read_bytes

    def counted_read(path):
        reads[path] += 1
        return read_bytes(path)

    spies = []
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", counted_read)
        for owner, name in (
            (app.store, "load_pending"),
            (app.store, "query_knowledge"),
            (runtime.trials, "snapshot"),
            (verification_learning, "_action_hash"),
            (runtime, "_verification_valid_witnesses"),
            (runtime, "_verification_units"),
            (yaml, "safe_load"),
        ):
            spy = Mock(wraps=getattr(owner, name))
            patch.setattr(owner, name, spy)
            spies.append(spy)
        for _ in range(2):
            state = runtime.get_trial_state(trial["trial_id"])
            assert state["ready_to_finalize"], state
            assert len(state["covered_units"]) == 2 and state["uncovered_units"] == []
            assert [spy.call_count for spy in spies] == [1, 2, 1, 1, 1, 2, 3]
            assert reads == Counter({path: 1 for path in paths})
            for spy in spies:
                spy.reset_mock()
            reads.clear()
    assert all_bytes(app.store.root) == disk_before
    assert runtime.session == session_before
    assert context == context_before


@pytest.mark.parametrize("change", ["file", "action", "witness", "coverage"])
def test_two_target_preview_reloads_changes_between_queries(app, change):
    trial = ready_trial(app, two_targets=True)
    runtime = app._runtime
    first = runtime.get_trial_state(trial["trial_id"])
    assert first["ready_to_finalize"], first
    if change == "file":
        path = Path(app.store.query_knowledge("device", DEVICE)["path"])
        path.write_bytes(path.read_bytes() + b"\n# externally changed\n")
    elif change == "action":
        runtime.session.actions["verified_action"]["result"]["resolved"] = {"coordinates": [1, 1]}
    elif change == "witness":
        context = runtime._verification_learning_contexts[trial["trial_id"]]
        context["witnesses"]["verified_action"][0]["covered_units"].pop("device_update")
    else:
        runtime.trials.note_action(
            trial["trial_id"], STEP, "later_failed_action", [], "failed", ["source"], True
        )

    current = runtime.get_trial_state(trial["trial_id"])

    assert not current["ready_to_finalize"]
    targets = {item["target_id"]: item for item in current["targets"]}
    if change == "file":
        assert current["reason"] == "E_CONFLICT"
        assert all(target["reason"] == "E_CONFLICT" for target in targets.values())
    elif change == "witness":
        assert targets["ui_update"]["status"] == "ready"
        assert targets["device_update"]["reason"] == "independent_verification_witness_missing"
        assert current["uncovered_units"] == [{"target_id": "device_update", "unit": ["mode", APP, PAGE]}]
    elif change == "action":
        assert current["covered_units"] == []
        assert all(
            target["reason"] == "independent_verification_witness_missing" for target in targets.values()
        )
    else:
        assert current["action_set_hash"] != first["action_set_hash"]
        assert all(target["reason"] == f"step_unverified:{STEP}" for target in targets.values())


@pytest.mark.parametrize(
    "change,reason",
    [
        ("none", None),
        ("file", "E_CONFLICT"),
        ("witness", "independent_verification_witness_missing"),
        ("coverage", f"step_unverified:{STEP}"),
    ],
)
async def test_finalization_rechecks_facts_after_ready_preview(app, change, reason):
    trial = ready_trial(app)
    runtime = app._runtime
    preview = app.get_trial_state(trial["trial_id"])
    assert preview["ready_to_finalize"]
    assert preview["covered_units"] == [{"target_id": "ui_update", "unit": ["ui", APP, PAGE, None]}]
    if change == "file":
        current = app.store.query_knowledge("ui", APP)
        current["payload"]["pages"][0]["detection"]["priority"] = 5
        app.store.write_knowledge("ui", APP, current["payload"], current["content_hash"])
    elif change == "witness":
        runtime._verification_learning_contexts[trial["trial_id"]]["witnesses"].clear()
    elif change == "coverage":
        runtime.trials.note_action(
            trial["trial_id"], STEP, "later_failed_action", ["ui_update"], "failed", ["source"], True
        )
    before = all_bytes(app.store.root / "Memory")

    result = await app.run_skill(SKILL, trial_id=trial["trial_id"], finalize=True)

    assert result["status"] == ("applied" if reason is None else "pending"), result
    if reason is None:
        assert app.store.load_app_ui(APP).pages[0].verification.method == "T1"
    else:
        assert all_bytes(app.store.root / "Memory") == before
        if change == "file":
            assert result["targets"][0]["status"] == "rejected"
            assert result["targets"][0]["error"] == reason
            assert result["verification_dirty"] == ["ui_update"]
        else:
            assert result["targets"][0]["reason"] == reason
            assert runtime.session.verification_ui_adjustments == {}
    app.runtime.assert_not_called()
