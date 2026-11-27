"""Explicit independent witnesses and session-local verification learning.

Runtime mixes in this class and includes verification_used_targets in its action
ledger. No method here dispatches a phone action. Witness reads use baseline UI
rules and never use a trial's verification rules, regions or image references.
"""

from __future__ import annotations

import hashlib
from copy import deepcopy
from dataclasses import dataclass, replace

from pydantic import ValidationError

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import resolve, resolve_t0_dump_mode
from phone_agent.common.models import (
    ActionRequest,
    AppOverride,
    ExpectedChange,
    Locator,
    Observation,
    StateVerificationParams,
    StateVerificationSpec,
    T0VerificationParams,
    T0VerificationSpec,
    T1VerificationParams,
    T1VerificationSpec,
    Target,
    UiElement,
    UIFile,
)
from phone_agent.knowledge.markdown import contract_hash
from phone_agent.perception.fingerprints import identify_page, matching_pages
from phone_agent.perception.matching import locator_matches, matching_elements, on_screen
from phone_agent.perception.verify import verify
from phone_agent.runtime.verification import (
    PreparedVerification,
    _hash,
    _leaves,
    _result_target,
    is_specific_postcondition,
    prepare_verification,
    verification_plan_record,
)
from phone_agent.runtime.verification_witness import archived_witness_observation


def _review_located_node(matched, target, locators, located, observation, *, allowed_locators=None):
    """Recheck one recorded node and its first matching locator, without I/O."""
    if (
        matched is None
        or matched.source != located["layer"]
        or not matching_elements(
            [matched], target, locators, ocr=located["layer"] == "T1", observation=observation
        )
    ):
        return None
    actual = next(
        (
            locator
            for locator in locators
            if locator_matches(matched, locator, ocr=located["layer"] == "T1", observation=observation)
        ),
        None,
    )
    if allowed_locators is not None and (actual is None or actual not in allowed_locators):
        return None
    x, y = matched.bounds.center
    if actual is not None and actual.relative_offset is not None:
        if located.get("anchor_element") is None:
            return None
        dx, dy = actual.relative_offset
        x += dx * (matched.bounds.right - matched.bounds.left)
        y += dy * (matched.bounds.bottom - matched.bounds.top)
    if list(located.get("coordinates") or []) != [x, y]:
        return None
    return x, y


def _page_fields(ui):
    return {
        (page.page_id, element_id): spec.model_dump(mode="json") if spec is not None else None
        for page in ui.pages
        for element_id, spec in [
            (None, page.verification),
            *[(element.element_id, element.verification) for element in page.elements],
        ]
    }


def _plan(prepared):
    return verification_plan_record(prepared, witness=True)


def _selected_policy_branch(plan):
    """Keep only the executed destination and the caller's accepted bindings."""
    branches = plan.get("branches")
    if not branches:
        return plan
    index = plan.get("actual_branch")
    if type(index) is not int or not 0 <= index < len(branches):
        return {}
    branch = branches[index]
    method = plan.get("actual_method")
    if method not in branch.get("execution_order", ()):
        return {}
    outcomes = [value for value in plan.get("branch_results", []) if value.get("branch_index") == index]
    if (
        len(outcomes) != 1
        or outcomes[0].get("verification") != "confirmed"
        or outcomes[0].get("actual_method") != method
        or not outcomes[0].get("observation_id")
        or not any(
            attempt.get("branch_index") == index
            and attempt.get("method") == method
            and attempt.get("verification") == "confirmed"
            and attempt.get("observation_id")
            for attempt in plan.get("attempts", [])
        )
    ):
        return {}
    return {
        **branch,
        "actual_method": method,
        "bindings": [value for value in plan["bindings"] if value in branch["bindings"]],
    }


def _action_hash(record):
    return _hash(
        {
            "request": record["request"],
            "before": record.get("before"),
            "after": record.get("after"),
            "verification_before": record.get("verification_before"),
            "verification_baselines": record.get("verification_baselines"),
            "preflight": record.get("preflight"),
            "verification_observations": record.get("verification_observations"),
            "plan": record["result"].get("verification_plan"),
            "resolved": record["result"].get("resolved"),
            "observations": record["result"].get("observations"),
            **(
                {
                    "t0_core_equivalence": record["result"]["scene_equivalence"],
                    "t0_core_refresh": record["result"].get("observation_refresh"),
                }
                if any(
                    isinstance(proof, dict) and proof.get("method") == "t0_core_fields"
                    for proof in record["result"].get("scene_equivalence", {}).values()
                )
                else {}
            ),
            **(
                {"input_reuse": record["result"]["observation_reuse"]}
                if "submission" in record["result"].get("observation_reuse", {})
                else {}
            ),
        }
    )


def _policy_plan_matches(recorded, frozen):
    """Compare the original identity; per-binding metadata may be archived separately."""
    keys = (
        "method",
        "config_hash",
        "asset_hash",
        "dump_mode",
        "configured_order",
        "execution_order",
        "skipped_layers",
    )
    if any(_hash(recorded.get(key)) != _hash(frozen.get(key)) for key in keys):
        return False
    branches, originals = recorded.get("branches", []), frozen.get("branches", [])
    if len(branches) != len(originals) or any(
        not _policy_plan_matches(actual, original) for actual, original in zip(branches, originals)
    ):
        return False
    bindings = recorded.get("bindings", [])
    if len(bindings) != len(frozen["bindings"]):
        return False
    for actual, original in zip(bindings, frozen["bindings"]):
        for key, value in original.items():
            if key in actual or key in {"expected", "target", "source", "spec", "config_hash", "asset_hash"}:
                if _hash(actual.get(key)) != _hash(value):
                    return False
    return True


def _witness_ui(ui, request, actual, before, spec):
    """Use explicit request text/region only where baseline T1 has no field rule.

    Detection and element identity stay frozen. This transient rule is shared by
    preparation and judgement; archive recognition still receives the baseline.
    """
    fields = {}
    expected = request.expected_change
    # A compound condition must not lend this field rule to another leaf.
    if spec.method == "T1" and expected.type == "text_equals":
        target = _result_target(request, expected, actual, before)
        value = expected.value
        if value is None and request.action_type == "type_text":
            value = request.text
        if (
            target.app_id == ui.app_id
            and target.element_id is not None
            and target.region is not None
            and value is not None
            and value.strip()
            and target.text in {None, value}
            and target.text_match == "exact"
            and target.index is None
            and target.coordinates is None
            and target.relative_offset is None
        ):
            fields[(target.page_id, target.element_id)] = [
                Locator(strategy="ocr", value=value, region=target.region)
            ]
    return ui.model_copy(
        update={
            "pages": [
                page.model_copy(
                    update={
                        "verification": spec,
                        "elements": [
                            element.model_copy(
                                update={
                                    "verification": None,
                                    "locators": (
                                        fields.get((page.page_id, element.element_id), element.locators)
                                        if not any(
                                            locator.strategy in {"text", "ocr"}
                                            and locator.relative_offset is None
                                            for locator in element.locators
                                        )
                                        else element.locators
                                    ),
                                }
                            )
                            for element in page.elements
                        ],
                    }
                )
                for page in ui.pages
            ]
        }
    )


@dataclass
class _VerificationReview:
    actions: dict[str, dict]
    records: dict[str, dict]
    witnesses: list[tuple[dict, dict, dict]]
    units: dict[str, dict]


