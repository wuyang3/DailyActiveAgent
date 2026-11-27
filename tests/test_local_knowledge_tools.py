"""Local knowledge tools use temporary YAML and existing session facts only."""

import hashlib
from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from phone_agent.app import Application
from phone_agent.cli import dispatch
from phone_agent.common.errors import AgentError
from phone_agent.common.models import Observation, Rect, UiElement, UIFile
from phone_agent.knowledge.files import yaml_bytes
from phone_agent.runtime.pipeline import Runtime
from phone_agent.runtime.trials import TrialManager
from phone_agent.runtime.verification_learning import _action_hash

APP, DEVICE, SKILL = "offline_app", "offline_device", "offline_skill"
PAGE, STEP = "home", "verify.home"


def seed_ui(app, payload):
    # Seed only the test's temporary pre-existing baseline, through the real schema.
    ui = UIFile.model_validate(payload)
    path = app.store.root / "Memory/apps" / ui.app_id / "ui.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(yaml_bytes(ui.model_dump(mode="json")))


@pytest.fixture
def app(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("knowledge_root: knowledge\n")
    app = Application(config)
    seed_ui(
        app,
        {
            "app_id": APP,
            "app_package": "org.example.offline",
            "pages": [
                {
                    "page_id": PAGE,
                    "detection": {
                        "key_elements": [
                            {"strategy": "text", "value": "Produce"},
                            {"strategy": "text", "value": "Search"},
                        ]
                    },
                    "verification": {"method": "T0", "params": {}},
                    "elements": [],
                }
            ],
        },
    )
    app.store.write_knowledge("device", DEVICE, {"device_id": DEVICE})
    app._runtime = Runtime(app.config, app.store, None, None, DEVICE)
    app._runtime._ui(APP)
    frame = app.store.root / "Evidence/sessions" / app._runtime.session.session_id / "source.png"
    frame.parent.mkdir(parents=True)
    image = Image.new("RGB", (80, 160), "white")
    image.save(frame)
    observation = Observation(
        observation_id="source",
        captured_at=1,
        screen_width=80,
        screen_height=160,
        app_package="org.example.offline",
        page_id=PAGE,
        layout_signature="offline_layout",
        screenshot_ref=str(frame),
        elements=[
            UiElement(text=text, source="T0", bounds=Rect(left=1, top=y, right=60, bottom=y + 15))
            for text, y in (("Produce", 5), ("Search", 30))
        ],
        diagnostics={"frame_sha256": hashlib.sha256(image.tobytes()).hexdigest()},
    )
    app._runtime.session.observations[observation.observation_id] = observation
    monkeypatch.setattr(app, "runtime", Mock(side_effect=AssertionError("No device initialization")))
    return app


def pending(app, *, dependencies=False):
    payload = deepcopy(app._runtime.session.ui_cache[APP].model_dump(mode="json"))
    payload["pages"][0]["verification"] = {"method": "T1", "params": {}}
    target = {
        "target_id": "ui_update",
        "target_type": "ui",
        "app_id": APP,
        "payload": payload,
        "verification_requirements": {"required_steps": [STEP]},
    }
    targets = [target]
    if dependencies:
        other = deepcopy(payload)
        other["app_id"] = "other_app"
        other["app_package"] = "org.example.other"
        baseline = deepcopy(other)
        baseline["pages"][0]["verification"] = {"method": "T0", "params": {}}
        seed_ui(app, baseline)
        targets.append(
            {
                **target,
                "target_id": "dependent_ui",
                "app_id": "other_app",
                "payload": other,
                "dependencies": ["ui_update"],
            }
        )
    created = app.store.create_pending({"skill_id": SKILL, "targets": targets})
    return created, app._runtime.start_trial(SKILL, created["pending_id"])


def all_bytes(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "tool,arguments,code",
    [
        (
            "prepare_knowledge_update",
            dict(skill_id=SKILL, app_id=APP, base_hashes={}, updates=[]),
            "E_SESSION_NOT_STARTED",
        ),
        ("get_trial_state", {"trial_id": "missing"}, "E_TRIAL_NOT_FOUND"),
        ("record_verification_witness", {"action_id": "missing", "method": "T0"}, "E_SESSION_NOT_STARTED"),
    ],
)
async def test_local_tools_without_session_never_initialize_runtime(app, tool, arguments, code):
    app._runtime = None
    with pytest.raises(AgentError) as error:
        await dispatch(app, tool, arguments)
    assert error.value.code == code
    app.runtime.assert_not_called()


async def test_prepare_creates_real_pending_from_stopped_session_without_touching_memory(app):
    app._runtime.session.control_state = "needs_takeover"
    before = all_bytes(app.store.root / "Memory")
    value = await dispatch(
        app,
        "prepare_knowledge_update",
        {
            "skill_id": SKILL,
            "app_id": APP,
            "base_hashes": {"ui": app.store.query_knowledge("ui", APP)["content_hash"]},
            "source_observation_id": "source",
            "updates": [
                {"kind": "verification_spec", "page_id": PAGE, "spec": {"method": "T1", "params": {}}}
            ],
        },
    )
    candidate = app.store.load_pending(value["pending_id"])
    assert value["status"] == "prepared"
    assert candidate["content_hash"] == value["pending_hash"] == value["candidate_hash"]
    assert candidate["targets"][0]["payload"]["pages"][0]["verification"]["method"] == "T1"
    assert all_bytes(app.store.root / "Memory") == before
    assert app._runtime.session.control_state == "needs_takeover"
    assert app._runtime.session.trial_overlays == {}
    app.runtime.assert_not_called()


def test_trial_state_reports_missing_steps_and_units_without_any_state_or_file_change(app, monkeypatch):
    created, trial = pending(app)
    runtime = app._runtime
    before = all_bytes(app.store.root)
    session_before = deepcopy(runtime.session.__dict__)
    contexts_before = deepcopy(runtime._verification_learning_contexts)
    snapshot_before = runtime.trials.snapshot(trial["trial_id"])
    monkeypatch.setattr(runtime, "finalize_trial", Mock(side_effect=AssertionError("No finalization")))
    monkeypatch.setattr(
        runtime, "_activate_verification_target", Mock(side_effect=AssertionError("No overlay"))
    )
    result = app.get_trial_state(trial["trial_id"])
    assert result["status"] == "open" and result["closed"] is False
    assert result["candidate_hash"] == created["content_hash"]
    assert result["ready_to_finalize"] is False
    assert result["missing_actions"] == [
        {"target_id": "ui_update", "step_id": STEP, "reason": "step_unverified"}
    ]
    assert result["uncovered_units"] == [{"target_id": "ui_update", "unit": ["ui", APP, PAGE, None]}]
    assert result["targets"][0]["verification_reason"] == "independent_verification_witness_missing"
    assert result["targets"][0]["cas_precheck"]["status"] == "matched"
    assert runtime.session.__dict__ == session_before
    assert runtime._verification_learning_contexts == contexts_before
    assert runtime.trials.snapshot(trial["trial_id"]) == snapshot_before
    assert all_bytes(app.store.root) == before
    result["targets"][0]["required_steps"].append("forged")
    assert runtime.trials.snapshot(trial["trial_id"]) == snapshot_before


async def test_trial_precheck_distinguishes_action_coverage_from_independent_witness(app):
    _, trial = pending(app)
    runtime = app._runtime
    action_id = "recorded_action"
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
    runtime.session.actions[action_id] = record
    runtime.trials.note_action(
        trial["trial_id"], STEP, action_id, ["ui_update"], "confirmed", ["source"], True
    )
    state = await dispatch(app, "get_trial_state", {"trial_id": trial["trial_id"]})
    assert state["missing_actions"] == [] and not state["ready_to_finalize"]
    action_set_hash = state["action_set_hash"]
    context = runtime._verification_learning_contexts[trial["trial_id"]]
    context["witnesses"][action_id] = [
        {
            "verification": "confirmed",
            "pending_hash": trial["pending_hash"],
            "action_hash": _action_hash(record),
            "original_after": "source",
            "method": "T0",
            "covered_units": {"ui_update": [["ui", APP, PAGE, None]]},
            "observation": observation,
        }
    ]
    state = app.get_trial_state(trial["trial_id"])
    assert state["ready_to_finalize"] and state["missing_witnesses"] == []
    assert state["action_set_hash"] == action_set_hash
    assert state["covered_units"] == [{"target_id": "ui_update", "unit": ["ui", APP, PAGE, None]}]
    assert runtime.trials.snapshot(trial["trial_id"])["result"] is None
    assert trial["trial_id"] in runtime.session.trial_overlays
    assert runtime.session.verification_ui_adjustments == {}


def test_trial_state_reports_dependencies_and_cas_conflicts_without_finalizing(app):
    _, trial = pending(app, dependencies=True)
    state = app.get_trial_state(trial["trial_id"])
    dependent = next(t for t in state["targets"] if t["target_id"] == "dependent_ui")
    assert dependent["blocked_dependencies"] == ["ui_update"]
    query = app.store.query_knowledge("ui", APP)
    payload = query["payload"]
    payload["pages"][0]["detection"]["priority"] = 5
    app.store.write_knowledge("ui", APP, payload, query["content_hash"])
    before = all_bytes(app.store.root)
    state = app.get_trial_state(trial["trial_id"])
    assert state["targets"][0]["cas_precheck"]["status"] == "conflict"
    assert not state["ready_to_finalize"]
    assert all_bytes(app.store.root) == before
    assert app._runtime.trials.snapshot(trial["trial_id"])["result"] is None


def test_trial_state_rejects_candidate_tampering_and_unknown_trials(app):
    created, trial = pending(app)
    from pathlib import Path

    path = Path(created["path"])
    path.write_bytes(path.read_bytes() + b"\n# candidate edited\n")
    with pytest.raises(AgentError) as error:
        app.get_trial_state(trial["trial_id"])
    assert error.value.code == "E_PENDING_HASH_MISMATCH"
    with pytest.raises(AgentError) as error:
        app.get_trial_state("missing")
    assert error.value.code == "E_TRIAL_NOT_FOUND"
    assert app._runtime.trials.snapshot(trial["trial_id"])["result"] is None


async def test_witness_tool_forwards_explicit_method_and_original_result(app, monkeypatch):
    proof = {"verification": "confirmed", "evidence_ref": "independent.yaml"}
    witness = AsyncMock(return_value=proof)
    monkeypatch.setattr(app._runtime, "record_verification_witness", witness)
    result = await dispatch(app, "record_verification_witness", {"action_id": "recorded", "method": "T0"})
    assert result is proof
    witness.assert_awaited_once_with("recorded", "T0")
    app.runtime.assert_not_called()


class ReadSetStore:
    """In-memory CAS store; isolates publication ordering from schema/witness tests."""

    def __init__(self, targets, hashes, **candidate):
        self.candidate = {
            "pending_id": "read_set_pending",
            "content_hash": "candidate_hash",
            "skill_id": SKILL,
            "targets": deepcopy(targets),
            **candidate,
        }
        self.hashes, self.commits, self.results = dict(hashes), [], {}

    def load_pending(self, pending_id):
        assert pending_id == self.candidate["pending_id"]
        return {**deepcopy(self.candidate), "target_results": deepcopy(self.results)}

    def query_knowledge(self, kind, identifier):
        return {"content_hash": self.hashes.get((kind, identifier))}

    def commit_pending_target(self, pending_id, target_id, expected_hash):
        assert expected_hash == self.candidate["content_hash"]
        target = next(t for t in self.candidate["targets"] if t["target_id"] == target_id)
        key = (target["target_type"], target["identifier"])
        if self.hashes.get(key) != target["expected_hash"]:
            raise AgentError("E_CONFLICT", "Destination changed")
        self.commits.append(target_id)
        self.hashes[key] = "committed_" + target_id
        result = {"status": "applied", "memory_content_hash": self.hashes[key], "target_id": target_id}
        self.results[target_id] = result
        return deepcopy(result)


def read_set_trial(app, monkeypatch, *, two_ui=False, duplicate=False, ui_first=False):
    ui = app._runtime.session.ui_cache[APP].model_dump(mode="json")
    ui["pages"][0]["verification"] = {"method": "T1", "params": {}}
    ui_target = {
        "target_id": "ui_update",
        "target_type": "ui",
        "identifier": APP,
        "expected_hash": "ui0",
        "payload": ui,
        "verification_requirements": {"required_steps": [STEP]},
    }
    device_target = {
        "target_id": "device_update",
        "target_type": "device",
        "identifier": DEVICE,
        "expected_hash": "device0",
        "payload": {"device_id": DEVICE, "overrides": {APP: {"page_t0_dump_mode": {PAGE: "normal"}}}},
        "verification_requirements": {"required_steps": [STEP]},
    }
    hashes = {("ui", APP): "ui0", ("device", DEVICE): "device0"}
    candidate = {"app_id": APP, "device_id": DEVICE, "base_hashes": {"ui": "ui0", "device": "device0"}}
    targets = [device_target]
    if two_ui or duplicate:
        other = deepcopy(ui_target)
        other.update(target_id="dependent_ui", dependencies=["ui_update"])
        if two_ui:
            other["identifier"] = "other_app"
            other["expected_hash"] = "other0"
            other["payload"]["app_id"] = "other_app"
            hashes[("ui", "other_app")] = "other0"
        targets = [ui_target, other]
        candidate = {}
    elif ui_first:
        device_target["dependencies"] = ["ui_update"]
        targets = [ui_target, device_target]
    store = ReadSetStore(targets, hashes, **candidate)
    runtime = app._runtime
    runtime.store = store
    runtime.trials = TrialManager(store, runtime.session.session_id)
    trial = runtime.trials.start(SKILL, store.candidate["pending_id"])
    snapshot = runtime.trials.snapshot(trial["trial_id"])
    runtime._verification_learning_contexts = {trial["trial_id"]: {**snapshot, "uis": {}, "witnesses": {}}}
    runtime.session.trial_overlays[trial["trial_id"]] = trial["overlay"]
    runtime.trials.note_action(
        trial["trial_id"], STEP, "confirmed", [t["target_id"] for t in targets], "confirmed", ["source"], True
    )
    monkeypatch.setattr(runtime, "_verification_target_gate", Mock(return_value=None))
    return store, runtime, trial


def test_asset_only_ui_read_set_conflict_blocks_preview_and_finalization(app, monkeypatch):
    store, runtime, trial = read_set_trial(app, monkeypatch)
    assert app.get_trial_state(trial["trial_id"])["ready_to_finalize"]
    store.hashes[("ui", APP)] = "new_ui"
    state = app.get_trial_state(trial["trial_id"])
    assert not state["ready_to_finalize"] and state["reason"] == "E_CONFLICT"
    assert state["targets"][0]["reason"] == "E_CONFLICT"
    conflict = state["read_set_precheck"]["conflicts"][0]
    assert conflict["expected_hash"] == "ui0" and conflict["actual_hash"] == "new_ui"
    assert conflict["sources"] == ["base_hashes.ui"]
    before = deepcopy(store.hashes)
    result = runtime.finalize_trial(trial["trial_id"])
    assert result["targets"][0]["status"] == "pending"
    assert result["targets"][0]["reason"] == "E_CONFLICT"
    assert result["targets"][0]["read_set_precheck"]["conflicts"][0] == conflict
    assert store.hashes == before and store.commits == []
    assert runtime.session.verification_device_adjustments == {}


def test_read_set_is_rechecked_after_precommit_callback(app, monkeypatch):
    store, runtime, trial = read_set_trial(app, monkeypatch)

    def changed_after_preview(target):
        store.hashes[("ui", APP)] = "later_ui"

    result = runtime.trials.finalize(trial["trial_id"], before_commit=changed_after_preview)
    assert result["targets"][0]["status"] == "pending"
    assert result["targets"][0]["reason"] == "E_CONFLICT"
    assert store.commits == [] and store.hashes[("ui", APP)] == "later_ui"


@pytest.mark.parametrize("delete", [False, True])
def test_applied_dependency_drift_or_deletion_blocks_remaining_writes(app, monkeypatch, delete):
    store, runtime, trial = read_set_trial(app, monkeypatch, two_ui=True)
    runtime._verification_target_gate.side_effect = lambda target, context: (
        "independent_verification_witness_missing" if target["target_id"] == "dependent_ui" else None
    )
    first = runtime.finalize_trial(trial["trial_id"])
    assert first["status"] == "partial" and store.commits == ["ui_update"]
    runtime._verification_target_gate.side_effect = None
    if delete:
        del store.hashes[("ui", APP)]
    else:
        store.hashes[("ui", APP)] = "external_ui"
    state = app.get_trial_state(trial["trial_id"])
    assert not state["ready_to_finalize"]
    assert all(target["reason"] == "E_CONFLICT" for target in state["targets"])
    applied = state["targets"][0]
    assert applied["cas_precheck"]["expected_hash"] == "committed_ui_update"
    assert applied["cas_precheck"]["status"] == "conflict"
    assert state["targets"][1]["blocked_dependencies"] == ["ui_update"]
    final = runtime.finalize_trial(trial["trial_id"])
    dependent = next(t for t in final["targets"] if t["target_id"] == "dependent_ui")
    assert dependent["status"] == "pending" and dependent["reason"] == "E_CONFLICT"
    assert store.commits == ["ui_update"]


def test_own_applied_ui_uses_committed_hash_for_read_set_and_retry(app, monkeypatch):
    store, runtime, trial = read_set_trial(app, monkeypatch, ui_first=True)
    result = runtime.finalize_trial(trial["trial_id"])
    assert result["status"] == "applied"
    assert store.commits == ["ui_update", "device_update"]
    state = app.get_trial_state(trial["trial_id"])
    assert state["ready_to_finalize"]
    checks = state["read_set_precheck"]["files"]
    assert all(check["expected_source"] == "committed_target" for check in checks)
    assert all(check["expected_hash"] == check["actual_hash"] for check in checks)
    assert runtime.finalize_trial(trial["trial_id"])["status"] == "applied"
    assert store.commits == ["ui_update", "device_update"]


def test_duplicate_file_targets_require_merge_without_partial_writes(app, monkeypatch):
    store, runtime, trial = read_set_trial(app, monkeypatch, duplicate=True)
    state = app.get_trial_state(trial["trial_id"])
    assert not state["ready_to_finalize"] and state["reason"] == "same_file_targets_need_merge"
    assert all(target["reason"] == "same_file_targets_need_merge" for target in state["targets"])
    result = runtime.finalize_trial(trial["trial_id"])
    assert result["status"] == "pending" and store.commits == []
    assert all(target["reason"] == "same_file_targets_need_merge" for target in result["targets"])


@pytest.mark.parametrize(
    "invalid_record",
    ["evidence_error", "status", "verification", "trial_id", "generic_change", "missing_expected"],
)
def test_displayed_coverage_uses_the_same_eligible_records_as_publication(app, invalid_record):
    _, trial = pending(app)
    runtime = app._runtime
    observation = runtime.session.observations["source"].model_dump(mode="json")
    record = {
        "request": {"trial_id": trial["trial_id"], "expected_change": {"type": "page_id", "value": PAGE}},
        "result": {"status": "success", "verification": "confirmed", "observations": {"after": "source"}},
        "before": observation,
        "after": observation,
    }
    if invalid_record in {"evidence_error", "status", "verification"}:
        record["result"][invalid_record] = "invalid"
    elif invalid_record == "trial_id":
        record["request"]["trial_id"] = "different_trial"
    elif invalid_record == "generic_change":
        record["request"]["expected_change"] = {"type": "changed"}
    else:
        record["request"].pop("expected_change")
    runtime.session.actions["covered_action"] = record
    runtime.trials.note_action(
        trial["trial_id"], STEP, "covered_action", ["ui_update"], "confirmed", ["source"], True
    )
    context = runtime._verification_learning_contexts[trial["trial_id"]]
    context["witnesses"]["covered_action"] = [
        {
            "verification": "confirmed",
            "pending_hash": trial["pending_hash"],
            "action_hash": _action_hash(record),
            "original_after": "source",
            "method": "T0",
            "covered_units": {"ui_update": [["ui", APP, PAGE, None]]},
            "observation": observation,
        }
    ]
    state = app.get_trial_state(trial["trial_id"])
    assert state["covered_units"] == []
    assert state["uncovered_units"] == [{"target_id": "ui_update", "unit": ["ui", APP, PAGE, None]}]
    assert state["missing_witnesses"][0]["units"] == [["ui", APP, PAGE, None]]
    assert state["missing_witnesses"][0]["reason"] == "independent_verification_witness_missing"
    assert not state["ready_to_finalize"]
