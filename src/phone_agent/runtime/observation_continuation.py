"""Bounded continuation and explicit ordinary-to-trial Scene reuse."""

from copy import deepcopy
from uuid import uuid4

from pydantic import ValidationError

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import resolve_order
from phone_agent.common.models import NormalizedRegion, Observation
from phone_agent.runtime.observation import Scene
from phone_agent.runtime.observation_resources import t0_resources_compatible


class ObservationContinuationMixin:
    @staticmethod
    def _continuation_input_changed(source, state):
        stamp = source.diagnostics.get("input_stamp")
        return bool(
            stamp
            and state
            and (
                state.get("input_active") is True
                or stamp != {"epoch": state.get("epoch"), "seq": state.get("seq")}
            )
        )

    def _check_continuation_input(self, stamp):
        if stamp is not None and stamp != self._idle_stamp(self.input_snapshot()):
            raise AgentError("E_STALE_OBSERVATION", "Input changed during observation continuation")

    @staticmethod
    def _observation_layers(observation):
        diagnostics = observation.diagnostics
        layers = set(diagnostics.get("continuation", {}).get("attempted_layers", []))
        layers.update(
            item["layer"]
            for item in diagnostics.get("observation_policy", {}).get("attempts", [])
            if item.get("status") != "skipped"
        )
        if diagnostics.get("t0_attempted") or any(e.source == "T0" for e in observation.elements):
            layers.add("T0")
        if diagnostics.get("t1_attempted") or diagnostics.get("ocr_complete"):
            layers.add("T1")
        if diagnostics.get("T0") == "disabled_by_collection_policy":
            layers.discard("T0")
        return layers & {"T0", "T1"}

    async def continue_observation(
        self,
        observation_id: str,
        app_id: str,
        *,
        page_id: str | None = None,
        trial_id: str | None = None,
        region: dict | NormalizedRegion | None = None,
    ) -> Observation:
        """Add one tier in scope, or reidentify an unchanged ordinary scene in a trial."""
        if region is not None:
            try:
                region = NormalizedRegion.model_validate(region)
            except ValidationError as exc:
                raise AgentError(
                    "E_INVALID_PARAMS",
                    "region requires normalized left/top/right/bottom bounds",
                    reason="invalid_ocr_region",
                ) from exc
        async with self._execution:
            source = self.session.observations.get(observation_id)
            if source is None:
                raise AgentError(
                    "E_OBSERVATION_NOT_FOUND",
                    "Observation is absent from this session",
                    observation_id=observation_id,
                    session_id=self.session.session_id,
                )
            session, generation = self.session, self.session.generation
            scope = source.diagnostics.get("observation_scope", source.diagnostics.get("input_scope", {}))
            expected_scope = {
                "session_id": session.session_id,
                "device_id": session.device_id,
                "app_id": app_id,
                "trial_id": trial_id,
            }
            ordinary_scope = {**expected_scope, "trial_id": None}
            enter_trial = bool(trial_id) and scope == ordinary_scope
            source_scope = ordinary_scope if enter_trial else expected_scope
            if (
                scope != source_scope
                or source.diagnostics.get("input_scope", source_scope) != source_scope
                or source.diagnostics.get("device_id", session.device_id) != session.device_id
                or source.device_generation != generation
                or source.diagnostics.get("origin_eligible") is False
                or source.diagnostics.get("back_guard")
                or source.diagnostics.get("back_only_observation")
                or (page_id is not None and source.page_id not in {None, page_id})
            ):
                raise AgentError("E_STALE_OBSERVATION", "Observation continuation source scope is invalid")
            overlay = deepcopy(session.trial_overlays.get(trial_id)) if trial_id else None
            trial = self.trials.snapshot(trial_id) if trial_id else None

            def check_context():
                if self.session is not session or session.generation != generation:
                    raise AgentError("E_STALE_GENERATION", "Observation session generation changed")
                if session.control_state != "agent_active":
                    raise AgentError("E_TASK_STOPPED", "Task stopped during observation continuation")
                if trial_id:
                    current = self.trials.snapshot(trial_id)
                    if current["result"] is not None:
                        raise AgentError("E_TRIAL_CLOSED", "Observation trial is finalized")
                    if (
                        self.trials.session_id != session.session_id
                        or overlay is None
                        or session.trial_overlays.get(trial_id) != overlay
                        or current["pending_hash"] != trial["pending_hash"]
                        or current["candidate"] != trial["candidate"]
                    ):
                        raise AgentError("E_TRIAL_EXPIRED", "Observation trial context changed")

            check_context()
            ui = self._ui(app_id, trial_id)
            if source.app_package != ui.app_package and (enter_trial or source.app_package is not None):
                raise AgentError("E_STALE_OBSERVATION", "Observation belongs to another app")
            page_id = page_id or source.page_id
            if enter_trial:
                if region is not None:
                    raise AgentError(
                        "E_INVALID_PARAMS", "Enter the trial before requesting regional OCR on the new origin"
                    )
                return self._continue_into_trial(source, app_id, page_id, trial_id, check_context)
            order = resolve_order(self._override(app_id, trial_id), page_id)
            previous = self._observation_layers(source)
            if region is not None:
                return await self._continue_region(
                    source, app_id, page_id, trial_id, region, order, previous, check_context
                )
            self._last_verified_after = None
            check = self.input_reuse_check(source, trial_id=trial_id)
            if (
                t0_resources_compatible(source, self._override(app_id, trial_id), page_id)
                and all(tier in previous for tier in order if tier in {"T0", "T1"})
                and not self._continuation_input_changed(source, check["current"])
            ):
                # Do not probe a frame merely to discover there is no next tier.
                # Retain the old stamp/time: this does not certify a fresh origin.
                exhausted = source.model_copy(
                    update={
                        "observation_id": "obs_" + uuid4().hex,
                        "diagnostics": {
                            **source.diagnostics,
                            "resource_reads": {"T0": 0, "frame": 0, "T1": 0},
                            "resource_events": [],
                        },
                    }
                )
                return self._finish_continuation(
                    source,
                    exhausted,
                    order,
                    previous,
                    reused=check["matched"],
                    validation="input_stamp" if check["matched"] else "not_checked",
                )
            return await self._observe_once(
                app_id,
                trial_id,
                page_id=page_id,
                initial=source,
                purpose="continue_observation",
                check_context=check_context,
                continuation=True,
            )

    def _continue_into_trial(self, source, app_id, page_id, trial_id, check_context):
        proof = self.input_reuse_check(source)
        if not proof["matched"]:
            raise AgentError(
                "E_STALE_OBSERVATION",
                "Observe in the trial when the ordinary source lacks current input proof",
                reason="trial_source_not_current",
                needs_new_observation=True,
            )
        override = self._override(app_id, trial_id)

        def allowed_layers(page):
            order = resolve_order(override, page)
            return set(order) if t0_resources_compatible(source, override, page) else set(order) - {"T0"}

        layers = {element.source for element in source.elements} & allowed_layers(page_id) & {"T0", "T1"}
        while layers:
            scene = self._trial_scene(source, app_id, page_id, trial_id, layers, proof["current"])
            if "T1" in layers:
                ocr = scene._find_ocr_resources(source)
                parameters = scene._ocr_parameter_key()
                if (
                    ocr is None
                    or ocr.parameters[:2] != parameters[:2]
                    or {area for area, _ in ocr.crops} != scene.regions
                    or (ocr.full is not None) != scene.ocr_done
                ):
                    layers.remove("T1")
                    continue
                if ocr.parameters == parameters:
                    scene._use_ocr_resources(ocr)
                else:
                    # Existing results are evidence. The strict raw cache still
                    # belongs to the vocabulary actually used for recognition.
                    scene.base.diagnostics["trial_ocr_source_observation_id"] = source.observation_id
            observation = scene._build_observation()
            actual_page = observation.page_id or page_id
            compatible = layers & allowed_layers(actual_page)
            if compatible != layers:
                # Candidate detection may resolve to a page with a different collection policy.
                layers = compatible
                continue
            check_context()
            self._check_continuation_input(proof["input_stamp"])
            if observation.diagnostics.get("input_stamp") != proof["input_stamp"]:
                raise AgentError("E_STALE_OBSERVATION", "Input proof was interrupted during trial reuse")
            self._last_verified_after = None
            observation = self._finish_continuation(
                source,
                observation,
                resolve_order(override, actual_page),
                layers,
                reused=True,
                validation="input_stamp",
            )
            scene._remember_ocr_resources(observation)
            return observation
        raise AgentError(
            "E_PRECONDITION",
            "Observe in the trial to acquire compatible page resources",
            reason="trial_resources_incompatible",
            needs_new_observation=True,
        )

    def _trial_scene(self, source, app_id, page_id, trial_id, layers, input_state):
        # Only carry acquisition metadata. Page recognition, phase, input scope,
        # attempts and signatures belong to the new candidate view.
        keys = {
            "capture_kind",
            "app_package_source",
            "window_current_focus",
            "frame_sha256",
            "frame_reusable",
        }
        if "T0" in layers:
            keys.update({"t0_attempted", "t0_dump_mode", "tree_complete", "context_read"})
        if "T1" in layers:
            keys.update(
                {"T1", "T1_error", "ocr_complete", "ocr_regions", "ocr_attempts", "ocr_full_fallback_regions"}
            )
        diagnostics = {key: source.diagnostics[key] for key in keys if key in source.diagnostics}
        diagnostics.update(
            source_observation_id=source.observation_id, trial_source_observation_id=source.observation_id
        )
        projected = source.model_copy(
            update={
                "observation_id": "obs_" + uuid4().hex,
                "page_id": None,
                "elements": [element for element in source.elements if element.source in layers],
                "xml_ref": source.xml_ref if "T0" in layers else None,
                "diagnostics": diagnostics,
            }
        )
        scene = Scene(
            self, app_id, trial_id, page_id=page_id, phase="continue_observation", initial=projected
        )
        scene._input_start = input_state
        return scene

    async def _continue_region(
        self, source, app_id, page_id, trial_id, region, order, previous, check_context
    ):
        """Read the next or attempted T1 on its original frame without new capture."""
        next_tier = next((tier for tier in order if tier in {"T0", "T1"} and tier not in previous), None)
        if "T1" not in order or ("T1" not in previous and next_tier != "T1"):
            raise AgentError(
                "E_PRECONDITION",
                "Regional OCR requires T1 to be allowed and reached in policy order; "
                "continue earlier tiers first",
                reason="t1_not_allowed" if "T1" not in order else "earlier_tier_pending",
                configured_order=list(order),
                attempted_layers=[tier for tier in order if tier in previous],
            )
        if not callable(getattr(self.cascade.ocr_backend, "read_region_candidates", None)):
            raise AgentError(
                "E_PRECONDITION", "OCR backend has no regional reader", reason="t1_region_unavailable"
            )
        if not source.screenshot_ref:
            raise AgentError("E_IMAGE_MISSING", "Regional OCR requires the source observation image")
        if not self.input_observation_valid(source, trial_id=trial_id):
            raise AgentError(
                "E_STALE_OBSERVATION",
                "Observe the current scene before requesting regional OCR",
                reason="region_source_not_current",
                needs_new_observation=True,
            )
        stamp = source.diagnostics["input_stamp"]
        self._last_verified_after = None
        scene = Scene(self, app_id, trial_id, page_id=page_id, phase="continue_observation", initial=source)
        scene.base = source.model_copy(
            update={
                "observation_id": "obs_" + uuid4().hex,
                "diagnostics": {**source.diagnostics, "source_observation_id": source.observation_id},
            }
        )
        await scene.ensure_ocr("T1", "explicit_region", region=region, regional_retry=True)
        check_context()
        self._check_continuation_input(stamp)
        observation = await scene.observation()
        check_context()
        self._check_continuation_input(stamp)
        observation = self._finish_continuation(
            source,
            observation,
            order,
            previous,
            added=[] if "T1" in previous else ["T1"],
            reused=True,
            validation="input_stamp",
        )
        observation = observation.model_copy(
            update={
                "diagnostics": {
                    **observation.diagnostics,
                    "continuation": {
                        **observation.diagnostics["continuation"],
                        "requested_region": region.model_dump(mode="json"),
                        "refined_layer": "T1",
                    },
                }
            }
        )
        self._remember_observation(observation)
        return observation

    def _finish_continuation(
        self,
        source,
        observation,
        order,
        previous,
        *,
        added=(),
        reused=False,
        validation="not_checked",
        reset_reason=None,
    ):
        attempted = previous | set(added)
        reads = observation.diagnostics.get("resource_reads", {})
        reused_resources = []
        if reused:
            reused_resources = [tier for tier in ("T0", "T1") if tier in previous]
            if observation.screenshot_ref and not reads.get("frame"):
                reused_resources.append("frame")
        observation = observation.model_copy(
            update={
                "diagnostics": {
                    **observation.diagnostics,
                    "continuation": {
                        "source_observation_id": source.observation_id,
                        "source": source.observation_id,
                        "reused": reused,
                        "scene_reused": reused,
                        "reset": reset_reason is not None,
                        "reset_reason": reset_reason,
                        "validation": validation,
                        "scene_checked": validation in {"input_stamp", "exact_rgb_sha256"},
                        "needs_new_observation": validation == "not_checked",
                        "configured_order": list(order),
                        "attempted_layers": [tier for tier in order if tier in attempted],
                        "added_layers": list(added),
                        "skipped_layers": [
                            {
                                "layer": tier,
                                "reason": "observation_not_supported"
                                if tier == "T4"
                                else "already_attempted",
                            }
                            for tier in order
                            if tier == "T4" or tier in previous
                        ],
                        "new_resources": [resource for resource, count in reads.items() if count],
                        "reused_resources": reused_resources,
                        "failures": {
                            key: observation.diagnostics[key]
                            for key in ("T0", "T0_error", "T1", "T1_error")
                            if observation.diagnostics.get(key)
                        },
                        "exhausted": all(tier in attempted for tier in order if tier in {"T0", "T1"}),
                    },
                }
            }
        )
        self._remember_observation(observation)
        return observation