class VerificationLearningMixin:
    @staticmethod
    def _page_metadata_plans(item, context):
        return [
            plan
            for plan in context.get("candidate", {}).get("action_plan", [])
            if item["target_type"] == "ui"
            and plan.get("target_id") == item["target_id"]
            and plan.get("kind") in {"page_update", "page_remove"}
        ]

    def _page_metadata_source_reason(self, item, context):
        """Pure recognition of frozen preparation sources; no knowledge/perception crossover."""
        plans = self._page_metadata_plans(item, context)
        if not plans:
            return None
        candidate = UIFile.model_validate(item["payload"])
        baseline = context["uis"].get(candidate.app_id)
        if baseline is None or baseline.app_package != candidate.app_package:
            return "candidate_page_metadata_baseline_missing"
        original_pages = {page.page_id: page for page in baseline.pages}
        for plan in plans:
            page_id = plan.get("replacement_page_id", plan["page_id"])
            for identity, field in [
                (plan["page_id"], "baseline_page_hash"),
                *([(page_id, "replacement_page_hash")] if plan["kind"] == "page_remove" else []),
            ]:
                page = original_pages.get(identity)
                if page is None or _hash(page.model_dump(mode="json")) != plan.get(field):
                    return "candidate_page_metadata_baseline_mismatch"
            matched = False
            for source in context["candidate"].get("sources", []):
                try:
                    observation = Observation.model_validate(source["observation"])
                except (ValidationError, KeyError, TypeError):
                    return "candidate_page_metadata_source_invalid"
                if observation.app_package != candidate.app_package:
                    continue
                if identify_page(observation, candidate) != page_id:
                    continue
                original_matches = {page.page_id for page in matching_pages(observation, baseline)}
                if plan["kind"] == "page_remove" and not {plan["page_id"], page_id}.issubset(
                    original_matches
                ):
                    continue
                matched = True
                break
            if not matched:
                return (
                    "candidate_page_merge_source_mismatch"
                    if plan["kind"] == "page_remove"
                    else "candidate_page_update_source_mismatch"
                )
        return None

    def _page_metadata_used(self, request, target, item, located, observation):
        """Credit a shared step only if every page unit used the same semantic action."""
        context = self._verification_context(request.trial_id)
        plans = [
            plan
            for plan in self._page_metadata_plans(item, context)
            if plan.get("step_id") == request.step_id
        ]
        if (
            not plans
            or observation is None
            or located.get("status") != "located"
            or located.get("layer") not in {"T0", "T1"}
            or not (target.element_id or target.text)
            or target.coordinates is not None
            or target.relative_offset is not None
            or (target.app_id, target.page_id) != (request.target.app_id, request.target.page_id)
            or observation.page_id != target.page_id
        ):
            return False
        frozen = next(
            (entry for entry in context["candidate"]["targets"] if entry["target_id"] == item["target_id"]),
            None,
        )
        if frozen is None or frozen["payload"] != item["payload"]:
            return False
        candidate = UIFile.model_validate(frozen["payload"])
        baseline = context["uis"].get(target.app_id)
        if (
            baseline is None
            or observation.app_package != candidate.app_package
            or candidate.app_id != target.app_id
        ):
            return False
        page = next((page for page in candidate.pages if page.page_id == target.page_id), None)
        if page is None or identify_page(observation, candidate) != target.page_id:
            return False
        matched = located.get("element") or located.get("anchor_element")
        if isinstance(matched, dict):
            matched = UiElement.model_validate(matched)
        locators = resolve(
            page, self._override(target.app_id, request.trial_id), target.element_id, page_id=target.page_id
        ).structural
        if matched is None or matched.source != located["layer"] or matched not in observation.elements:
            return False
        if _review_located_node(matched, target, locators, located, observation) is None:
            return False
        original_matches = {page.page_id for page in matching_pages(observation, baseline)}
        for plan in plans:
            if plan.get("replacement_page_id", plan["page_id"]) != target.page_id:
                return False
            if plan["kind"] == "page_remove" and not {plan["page_id"], target.page_id}.issubset(
                original_matches
            ):
                return False
        # A shared detection change must itself be consumed on this exact action.
        return all(
            self._uses_candidate_detection(request, target, item, located, observation)
            for plan in context["candidate"].get("action_plan", [])
            if plan.get("target_id") == item["target_id"]
            and plan.get("step_id") == request.step_id
            and plan.get("kind") == "page_detection"
        )

    def _page_metadata_gate(self, item, context, records, *, candidate=None, facts=None):
        if item["target_type"] != "ui":
            return None
        if candidate is None:
            candidate = UIFile.model_validate(item["payload"])
        baseline = context["uis"].get(candidate.app_id)
        if baseline is None:
            return None
        plans = self._page_metadata_plans(item, context)
        old = {page.page_id: page for page in baseline.pages}
        pages = {page.page_id: page for page in candidate.pages}
        removed = set(old) - set(pages)
        changed = {
            page_id
            for page_id in set(old) & set(pages)
            if old[page_id].interruption != pages[page_id].interruption
        }
        if removed != {plan["page_id"] for plan in plans if plan["kind"] == "page_remove"}:
            return "candidate_page_removal_plan_missing"
        if changed != {plan["page_id"] for plan in plans if plan["kind"] == "page_update"}:
            return "candidate_page_update_plan_missing"
        if not plans:
            return None
        if removed:
            effective = self.session.device_config.model_copy(
                update={"overrides": {candidate.app_id: self._override(candidate.app_id)}}
            )
            try:
                self.store.check_page_removal_references(
                    candidate.app_id,
                    removed,
                    device_snapshots={
                        "session.device_config": self.session.device_config,
                        "session.effective_device": effective,
                    },
                )
            except AgentError as exc:
                if exc.code != "E_PAGE_REFERENCED":
                    raise
                return "candidate_page_removal_referenced:" + ",".join(exc.details["references"])
        for plan in plans:
            page_id = plan["page_id"]
            if plan["kind"] == "page_update":
                if plan.get("patch") != {"interruption": pages[page_id].interruption}:
                    return "candidate_page_update_patch_mismatch"
            else:
                replacement = plan.get("replacement_page_id")
                if replacement == page_id or replacement not in old or replacement not in pages:
                    return "candidate_page_merge_replacement_invalid"
                if (
                    old[replacement].elements != pages[replacement].elements
                    or old[replacement].verification != pages[replacement].verification
                ):
                    return "candidate_page_merge_survivor_rules_changed"
        reason = self._page_metadata_source_reason(item, context)
        if reason:
            return reason
        if facts is None:
            facts = self.trials.snapshot(context["trial_id"])["actions"]
        latest = {fact["step_id"]: action_id for action_id, fact in facts.items()}
        for plan in plans:
            action_id = latest.get(plan["step_id"])
            record = records.get(action_id)
            if record is None or item["target_id"] not in facts[action_id].get("used_targets", []):
                return "candidate_page_metadata_not_used"
            request = ActionRequest.model_validate(record["request"])
            before = Observation.model_validate(record["before"]) if record.get("before") else None
            if before is None or not record.get("after"):
                return "candidate_page_metadata_result_missing"
            located = record["result"].get("resolved", {})
            # Resolved archives retain geometry, not the complete matched node.
            if not any(
                self._page_metadata_used(
                    request,
                    request.target,
                    item,
                    {
                        **located,
                        "status": "located",
                        "element": None if located.get("anchor_element") else node,
                    },
                    before,
                )
                for node in before.elements
            ):
                return "candidate_page_metadata_not_used"
            # Static success (e.g. already in the App) proves no handling result.
            if verify(request.expected_change, before, before, request, candidate) == "confirmed":
                return "candidate_page_metadata_postcondition_already_satisfied"
        return None

    def _element_update_used(
        self, request, target, item, located, observation, *, context=None, candidate=None, archived=False
    ):
        """Credit the changed element and the locator actually selected by Cascade.

        Resolve the frozen trial UI with the effective device locators in their
        real order. An unchanged fallback matching the same node cannot cover a
        newly added regex/region rule that was never selected.
        """
        if observation is None or located.get("layer") not in {"T0", "T1"}:
            return False
        if context is None:
            context = self._verification_context(request.trial_id)
        plans = [
            plan
            for plan in context["candidate"].get("action_plan", [])
            if plan.get("target_id") == item["target_id"]
            and plan.get("kind") == "element_update"
            and plan.get("step_id") == request.step_id
        ]
        if (
            not any(
                (plan.get("app_id"), plan.get("page_id"), plan.get("element_id"))
                == (target.app_id, target.page_id, target.element_id)
                == (request.target.app_id, request.target.page_id, request.target.element_id)
                for plan in plans
            )
            or target.relative_offset is not None
        ):
            return False
        frozen = next(
            (entry for entry in context["candidate"]["targets"] if entry["target_id"] == item["target_id"]),
            None,
        )
        baseline = context["uis"].get(target.app_id)
        if frozen is None or frozen["payload"] != item["payload"] or baseline is None:
            return False
        if candidate is None:
            candidate = UIFile.model_validate(frozen["payload"])
        page = next((page for page in candidate.pages if page.page_id == target.page_id), None)
        old_page = next((page for page in baseline.pages if page.page_id == target.page_id), None)
        element = (
            next((element for element in page.elements if element.element_id == target.element_id), None)
            if page
            else None
        )
        previous = (
            next((element for element in old_page.elements if element.element_id == target.element_id), None)
            if old_page
            else None
        )
        if (
            element is None
            or previous is None
            or element == previous
            or observation.app_package != candidate.app_package
        ):
            return False
        if identify_page(observation, candidate) != target.page_id:
            return False
        matched = located.get("anchor_element") or located.get("element")
        if isinstance(matched, dict):
            matched = UiElement.model_validate(matched)
        if matched is not None and matched not in observation.elements:
            return False
        # Archives omit the ordinary matched node, but retain a relative anchor.
        # Prepare the frozen candidate once, then test only the recorded geometry.
        nodes = [matched] if matched is not None else observation.elements if archived else []
        locators = resolve(
            page, self._override(target.app_id, request.trial_id), target.element_id
        ).structural
        changed = [locator for locator in element.locators if locator not in previous.locators]
        for matched in nodes:
            point = _review_located_node(
                matched, target, locators, located, observation, allowed_locators=changed or element.locators
            )
            if point is None:
                continue
            x, y = point
            if 0 <= x < observation.screen_width and 0 <= y < observation.screen_height:
                return True
        return False

    def _verification_context(self, trial_id):
        contexts = self.__dict__.setdefault("_verification_learning_contexts", {})
        if trial_id not in contexts:
            snapshot = self.trials.snapshot(trial_id)
            uis = {}
            for target in snapshot["candidate"]["targets"]:
                if target["target_type"] == "ui":
                    app_id = target.get("app_id", target.get("identifier"))
                    uis[app_id] = self._ui(app_id).model_copy(deep=True)
                elif target["target_type"] == "device":
                    for app_id in target["payload"].get("overrides", {}):
                        uis[app_id] = self._ui(app_id).model_copy(deep=True)
            dump_overrides = {}
            for app_id in uis:
                data = self._override(app_id).model_dump(mode="json")
                for item in snapshot["candidate"]["targets"]:
                    if item["target_type"] != "device":
                        continue
                    patch = item["payload"].get("overrides", {}).get(app_id, {})
                    data["page_t0_dump_mode"].update(patch.get("page_t0_dump_mode", {}))
                    if "default_t0_dump_mode" in patch:
                        data["default_t0_dump_mode"] = patch["default_t0_dump_mode"]
                dump_overrides[app_id] = AppOverride.model_validate(data)
            contexts[trial_id] = {**snapshot, "uis": uis, "dump_overrides": dump_overrides, "witnesses": {}}
        return contexts[trial_id]

    def _verification_units(self, item, context, *, candidate=None):
        units = {}
        if item["target_type"] == "ui":
            if candidate is None:
                candidate = UIFile.model_validate(item["payload"])
            baseline = context["uis"].get(candidate.app_id)
            previous = _page_fields(baseline) if baseline is not None else {}
            current = _page_fields(candidate)
            for (page_id, element_id), spec in current.items():
                if spec != previous.get((page_id, element_id)):
                    units[("ui", candidate.app_id, page_id, element_id)] = spec
            # Removing a configured field also needs explicit independent coverage.
            removed_pages = {
                plan["page_id"]
                for plan in self._page_metadata_plans(item, context)
                if plan["kind"] == "page_remove"
            }
            for (page_id, element_id), spec in previous.items():
                if spec is not None and (page_id, element_id) not in current and page_id not in removed_pages:
                    units[("ui", candidate.app_id, page_id, element_id)] = None
        elif item["target_type"] == "device":
            for app_id, override in item["payload"].get("overrides", {}).items():
                for asset_id, asset in override.get("verification_assets", {}).items():
                    units[("asset", app_id, asset_id)] = asset
                for page_id, mode in override.get("page_t0_dump_mode", {}).items():
                    units[("mode", app_id, page_id)] = mode
                if "default_t0_dump_mode" in override:
                    units[("default_mode", app_id)] = override["default_t0_dump_mode"]
        return units

    def _verification_used_units(self, item, plan, context, *, after=None):
        used = set()
        plan = _selected_policy_branch(plan)
        method = plan.get("actual_method", plan.get("method"))
        if plan.get("method") in {"T0", "T1"} and plan.get("configured_order"):
            # A for_method projection retains policy dependencies, but cannot
            # stand in for the original page_policy candidate identity.
            return used
        if plan.get("method") == "page_policy" and method not in plan.get("execution_order", ()):
            return used
        for unit, value in self._verification_units(item, context).items():
            for binding in plan.get("bindings", []):
                target, source, spec = binding["target"], binding["source"], binding["spec"]
                if spec.get("method") == "page_policy" and (
                    method not in binding.get("execution_order", plan.get("execution_order", ()))
                    or (method == "T0" and binding.get("allowed_t0") is not True)
                ):
                    continue
                if target.get("app_id") != unit[1]:
                    continue
                if unit[0] == "ui":
                    if (
                        source.get("page_id") == unit[2]
                        and source.get("element_id") == unit[3]
                        and spec == value
                        and spec.get("method") != "agent_vision"
                    ):
                        used.add(unit)
                elif unit[0] == "asset":
                    ref = spec["params"].get("region_ref", spec["params"].get("reference_ref"))
                    if (
                        (spec["method"] != "page_policy" or method == "T1")
                        and ref == unit[2]
                        and binding.get("asset_hash") == _hash(value)
                    ):
                        used.add(unit)
                elif method == "T0" and binding.get("dump_mode", plan.get("dump_mode")) == value:
                    if unit[0] == "mode" and target.get("page_id") == unit[2]:
                        used.add(unit)
                    elif unit[0] == "default_mode":
                        override = context["dump_overrides"][unit[1]]
                        page_id = target.get("page_id")
                        diagnostics = (after or {}).get("diagnostics", {})
                        if (
                            page_id not in override.page_t0_dump_mode
                            and resolve_t0_dump_mode(override, page_id) == value
                            and binding.get("allowed_t0") is True
                            and diagnostics.get("t0_dump_mode") == value
                            and diagnostics.get("tree_complete") is not False
                            and not diagnostics.get("T0_error")
                            and not diagnostics.get("T0")
                            and any(node.get("source") == "T0" for node in (after or {}).get("elements", []))
                        ):
                            used.add(unit)
        return used

    def _verification_successful_policy_plan(self, record, plan, trial_id):
        """Restrict compound coverage to leaves confirmed by the actual archived layer."""
        branched = bool(plan.get("branches"))
        if branched:
            execution = record.get("after", {}).get("diagnostics", {}).get("verification_policy", {})
            if (
                execution.get("actual_branch") != plan.get("actual_branch")
                or execution.get("actual_method") != plan.get("actual_method")
                or execution.get("branch_results") != plan.get("branch_results")
                or record["result"].get("observations", {}).get("after")
                != record["after"].get("observation_id")
                or not any(
                    outcome.get("branch_index") == plan.get("actual_branch")
                    and outcome.get("observation_id") == record["after"].get("observation_id")
                    for outcome in plan.get("branch_results", [])
                )
            ):
                return {**plan, "bindings": []}
            plan = _selected_policy_branch(plan)
            if not plan:
                return {"bindings": []}
        if len(plan["bindings"]) == 1 and not branched:
            return plan
        request = ActionRequest.model_validate(record["request"])
        method = plan.get("actual_method")
        after = Observation.model_validate(record["after"])
        before_candidates = [
            Observation.model_validate(record[key])
            for key in ("verification_before", "before")
            if record.get(key)
        ]
        actual_baseline = self._verification_policy_baseline(record, method)
        if actual_baseline is not None:
            before_candidates.insert(0, actual_baseline)
        before = next(
            (value for value in before_candidates if any(node.source == method for node in value.elements)),
            before_candidates[0],
        )
        accepted = []
        for binding in plan["bindings"]:
            target = Target.model_validate(binding["target"])
            ui = self._ui(target.app_id, trial_id)
            views = []
            for observation in (before, after):
                view = observation.model_copy(
                    update={
                        "elements": [node for node in observation.elements if node.source == method],
                        "page_id": None,
                    }
                )
                views.append(view.model_copy(update={"page_id": identify_page(view, ui)}))
            expected = ExpectedChange.model_validate(binding["expected"])
            if views[1].page_id != target.page_id:
                continue
            if expected.type == "element_absent" and (
                after.diagnostics.get(method + "_error")
                or (method == "T0" and after.diagnostics.get("tree_complete") is False)
                or (method == "T1" and after.diagnostics.get("ocr_complete") is not True)
            ):
                continue
            if expected.target is not None or expected.type in {
                "element_present",
                "element_absent",
                "element_focused",
                "text_equals",
                "number_delta",
            }:
                expected = expected.model_copy(update={"target": target})
            if verify(expected, *views, request.model_copy(update={"target": target}), ui) == "confirmed":
                accepted.append(binding)
        return {**plan, "bindings": accepted}

    def verification_used_targets(
        self, request: ActionRequest, prepared: PreparedVerification | None
    ) -> list[str]:
        """Add these IDs to the existing location used_targets at note_action."""
        if not request.trial_id or prepared is None:
            return []
        if prepared.method in {"T0", "T1"} and prepared.configured_order:
            return []
        context = self._verification_context(request.trial_id)
        plan = _plan(prepared)
        actual_after = None
        request_record = request.model_dump(mode="json") if self.session.actions else None
        if prepared.method == "page_policy":
            # Runtime calls this after archiving the action. A prepared chain alone
            # proves neither delivery nor which layer/any_of branch was used.
            for action_id, record in reversed(self.session.actions.items()):
                result = record["result"]
                recorded = result.get("verification_plan", {})
                if record["request"] != request_record:
                    continue
                if (
                    result.get("status") != "success"
                    or result.get("verification") != "confirmed"
                    or result.get("evidence_error")
                    or not _policy_plan_matches(recorded, plan)
                    or not _selected_policy_branch({**recorded, **plan}).get("bindings")
                    or recorded.get("actual_method")
                    not in (_selected_policy_branch({**recorded, **plan}).get("execution_order", ()))
                ):
                    return []
                frozen = {**deepcopy(recorded), **plan}
                plan = self._verification_successful_policy_plan(record, frozen, request.trial_id)
                context.setdefault("policy_plans", {})[action_id] = {
                    "plan": deepcopy(frozen),
                    "successful_bindings": deepcopy(plan["bindings"]),
                    "action_hash": _action_hash(record),
                }
                actual_after = record.get("after")
                break
            else:
                return []
        else:
            actual_after = next(
                (
                    record.get("after")
                    for record in reversed(self.session.actions.values())
                    if record["request"] == request_record
                    and record["result"].get("status") == "success"
                    and record["result"].get("verification") == "confirmed"
                    and not record["result"].get("evidence_error")
                    and _policy_plan_matches(record["result"].get("verification_plan", {}), plan)
                ),
                None,
            )
        used = []
        for item in context["candidate"]["targets"]:
            declared = item.get("verification_requirements", {}).get("expected_change")
            if declared and (
                request.expected_change is None
                or ExpectedChange.model_validate(declared).model_dump(exclude={"timeout_ms"})
                != request.expected_change.model_dump(exclude={"timeout_ms"})
            ):
                continue
            if self._verification_used_units(item, plan, context, after=actual_after):
                used.append(item["target_id"])
        return used

    async def record_verification_witness(self, action_id: str, method: str = "T1") -> dict:
        """Explicit exploration read, serialized with actions; no automatic fallback."""
        async with self._execution:
            return await self._record_verification_witness_locked(action_id, method)

    @staticmethod
    def _verification_policy_baseline(record, method):
        """Read a frozen kernel baseline, bound to the original pre-action source."""
        if record["result"].get("verification_plan", {}).get("method") != "page_policy":
            return None
        baselines = record.get("verification_baselines")
        if not isinstance(baselines, dict) or not isinstance(baselines.get(method), dict):
            return None
        wrapper = record.get("verification_before") or {}
        reference = wrapper.get("diagnostics", {}).get("verification_before_layers", {}).get(method)
        if not isinstance(reference, str) or not reference:
            return None
        try:
            candidate = Observation.model_validate(baselines[method])
        except ValidationError:
            return None
        diagnostics = candidate.diagnostics
        if diagnostics.get("verification_method") != method or reference not in (
            candidate.observation_id,
            diagnostics.get("source_observation_id"),
            diagnostics.get("verification_source_observation_id"),
        ):
            return None
        if (
            method == "T1"
            and candidate.observation_id != reference
            and (
                not isinstance(diagnostics.get("frame_sha256"), str)
                or len(diagnostics["frame_sha256"]) != 64
                or candidate.screenshot_ref != wrapper.get("screenshot_ref")
                or candidate.captured_at != wrapper.get("captured_at")
                or diagnostics.get("frame_sha256") != wrapper.get("diagnostics", {}).get("frame_sha256")
            )
        ):
            return None
        return candidate

    def _verification_witness_before_view(self, prepared, candidate, actual_before, original_after, context):
        """Accept only sufficient archived before evidence; never acquire a replacement."""
        method = prepared.method
        if (
            candidate.device_generation != self.session.generation
            or any(
                getattr(candidate, field) != getattr(actual_before, field)
                for field in ("screen_width", "screen_height", "orientation", "app_package", "keyboard_open")
            )
            or candidate.captured_at > original_after.captured_at
        ):
            return None
        diagnostics = candidate.diagnostics
        error = diagnostics.get(method)
        if (
            method == "T0"
            and isinstance(error, str)
            and error in {"skipped_for_frame_probe", "skipped_by_policy"}
            and diagnostics.get("t0_attempted") is True
        ):
            error = None
        if error or diagnostics.get(method + "_error"):
            return None
        if method == "T1" and (
            diagnostics.get("ocr_complete") is not True or diagnostics.get("verification_ocr_error")
        ):
            # A crop cannot establish the uniqueness of an unscoped counter.
            # Regional before support requires its own coverage proof later.
            return None
        if method == "T0" and (
            diagnostics.get("tree_complete") is False
            or diagnostics.get("t0_dump_mode", "normal") != prepared.dump_mode
        ):
            return None
        projected = candidate.model_copy(
            update={
                "elements": [node for node in candidate.elements if node.source == method],
                "page_id": None,
            }
        )
        if not projected.elements:
            return None
        for binding in prepared.bindings:
            if not binding.requires_before:
                continue
            ui = context["uis"][binding.app_id]
            if ui.app_package and projected.app_package != ui.app_package:
                return None
            if identify_page(projected, ui) != binding.page_id:
                return None
            if binding.expected.type != "number_delta":
                continue
            page = next((page for page in ui.pages if page.page_id == binding.page_id), None)
            element = (
                next(
                    (element for element in page.elements if element.element_id == binding.target.element_id),
                    None,
                )
                if page
                else None
            )
            matches = matching_elements(
                projected.elements,
                binding.target,
                element.locators if element else [],
                ocr=method == "T1",
                require_enabled=False,
                observation=projected,
            )
            if binding.target.index is not None:
                matches = matches[binding.target.index : binding.target.index + 1]
            if len(matches) != 1 or not (matches[0].text.isascii() and matches[0].text.isdigit()):
                return None
            if method == "T1":
                bounds = matches[0].bounds
                if not (
                    0 <= bounds.left < bounds.right <= projected.screen_width
                    and 0 <= bounds.top < bounds.bottom <= projected.screen_height
                ):
                    return None
        return projected

    async def _record_verification_witness_locked(self, action_id, method):
        if method not in {"T0", "T1", "state"}:
            raise AgentError("E_UNVERIFIED_LEARNING", "Witness requires independent state, T0 or T1 evidence")
        record = self.session.actions.get(action_id)
        if not record:
            raise AgentError("E_UNVERIFIED_LEARNING", "Action does not belong to this session")
        request = ActionRequest.model_validate(record["request"])
        result = record["result"]
        if (
            not request.trial_id
            or not request.step_id
            or not request.expected_change
            or any(leaf.type == "changed" for leaf in _leaves(request.expected_change))
            or result.get("status") != "success"
            or result.get("verification") != "confirmed"
            or result.get("evidence_error")
            or not record.get("before")
            or not record.get("after")
            or not result.get("verification_plan")
        ):
            raise AgentError("E_UNVERIFIED_LEARNING", "Witness needs a concrete verified trial action")
        snapshot = self.trials.snapshot(request.trial_id)
        ledger = snapshot["actions"].get(action_id)
        if not ledger or ledger["step_id"] != request.step_id:
            raise AgentError("E_UNVERIFIED_LEARNING", "Action has no archived trial facts")
        if self.store.load_pending(snapshot["pending_id"])["content_hash"] != snapshot["pending_hash"]:
            raise AgentError("E_PENDING_HASH_MISMATCH", "Candidate changed before witness collection")
        context = self._verification_context(request.trial_id)
        actual_plan = deepcopy(result["verification_plan"])
        if actual_plan.get("method") == "page_policy":
            execution = context.get("policy_plans", {}).get(action_id)
            frozen = execution["plan"] if execution else None
            if (
                frozen is None
                or not _policy_plan_matches(actual_plan, frozen)
                or (
                    actual_plan.get("actual_method") != frozen.get("actual_method")
                    or execution["action_hash"] != _action_hash(record)
                )
            ):
                raise AgentError("E_UNVERIFIED_LEARNING", "Page policy has no bound actual execution plan")
            actual_plan = deepcopy(frozen)
            successful = {**actual_plan, "bindings": execution["successful_bindings"]}
        else:
            successful = actual_plan
        before = Observation.model_validate(record["before"])
        original_after = Observation.model_validate(record["after"])
        if result.get("observations", {}).get("after") != original_after.observation_id:
            raise AgentError("E_UNVERIFIED_LEARNING", "Action after evidence is not bound")
        if (
            before.device_generation != self.session.generation
            or original_after.device_generation != self.session.generation
        ):
            raise AgentError("E_STALE_GENERATION", "Witness belongs to a previous generation")
        actual = request.target.model_copy(
            update={
                "page_id": result.get("resolved", {}).get("page_id") or request.target.page_id,
            }
        )
        # Preserve baseline detection and field rules, with a narrow request-only
        # T1 text_equals rule. No trial UI/asset enters witness judgement.
        if method == "state":
            field = {"keyboard_state": "keyboard_open", "app_package": "app_package"}.get(
                request.expected_change.type
            )
            if field is None:
                raise AgentError("E_UNVERIFIED_LEARNING", "State cannot witness this postcondition")
            spec = StateVerificationSpec(method="state", params=StateVerificationParams(field=field))
        else:
            spec = (
                T0VerificationSpec(method="T0", params=T0VerificationParams())
                if method == "T0"
                else T1VerificationSpec(method="T1", params=T1VerificationParams())
            )
        uis = {
            app_id: _witness_ui(ui, request, actual, before, spec) for app_id, ui in context["uis"].items()
        }
        witness_expected = request.expected_change
        if actual_plan.get("method") == "page_policy":
            leaves = [
                ExpectedChange.model_validate(binding["expected"]) for binding in successful["bindings"]
            ]
            if not leaves:
                raise AgentError("E_UNVERIFIED_LEARNING", "Action has no confirmed page policy branch")
            witness_expected = (
                leaves[0]
                if len(leaves) == 1
                else ExpectedChange(
                    type="any_of", alternatives=leaves, timeout_ms=request.expected_change.timeout_ms
                )
            )
        prepared = prepare_verification(
            request,
            witness_expected,
            actual,
            uis,
            {app_id: self._override(app_id) for app_id in uis},
            before,
            device_id=self.session.device_id,
            allow_legacy=True,
        )
        before_source = "before"
        binding_befores = {}
        if prepared.requires_before and method != "state":
            options = [("before", before)]
            if record.get("verification_before"):
                options.append(
                    ("verification_before", Observation.model_validate(record["verification_before"]))
                )
            selected_baseline = self._verification_policy_baseline(record, method)
            if selected_baseline is not None:
                options.insert(0, (f"verification_baselines.{method}", selected_baseline))
            for index, binding in enumerate(prepared.bindings):
                if not binding.requires_before:
                    continue
                scoped = replace(prepared, bindings=(binding,), requires_before=True)
                for source, candidate in options:
                    view = self._verification_witness_before_view(
                        scoped, candidate, before, original_after, context
                    )
                    if view is not None:
                        binding_befores[index] = (source, view)
                        break
            if not binding_befores and all(binding.requires_before for binding in prepared.bindings):
                raise AgentError(
                    "E_UNVERIFIED_LEARNING",
                    "Independent method has no sufficient original before baseline",
                    reason="independent_before_unavailable",
                    method=method,
                )
            if binding_befores:
                before_source, selected = next(iter(binding_befores.values()))
            else:
                selected = before
        else:
            selected = before
        self._last_verified_after = None
        if method == "state":
            after = await self.verification.fixed_observation(
                prepared, original_after, None, phase="verification_witness"
            )
        else:
            after = await archived_witness_observation(
                original_after,
                method,
                context["uis"][prepared.app_id],
                getattr(getattr(self, "cascade", None), "ocr_backend", None),
            )
            remember = getattr(self, "_remember_observation", None)
            if callable(remember):
                remember(after)
        reason = after.diagnostics.get("witness_error")
        if (
            original_after.device_generation != self.session.generation
            or after.device_generation != original_after.device_generation
            or any(
                getattr(after, key) != getattr(original_after, key)
                for key in (
                    "screen_width",
                    "screen_height",
                    "orientation",
                    "app_package",
                    "keyboard_open",
                )
            )
        ):
            reason = "original_after_context_changed"
        accepted = []
        if reason is None:
            for index, binding in enumerate(prepared.bindings):
                if binding.requires_before and method != "state" and index not in binding_befores:
                    continue
                binding_before = binding_befores.get(index, ("before", before))[1]
                baseline = context["uis"][binding.app_id]
                filtered = after.model_copy(
                    update={
                        "elements": [e for e in after.elements if e.source == method],
                        "page_id": None,
                    }
                )
                known_page = identify_page(filtered, baseline)
                filtered = filtered.model_copy(update={"page_id": known_page})
                prior = binding_before.model_copy(
                    update={
                        "elements": [e for e in binding_before.elements if e.source == method],
                        "page_id": None,
                    }
                )
                prior = prior.model_copy(update={"page_id": identify_page(prior, baseline)})
                if method != "state" and binding.page_id is not None and known_page != binding.page_id:
                    continue
                if binding.expected.type == "element_absent" and (
                    not filtered.elements
                    or (method == "T1" and not after.diagnostics.get("ocr_complete"))
                    or after.diagnostics.get(method)
                    or after.diagnostics.get("tree_complete") is False
                ):
                    continue
                bound_expected = binding.expected
                if (
                    bound_expected.target is not None
                    or bound_expected.type
                    in {"element_present", "element_absent", "element_focused", "text_equals", "number_delta"}
                    or (bound_expected.type == "changed" and request.action_type == "type_text")
                ):
                    bound_expected = bound_expected.model_copy(update={"target": binding.target})
                if (
                    verify(
                        bound_expected,
                        prior,
                        filtered,
                        request.model_copy(update={"target": binding.target}),
                        uis[binding.app_id],
                    )
                    == "confirmed"
                ):
                    accepted.append(binding.expected.model_dump(mode="json"))
        used_plan = {
            **actual_plan,
            "bindings": [binding for binding in successful["bindings"] if binding["expected"] in accepted],
        }
        covered = {
            item["target_id"]: [
                list(unit)
                for unit in self._verification_used_units(item, used_plan, context, after=record["after"])
            ]
            for item in context["candidate"]["targets"]
            if item["target_id"] in ledger["used_targets"]
        }
        proof = {
            "status": "recorded",
            "action_id": action_id,
            "action_hash": _action_hash(record),
            "trial_id": request.trial_id,
            "step_id": request.step_id,
            "session_id": self.session.session_id,
            "pending_id": snapshot["pending_id"],
            "pending_hash": snapshot["pending_hash"],
            "original_after": original_after.observation_id,
            "before_observation_id": selected.observation_id,
            "before_source": before_source,
            "binding_befores": [
                {
                    "expected": binding.expected.model_dump(mode="json"),
                    "requires_before": binding.requires_before,
                    "before_source": binding_befores[index][0] if index in binding_befores else None,
                    "observation_id": binding_befores[index][1].observation_id
                    if index in binding_befores
                    else None,
                }
                for index, binding in enumerate(prepared.bindings)
            ],
            "witness_after": after.observation_id,
            "source_refs": deepcopy(
                after.diagnostics.get(
                    "source_refs",
                    {
                        "observation_id": original_after.observation_id,
                        "state_observation_id": after.observation_id,
                    },
                )
            ),
            "method": method,
            "config_hash": actual_plan["config_hash"],
            "asset_hash": actual_plan.get("asset_hash"),
            "independent_config_hash": prepared.config_hash,
            "verification_plan": actual_plan,
            "baseline_hashes": {
                app_id: _hash(ui.model_dump(mode="json")) for app_id, ui in context["uis"].items()
            },
            "expected_change": request.expected_change.model_dump(mode="json"),
            "verification": "confirmed" if accepted else "unverifiable",
            "reason": reason,
            "covered_units": covered,
            "confirmed_bindings": deepcopy(used_plan["bindings"]),
            "observation": after.model_dump(mode="json"),
        }
        try:
            proof["evidence_ref"] = self.store.write_evidence(
                self.session.session_id, "tool_result", proof, include_evidence_ref=True
            )
        except (AgentError, OSError) as exc:
            return {
                **proof,
                "status": "error",
                "output_archive_error": (
                    exc.as_dict()
                    if isinstance(exc, AgentError)
                    else {"error": "E_OUTPUT_ARCHIVE", "message": str(exc)}
                ),
            }
        context["witnesses"].setdefault(action_id, []).append(deepcopy(proof))
        return proof

    @staticmethod
    def _verification_ui_delta(candidate, baseline):
        """M2c only adds observed keys/locators to existing structural rules."""
        previous = baseline.model_dump(mode="json", exclude={"pages"})
        current = candidate.model_dump(mode="json", exclude={"pages"})
        for field in previous:
            if current[field] != previous[field]:
                return f"verification_ui_metadata_changed:{field}", []
        old_pages = {page.page_id: page for page in baseline.pages}
        pages = {page.page_id: page for page in candidate.pages}
        for page_id in old_pages:
            if page_id not in pages:
                return f"verification_ui_page_deleted:{page_id}", []
        additions = []
        for page_id, page in pages.items():
            old_page = old_pages.get(page_id)
            if old_page is None:
                return f"verification_ui_page_added:{page_id}", []
            old_fields = old_page.model_dump(exclude={"detection", "elements", "verification"})
            fields = page.model_dump(exclude={"detection", "elements", "verification"})
            for field in old_fields:
                if fields[field] != old_fields[field]:
                    return f"verification_ui_page_field_changed:{page_id}:{field}", []
            old_detection = old_page.detection.model_dump(exclude={"key_elements"})
            detection = page.detection.model_dump(exclude={"key_elements"})
            for field in old_detection:
                if detection[field] != old_detection[field]:
                    return f"verification_ui_detection_field_changed:{page_id}:{field}", []
            if any(key not in page.detection.key_elements for key in old_page.detection.key_elements):
                return f"verification_ui_detection_key_removed:{page_id}", []
            additions.extend(
                (page_id, "detection", None, key)
                for key in page.detection.key_elements
                if key not in old_page.detection.key_elements
            )
            old_elements = {element.element_id: element for element in old_page.elements}
            elements = {element.element_id: element for element in page.elements}
            for element_id in old_elements:
                if element_id not in elements:
                    return f"verification_ui_element_deleted:{page_id}:{element_id}", []
            for element_id, element in elements.items():
                old_element = old_elements.get(element_id)
                if old_element is None:
                    return f"verification_ui_element_added:{page_id}:{element_id}", []
                old_fields = old_element.model_dump(exclude={"locators", "verification"})
                fields = element.model_dump(exclude={"locators", "verification"})
                for field in old_fields:
                    if fields[field] != old_fields[field]:
                        return f"verification_ui_element_field_changed:{page_id}:{element_id}:{field}", []
                if any(locator not in element.locators for locator in old_element.locators):
                    return f"verification_ui_locator_removed:{page_id}:{element_id}", []
                for locator in element.locators:
                    if locator not in old_element.locators:
                        if locator.relative_offset is not None:
                            return f"verification_ui_relative_locator_added:{page_id}:{element_id}", []
                        additions.append((page_id, "locator", element_id, locator))
        return None, additions

    def _verification_valid_witnesses(self, context, records, *, facts=None):
        if facts is None:
            facts = self.trials.snapshot(context["trial_id"])["actions"]
        latest = {fact["step_id"]: action_id for action_id, fact in facts.items()}
        for action_id in latest.values():
            record = records.get(action_id)
            proofs = context["witnesses"].get(action_id, [])
            if record is None or not proofs:
                continue
            action_hash = _action_hash(record)
            for proof in proofs:
                if (
                    proof["verification"] == "confirmed"
                    and proof["method"] in {"T0", "T1", "state", "image"}
                    and proof["pending_hash"] == context["pending_hash"]
                    and proof["action_hash"] == action_hash
                    and proof["original_after"] == (record.get("after") or {}).get("observation_id")
                ):
                    yield record, proof, facts[action_id]

    def _verification_review(self, context, *, facts=None):
        """Share action facts and witnesses only within one review invocation."""
        if facts is None:
            facts = self.trials.snapshot(context["trial_id"])["actions"]
        records = self._verification_eligible_records(context)
        witnesses = list(self._verification_valid_witnesses(context, records, facts=facts))
        return _VerificationReview(facts, records, witnesses, {})

    def _verification_eligible_records(self, context):
        """Filter verified actions for UI/device trial gates and coverage displays."""
        return {
            action_id: record
            for action_id, record in self.session.actions.items()
            if record["request"].get("trial_id") == context["trial_id"]
            and record["result"].get("status") == "success"
            and record["result"].get("verification") == "confirmed"
            and is_specific_postcondition(record["request"].get("expected_change"))
            and record["result"].get("verification_scope") != "observed_change"
            and record["result"].get("verification_plan", {}).get("method") != "image_change"
            and not record["result"].get("evidence_error")
        }

    def _verification_target_gate(self, item, context, *, review=None):
        candidate = UIFile.model_validate(item["payload"]) if item["target_type"] == "ui" else None
        units = self._verification_units(item, context, candidate=candidate)
        if review is not None:
            review.units[item["target_id"]] = units
        additions = []
        if item["target_type"] == "ui" and units:
            baseline = context["uis"].get(candidate.app_id)
            if baseline is None:
                return "verification_ui_baseline_missing"
            reason, additions = self._verification_ui_delta(candidate, baseline)
            if reason is not None:
                return reason
        records = review.records if review is not None else self._verification_eligible_records(context)
        facts = review.actions if review is not None else None
        reason = self._page_metadata_gate(item, context, records, candidate=candidate, facts=facts)
        if reason is not None:
            return reason
        if item["target_type"] == "device":
            if item.get("device_id", item.get("identifier")) != self.session.device_id:
                return "verification_device_mismatch"
            if (
                not units
                or any(
                    value
                    for app in item["payload"].get("overrides", {}).values()
                    for key, value in app.items()
                    if key not in {"verification_assets", "page_t0_dump_mode", "default_t0_dump_mode"}
                )
                or any(
                    item["payload"].get(key) for key in ("device_info", "desktop_entries", "installed_apps")
                )
            ):
                return "target_type_requires_additional_verification"
        elif item["target_type"] != "ui":
            return "target_type_requires_additional_verification"
        update_plans = [
            plan
            for plan in context.get("candidate", {}).get("action_plan", [])
            if item["target_type"] == "ui"
            and plan.get("kind") == "element_update"
            and plan.get("target_id") == item["target_id"]
        ]
        if update_plans:
            if facts is None:
                facts = self.trials.snapshot(context["trial_id"])["actions"]
            for plan in update_plans:
                used = False
                for action_id, record in records.items():
                    fact = facts.get(action_id, {})
                    if fact.get("step_id") != plan["step_id"] or item["target_id"] not in fact.get(
                        "used_targets", []
                    ):
                        continue
                    request = ActionRequest.model_validate(record["request"])
                    before = Observation.model_validate(record["before"]) if record.get("before") else None
                    located = record["result"].get("resolved", {})
                    if before is None or located.get("coordinates") is None:
                        continue
                    used = self._element_update_used(
                        request,
                        request.target,
                        item,
                        located,
                        before,
                        context=context,
                        candidate=candidate,
                        archived=True,
                    )
                    if used:
                        break
                if not used:
                    return "candidate_element_update_not_used"
        if item["target_type"] == "ui":
            guard_baseline = context["uis"].get(candidate.app_id)
            guard_old_pages = {p.page_id: p for p in guard_baseline.pages} if guard_baseline else {}
            for page in candidate.pages:
                old_page = guard_old_pages.get(page.page_id)
                if page.back_guard is not None and (
                    old_page is None or page.back_guard != old_page.back_guard
                ):
                    guard_hash = hashlib.sha256(page.back_guard.model_dump_json().encode()).hexdigest()
                    if not any(
                        record.get("before", {}).get("page_id") == page.page_id
                        and record.get("preflight", {})
                        .get("diagnostics", {})
                        .get("back_guard", {})
                        .get("matched")
                        is True
                        and record["preflight"]["diagnostics"]["back_guard"].get("config_hash") == guard_hash
                        and record["request"].get("action_type") == "press_key"
                        and record["request"].get("key") == "android_back"
                        for record in records.values()
                        if record.get("before") and record.get("preflight")
                    ):
                        return "candidate_back_guard_not_used"
        if units:
            covered = set()
            witnesses = (
                review.witnesses
                if review is not None
                else list(self._verification_valid_witnesses(context, records, facts=facts))
            )
            for record, proof, facts in witnesses:
                covered.update(tuple(unit) for unit in proof["covered_units"].get(item["target_id"], []))
            if not set(units).issubset(covered):
                return "independent_verification_witness_missing"
            if item["target_type"] == "ui":
                baseline = context["uis"][candidate.app_id]
                observed = {}
                for record, proof, facts in witnesses:
                    if item["target_id"] not in facts["used_targets"] or proof["method"] not in {"T0", "T1"}:
                        continue
                    independent = Observation.model_validate(proof["observation"])
                    independent = independent.model_copy(
                        update={
                            "elements": [
                                node for node in independent.elements if node.source == proof["method"]
                            ],
                            "page_id": None,
                        }
                    )
                    page_id = identify_page(independent, baseline)
                    if page_id is not None:
                        observed.setdefault(page_id, []).append(Observation.model_validate(record["after"]))
                for page_id, kind, element_id, locator in additions:
                    if not any(
                        on_screen(node, after)
                        and locator_matches(node, locator, ocr=node.source == "T1", observation=after)
                        for after in observed.get(page_id, [])
                        for node in after.elements
                    ):
                        suffix = f":{element_id}" if element_id is not None else ""
                        return f"verification_ui_{kind}_after_unverified:{page_id}{suffix}"
                return None
        if item["target_type"] == "ui":
            baseline = context["uis"].get(candidate.app_id)
            if baseline is not None and baseline.pages:
                previous = baseline.model_dump(mode="json", exclude={"pages"})
                current = candidate.model_dump(mode="json", exclude={"pages"})
                for field in previous:
                    if current[field] != previous[field]:
                        return f"verification_ui_metadata_changed:{field}"
            old_pages = {page.page_id: page for page in baseline.pages} if baseline is not None else {}
            observed = [
                Observation.model_validate(record[phase])
                for record in records.values()
                for phase in ("before", "after")
                if record.get(phase)
                and (not candidate.app_package or record[phase].get("app_package") == candidate.app_package)
            ]
            for page in candidate.pages:
                old_page = old_pages.get(page.page_id)
                if page == old_page:
                    continue
                samples = [obs for obs in observed if identify_page(obs, candidate) == page.page_id]
                if not samples:
                    return "candidate_page_not_observed"
                old_keys = old_page.detection.key_elements if old_page is not None else []
                for key in page.detection.key_elements:
                    if key not in old_keys and not any(
                        on_screen(node, obs)
                        and locator_matches(node, key, ocr=node.source == "T1", observation=obs)
                        for obs in samples
                        for node in obs.elements
                    ):
                        return "candidate_detection_not_observed"
                old_elements = (
                    {element.element_id: element for element in old_page.elements}
                    if old_page is not None
                    else {}
                )
                for element in page.elements:
                    old_element = old_elements.get(element.element_id)
                    old_locators = old_element.locators if old_element is not None else []
                    for locator in element.locators:
                        if locator in old_locators:
                            continue
                        if not any(
                            on_screen(node, obs)
                            and locator_matches(node, locator, ocr=node.source == "T1", observation=obs)
                            for obs in samples
                            for node in obs.elements
                        ):
                            return "candidate_locator_not_observed"
        return None

    def _activate_verification_target(self, trial_id, item, context):
        key = f"{trial_id}:{item['target_id']}"
        if key in self.session.verification_persistence_dirty:
            return
        if item["target_type"] == "ui":
            ui = UIFile.model_validate(item["payload"])
            self.session.verification_ui_adjustments[ui.app_id] = ui.model_copy(deep=True)
        elif item["target_type"] == "device":
            for app_id, patch in item["payload"]["overrides"].items():
                effective = self.session.verification_device_adjustments.setdefault(
                    app_id,
                    {
                        "verification_assets": {},
                        "page_t0_dump_mode": {},
                    },
                )
                for field in ("verification_assets", "page_t0_dump_mode"):
                    effective[field].update(deepcopy(patch.get(field, {})))
                if "default_t0_dump_mode" in patch:
                    effective["default_t0_dump_mode"] = patch["default_t0_dump_mode"]
        self.session.verification_persistence_dirty[key] = {
            "trial_id": trial_id,
            "target_id": item["target_id"],
            "pending_id": context["pending_id"],
            "pending_hash": context["pending_hash"],
            "target": deepcopy(item),
        }

    def get_trial_state(self, trial_id: str) -> dict:
        """Preview coverage and commit gates without initializing context or reading devices."""
        snapshot = self.trials.snapshot(trial_id)
        stored = getattr(self, "_verification_learning_contexts", {}).get(trial_id)
        context = deepcopy(stored) if stored is not None else None
        if context is not None:
            context["trial_id"] = trial_id
        review = (
            self._verification_review(context, facts=snapshot["actions"]) if context is not None else None
        )

        def gate(item):
            if context is None:
                return "verification_context_missing"
            return self._verification_target_gate(item, context, review=review)

        result = self.trials.get_state(trial_id, before_commit=gate)
        witnesses = review.witnesses if review is not None else []
        items = {item["target_id"]: item for item in snapshot["candidate"]["targets"]}
        covered_units, uncovered_units, missing_witnesses = [], [], []
        for target in result["targets"]:
            target_id = target["target_id"]
            if review is None:
                units = {}
            elif target_id in review.units:
                units = review.units[target_id]
            else:
                units = self._verification_units(items[target_id], context)
            covered = {
                tuple(unit) for _, proof, _ in witnesses for unit in proof["covered_units"].get(target_id, [])
            }
            target["covered_units"], target["uncovered_units"] = [], []
            for unit in units:
                entry = {"target_id": target_id, "unit": list(unit)}
                if unit in covered or target["status"] == "applied":
                    target["covered_units"].append(list(unit))
                    covered_units.append(entry)
                else:
                    target["uncovered_units"].append(list(unit))
                    uncovered_units.append(entry)
            if target["uncovered_units"] or target["verification_reason"]:
                missing_witnesses.append(
                    {
                        "target_id": target_id,
                        "reason": target["verification_reason"],
                        "units": deepcopy(target["uncovered_units"]),
                    }
                )
        result.update(
            covered_units=covered_units,
            uncovered_units=uncovered_units,
            missing_witnesses=missing_witnesses,
            dependencies={target["target_id"]: target["dependencies"] for target in result["targets"]},
            session_generation=self.session.generation,
            control_state=self.session.control_state,
            action_set_hash=contract_hash(snapshot["actions"]),
        )
        return result

    def finalize_verification_trial(self, trial_id: str) -> dict:
        """Retry verified writes; retain effective overlays on both success and failure."""
        context = self._verification_context(trial_id)
        context["trial_id"] = trial_id
        snapshot = self.trials.snapshot(trial_id)
        if self.store.load_pending(context["pending_id"])["content_hash"] != context["pending_hash"]:
            raise AgentError("E_PENDING_HASH_MISMATCH", "Candidate changed before finalization")
        items = {item["target_id"]: item for item in context["candidate"]["targets"]}
        applied = {
            item["target_id"]
            for item in (snapshot["result"] or {}).get("targets", [])
            if item["status"] == "applied"
        }
        verified = set()
        reasons = {}
        for target_id in snapshot["order"]:
            item = items[target_id]
            read_set = self.trials.read_set_state(trial_id, target_id=target_id, for_commit=True)
            if target_id in applied:
                if read_set["reason"] is None:
                    verified.add(target_id)
                continue
            reason = (
                read_set["reason"]
                or self.trials.coverage_reason(trial_id, target_id)
                or self._verification_target_gate(item, context)
            )
            if reason is None and any(dep not in verified for dep in item.get("dependencies", [])):
                reason = "dependency_not_verified"
            reasons[target_id] = reason
            if reason is None:
                verified.add(target_id)
                self._activate_verification_target(trial_id, item, context)

        def after_commit(item, result):
            self.session.verification_persistence_dirty.pop(f"{trial_id}:{item['target_id']}", None)

        result = self.trials.finalize(
            trial_id,
            retry=True,
            before_commit=lambda item: reasons.get(item["target_id"]),
            after_commit=after_commit,
        )
        self.session.trial_overlays.pop(trial_id, None)
        return {
            **result,
            "verification_dirty": [
                value["target_id"]
                for value in self.session.verification_persistence_dirty.values()
                if value["trial_id"] == trial_id
            ],
        }
