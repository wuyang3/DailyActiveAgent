"""Execute prepared verification with read-only resources and explicit dependencies.

The caller owns action locks, delivery, stopping, learning and final archival.
Each yielded observation is retained by the caller before another read starts.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import asdict, replace
from uuid import uuid4

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import t0_read_allowed
from phone_agent.common.models import (
    NormalizedRegion,
    Observation,
)
from phone_agent.common.timing import timed
from phone_agent.perception import (
    page_fingerprint,
    verify,
)
from phone_agent.perception.fingerprints import layout_signature
from phone_agent.perception.image_change import frame_digest, verify_image_change
from phone_agent.perception.matching import matching_elements, on_screen
from phone_agent.perception.verification_image import (
    evaluate_verification_image,
    verification_conditions_match,
)
from phone_agent.perception.verify import read_mismatched_text_field
from phone_agent.runtime.observation_resources import foreign_verification_package
from phone_agent.runtime.verification import (
    for_method,
    verification_plan_record,
)


class VerificationExecutor:
    def __init__(
        self,
        *,
        get_session,
        get_observer,
        get_cascade,
        get_image_references,
        poll_interval,
        scene,
        ui,
        override,
        identify,
        source_observation,
        remember,
        fresh,
        frame_reusable,
        input_baseline_matches,
        interruptions,
        ensure_scene_layer,
    ):
        self._get_session = get_session
        self._get_observer = get_observer
        self._get_cascade = get_cascade
        self._get_image_references = get_image_references
        self.poll_interval, self.scene = poll_interval, scene
        self.ui, self.override = ui, override
        self.identify, self.source_observation = identify, source_observation
        self.remember = remember
        self.fresh, self.frame_reusable = fresh, frame_reusable
        self.input_baseline_matches = input_baseline_matches
        self.interruptions, self.ensure_scene_layer = interruptions, ensure_scene_layer

    @property
    def session(self):
        return self._get_session()

    @property
    def observer(self):
        return self._get_observer()

    @property
    def cascade(self):
        return self._get_cascade()

    @property
    def image_references(self):
        return self._get_image_references()

    def view(self, observation, prepared, trial_id=None, *, comparison_only=True):
        """Project existing evidence to the selected method without changing its archive."""
        method = prepared.method
        if method == "state" and comparison_only:
            return observation.model_copy(
                update={
                    "elements": [],
                    "page_id": None,
                    "screenshot_ref": None,
                    "xml_ref": None,
                    "diagnostics": {
                        **observation.diagnostics,
                        "origin_eligible": False,
                        "verification_method": method,
                        "verification_source_observation_id": observation.observation_id,
                    },
                }
            )
        if method not in {"T0", "T1"}:
            return observation
        elements = [e for e in observation.elements if e.source == method]
        if method == "T1" and prepared.asset is not None:
            left, top, right, bottom = prepared.asset.bounds
            elements = [
                e
                for e in elements
                if (
                    left <= e.bounds.left < e.bounds.right <= right
                    and top <= e.bounds.top < e.bounds.bottom <= bottom
                )
            ]
        diagnostics = dict(observation.diagnostics)
        for key in ("page_fingerprint", "page_source"):
            diagnostics.pop(key, None)
        diagnostics.update(
            verification_method=method, verification_source_observation_id=observation.observation_id
        )
        incomplete = (
            not elements
            or diagnostics.get(method + "_error")
            or (method == "T1" and (diagnostics.get("ocr_complete") is not True or diagnostics.get("T1")))
        )
        if comparison_only or prepared.asset is not None or incomplete:
            diagnostics["origin_eligible"] = False
        signature = (
            diagnostics.get("layout_signatures", {}).get(method, observation.layout_signature)
            if elements == observation.elements
            else layout_signature(elements)
        )
        projected = observation.model_copy(
            update={
                "elements": elements,
                "page_id": None,
                "xml_ref": observation.xml_ref if method == "T0" else None,
                "layout_signature": signature,
                "scroll_signature": diagnostics.get("scroll_signatures", {}).get(
                    method, observation.scroll_signature
                ),
                "diagnostics": diagnostics,
            }
        )
        return self.identify(projected, prepared.app_id, trial_id)

    def _binding_ui(self, binding, trial_id=None):
        """Use the same already loaded structural overrides as plan preparation."""
        ui = self.ui(binding.app_id, trial_id)
        override = self.override(binding.app_id, trial_id)
        pages = []
        for page in ui.pages:
            if page.page_id != binding.page_id:
                pages.append(page)
                continue
            elements = [
                element.model_copy(
                    update={
                        "locators": [
                            *override.locator_overrides.get(page.page_id, {}).get(element.element_id, []),
                            *element.locators,
                        ]
                    }
                )
                for element in page.elements
            ]
            pages.append(page.model_copy(update={"elements": elements}))
        return ui.model_copy(update={"pages": pages})

    def before_usable(self, prepared, observation, request):
        """Require successful fixed-source coverage and each required before field."""
        required = [b for b in prepared.bindings if b.requires_before]
        if not required:
            return True
        if prepared.method == "image_change":
            return frame_digest(observation) is not None
        if prepared.method == "state":
            return all(observation.keyboard_open is not None for _ in required)
        method = prepared.method
        if method not in {"T0", "T1"} or not observation.elements:
            return False
        if any(e.source != method for e in observation.elements):
            return False
        diagnostics = observation.diagnostics
        error = diagnostics.get(method)
        if (
            method == "T0"
            and isinstance(error, str)
            and error in {"skipped_for_frame_probe", "skipped_by_policy"}
            and diagnostics.get("t0_attempted") is True
        ):
            # capture_frame's skip marker can remain after a successful,
            # independently acquired tree enriches that frame.
            error = None
        if (
            error
            or diagnostics.get(method + "_error")
            or (method == "T1" and diagnostics.get("verification_ocr_error"))
        ):
            return False
        if method == "T0":
            actual_mode = diagnostics.get("t0_dump_mode", "normal")
            if actual_mode != prepared.dump_mode:
                return False
        full_ocr = diagnostics.get("ocr_complete") is True
        regions = []
        for values in diagnostics.get("ocr_regions", []):
            try:
                region = NormalizedRegion(
                    **dict(zip(("left", "top", "right", "bottom"), values, strict=True))
                )
            except (ValueError, TypeError):
                continue
            regions.append(
                (
                    region.left * observation.screen_width,
                    region.top * observation.screen_height,
                    region.right * observation.screen_width,
                    region.bottom * observation.screen_height,
                )
            )

        def covers(bounds):
            if not (
                0 <= bounds[0] < bounds[2] <= observation.screen_width
                and 0 <= bounds[1] < bounds[3] <= observation.screen_height
            ):
                return False
            return full_ocr or any(
                left - 1e-6 <= bounds[0] < bounds[2] <= right + 1e-6
                and top - 1e-6 <= bounds[1] < bounds[3] <= bottom + 1e-6
                for left, top, right, bottom in regions
            )

        if method == "T1" and prepared.asset is not None and not covers(prepared.asset.bounds):
            return False
        for binding in required:
            ui = self._binding_ui(binding, request.trial_id)
            if ui.app_package and observation.app_package != ui.app_package:
                return False
            if (
                binding.page_id is not None
                and observation.page_id is not None
                and observation.page_id != binding.page_id
            ):
                return False
            if binding.source.scope == "observation" and binding.expected.type == "element_absent":
                if method == "T0" and diagnostics.get("tree_complete") is False:
                    return False
                if method == "T1" and not full_ocr:
                    return False
                matches = matching_elements(
                    observation.elements,
                    binding.target,
                    [],
                    ocr=method == "T1",
                    require_enabled=False,
                    observation=observation,
                )
                if binding.target.index is not None:
                    matches = matches[binding.target.index : binding.target.index + 1]
                if not matches:
                    return False
            field = binding.expected.type == "number_delta" or (
                binding.expected.type == "changed" and request.action_type == "type_text"
            )
            if not field:
                if not any(
                    on_screen(e, observation) and (e.text or e.resource_id or e.content_desc)
                    for e in observation.elements
                ):
                    return False
                if method == "T1" and prepared.asset is None and not full_ocr:
                    return False
                continue
            target = binding.target
            page = next((p for p in ui.pages if p.page_id == binding.page_id), None)
            element = (
                next((e for e in page.elements if e.element_id == target.element_id), None) if page else None
            )
            locators = element.locators if element is not None else []
            matches = matching_elements(
                observation.elements,
                target,
                locators,
                ocr=method == "T1",
                require_enabled=False,
                observation=observation,
            )
            if target.index is not None:
                matches = matches[target.index : target.index + 1]
            if len(matches) != 1:
                return False
            if binding.expected.type == "number_delta" and not (
                matches[0].text.isascii() and matches[0].text.isdigit()
            ):
                return False
            if method == "T1":
                bounds = matches[0].bounds
                if not covers((bounds.left, bounds.top, bounds.right, bounds.bottom)):
                    return False
                if target.region is not None:
                    region = target.region
                    if not covers(
                        (
                            region.left * observation.screen_width,
                            region.top * observation.screen_height,
                            region.right * observation.screen_width,
                            region.bottom * observation.screen_height,
                        )
                    ):
                        return False
                elif not full_ocr and prepared.asset is None:
                    # A partial OCR rectangle cannot establish the uniqueness
                    # of an unconstrained field elsewhere on the screen.
                    return False
        return True

    def _before_branch_usable(self, prepared, observation, request):
        return any(
            not binding.requires_before
            or self.before_usable(
                replace(prepared, bindings=(binding,), requires_before=True), observation, request
            )
            for binding in prepared.bindings
        )

    async def prepare_before(self, prepared, before, request):
        if prepared.method == "page_policy":
            references = {}
            ready = None
            for tier in prepared.execution_order:
                if self._tier_unavailable(prepared, tier):
                    continue
                concrete = for_method(prepared, tier)
                candidate = self.view(before, concrete, request.trial_id)
                if self._before_branch_usable(concrete, candidate, request):
                    self.remember(before)
                    references[tier] = before.observation_id
                    ready = ready or before
                elif (
                    all(
                        b.source.scope == "observation" and b.expected.type == "element_absent"
                        for b in prepared.bindings
                    )
                    and (
                        tier == "T0"
                        and candidate.diagnostics.get("tree_complete") is not False
                        and any(e.source == "T0" for e in candidate.elements)
                        or tier == "T1"
                        and candidate.diagnostics.get("ocr_complete") is True
                    )
                    and not candidate.diagnostics.get(tier)
                    and not candidate.diagnostics.get(tier + "_error")
                ):
                    # A complete immutable before read that lacks the marker
                    # cannot improve by collecting the same layer again.
                    continue
                elif tier == "T0":
                    if not t0_read_allowed(self.override(prepared.app_id, request.trial_id), before.page_id):
                        continue
                    try:
                        candidate = await self.prepare_before(concrete, before, request)
                    except AgentError as exc:
                        if exc.code != "E_PRECONDITION":
                            raise
                    except (OSError, ValueError):
                        pass
                    else:
                        self.remember(candidate)
                        references[tier] = candidate.observation_id
                        ready = ready or candidate
                elif before.screenshot_ref:
                    if ready is not None:
                        # A later OCR fallback can parse the immutable image.
                        self.remember(before)
                        references[tier] = before.observation_id
                    else:
                        candidate = await self.fixed_observation(
                            concrete,
                            before,
                            request.trial_id,
                            phase="verification_before",
                            initial=before,
                        )
                        if self.before_usable(concrete, candidate, request):
                            self.remember(candidate)
                            references[tier] = candidate.observation_id
                            ready = candidate
            if ready is None:
                raise AgentError(
                    "E_PRECONDITION",
                    "No policy layer has a before baseline",
                    reason="verification_before_unavailable",
                )
            baseline = ready.model_copy(
                update={
                    "observation_id": "obs_" + uuid4().hex,
                    "diagnostics": {
                        **ready.diagnostics,
                        "origin_eligible": False,
                        "verification_before_layers": references,
                    },
                }
            )
            self.remember(baseline)
            return baseline
        baseline = self.view(before, prepared, request.trial_id)
        if self.before_usable(prepared, baseline, request):
            return baseline
        if prepared.method != "state":
            baseline = await self.fixed_observation(
                prepared, before, request.trial_id, phase="verification_before"
            )
            self.fresh(before, baseline, check_layout=False, check_page_state=False)
            if before.keyboard_open != baseline.keyboard_open or (
                before.page_id is not None
                and baseline.page_id is not None
                and before.page_id != baseline.page_id
            ):
                raise AgentError(
                    "E_STALE_OBSERVATION", "Context changed while collecting the verification baseline"
                )
            if self.before_usable(prepared, baseline, request):
                return baseline
        raise AgentError(
            "E_PRECONDITION",
            "The fixed method cannot establish its required before baseline",
            reason="verification_before_unavailable",
            method=prepared.method,
            binding={
                "app_id": prepared.app_id,
                "page_id": prepared.page_id,
                "element_id": prepared.element_id,
            },
        )

    def comparison_before(self, prepared, before, baseline, request):
        """Prefer the actual preflight baseline when its fixed evidence is sufficient."""
        if prepared.method == "page_policy":
            if not prepared.requires_before:
                return before
            references, ready = {}, False
            previous = baseline.diagnostics.get("verification_before_layers", {}) if baseline else {}
            same_input = baseline is not None and self.input_baseline_matches(
                before, baseline, request.trial_id
            )
            for tier in prepared.execution_order:
                if self._tier_unavailable(prepared, tier):
                    continue
                concrete = for_method(prepared, tier)
                source = before
                current = self.view(source, concrete, request.trial_id)
                usable = self._before_branch_usable(concrete, current, request)
                if not usable:
                    old = self.session.observations.get(previous.get(tier))
                    if old is not None and (
                        same_input
                        and old.diagnostics.get("input_stamp") == before.diagnostics.get("input_stamp")
                        and old.diagnostics.get("input_scope") == before.diagnostics.get("input_scope")
                        or old.observation_id == before.observation_id
                        or tier == "T1"
                        and before.screenshot_ref
                        and old.screenshot_ref
                        and (
                            before.screenshot_ref == old.screenshot_ref
                            or self.frame_reusable(before)
                            and self.frame_reusable(old)
                            and before.diagnostics["frame_sha256"] == old.diagnostics["frame_sha256"]
                        )
                    ):
                        self.fresh(before, old, check_layout=False, check_page_state=False)
                        if before.keyboard_open != old.keyboard_open or (
                            before.page_id is not None
                            and old.page_id is not None
                            and before.page_id != old.page_id
                        ):
                            raise AgentError(
                                "E_STALE_OBSERVATION",
                                "The verification baseline context differs from preflight",
                            )
                        view = self.view(old, concrete, request.trial_id)
                        if self._before_branch_usable(concrete, view, request):
                            source, usable = old, True
                if usable:
                    self.remember(source)
                    references[tier] = source.observation_id
                    ready = True
                elif tier == "T1" and before.screenshot_ref:
                    # An actual preflight image may be parsed only if the
                    # postcondition later needs T1. Never retain an old image
                    # just because the native action target stayed in place.
                    self.remember(before)
                    references[tier] = before.observation_id
            if not ready:
                raise AgentError(
                    "E_PRECONDITION",
                    "The preflight observation lacks a valid comparison baseline",
                    reason="verification_before_unavailable",
                )
            comparison = before.model_copy(
                update={
                    "observation_id": "obs_" + uuid4().hex,
                    "diagnostics": {
                        **before.diagnostics,
                        "origin_eligible": False,
                        "verification_before_layers": references,
                    },
                }
            )
            self.remember(comparison)
            return comparison
        current = self.view(before, prepared, request.trial_id)
        if not prepared.requires_before or self.before_usable(prepared, current, request):
            return current
        if baseline is None:
            return current
        self.fresh(before, baseline, check_layout=False, check_page_state=False)
        if (
            before.keyboard_open != baseline.keyboard_open
            or before.diagnostics.get("input_stamp") != baseline.diagnostics.get("input_stamp")
            or (
                before.page_id is not None
                and baseline.page_id is not None
                and before.page_id != baseline.page_id
            )
            or (before.image_hash and baseline.image_hash and before.image_hash != baseline.image_hash)
        ):
            raise AgentError(
                "E_STALE_OBSERVATION", "The fixed verification baseline no longer covers preflight"
            )
        return baseline

    async def fixed_observation(self, prepared, before, trial_id=None, *, phase="verify", initial=None):
        """Acquire the prepared method only; no locating-order dispatch here."""
        method = prepared.method
        if method == "state":
            reader = getattr(self.observer, "read_state", None)
            if not callable(reader):
                raise AgentError("E_PRECONDITION", "State collector is unavailable")
            with timed("runtime.observe.state"):
                state = await asyncio.to_thread(reader, prepared.spec.params.field)
            identity = "obs_" + uuid4().hex
            observation = Observation(
                observation_id=identity,
                captured_at=state.captured_at,
                screen_width=before.screen_width,
                screen_height=before.screen_height,
                orientation=before.orientation,
                app_package=state.app_package,
                keyboard_open=state.keyboard_open,
                layout_signature="state:"
                + hashlib.sha256(repr((state.app_package, state.keyboard_open)).encode()).hexdigest(),
                device_generation=self.session.generation,
                diagnostics={
                    **state.diagnostics,
                    "capture_kind": "state",
                    "phase": phase,
                    "origin_eligible": False,
                    "verification_method": method,
                    "resource_reads": {"T0": 0, "frame": 0, "T1": 0, "state": 1},
                },
            )
            self.remember(observation)
            return observation
        scene = self.scene(
            prepared.app_id,
            trial_id,
            page_id=prepared.page_id,
            element_id=prepared.element_id,
            phase=phase,
            fixed_method=method,
            initial=initial,
        )
        if initial is not None:
            # Scene validates the registered source and inherits its exact stamp
            # before this comparison-specific view receives its own identity.
            scene.base = initial.model_copy(
                update={
                    "observation_id": "obs_" + uuid4().hex,
                    "diagnostics": {
                        **initial.diagnostics,
                        "source_observation_id": initial.observation_id,
                    },
                }
            )
        if method == "T0":
            await scene.ensure_tree("T0", "postcondition")
        elif method == "T1":
            region = None
            if prepared.asset is not None:
                left, top, right, bottom = prepared.asset.bounds
                condition = prepared.asset.conditions
                region = NormalizedRegion(
                    left=left / condition.screen_width,
                    top=top / condition.screen_height,
                    right=right / condition.screen_width,
                    bottom=bottom / condition.screen_height,
                )
            await scene.ensure_ocr("T1", "postcondition", region=region)
        elif method in {"image", "image_change"}:
            await scene.ensure_frame(method, "postcondition")
        else:
            raise AgentError("E_PRECONDITION", "Verification method is not executable", method=method)
        observation = await scene.observation()
        if method in {"T0", "T1"}:
            observation = self.view(observation, prepared, trial_id, comparison_only=phase != "verify")
            self.remember(observation)
        return observation

    async def observe(
        self,
        request,
        before,
        ui,
        app_id,
        expected,
        prepared,
        *,
        after=None,
        deadline=None,
        policy_state=None,
    ):
        if prepared.method == "page_policy":
            return await self._observe_policy(
                request, before, ui, app_id, expected, prepared, deadline, policy_state
            )
        if after is None:
            after = await self.fixed_observation(prepared, before, request.trial_id)
        before = self.view(before, prepared, request.trial_id)
        if prepared.method == "image_change":
            verification = verify_image_change(before, after, ui.app_package)
            after = after.model_copy(
                update={
                    "diagnostics": {
                        **after.diagnostics,
                        "verification_method": "image_change",
                        "verification_scope": "observed_change",
                    }
                }
            )
            self.remember(after)
            return after, verification
        if prepared.method == "image":
            decisions = []
            proofs = []
            for binding in prepared.bindings:
                page = next(p for p in ui.pages if p.page_id == binding.page_id)
                with timed("runtime.verification.image"):
                    proof = evaluate_verification_image(
                        binding.expected,
                        after,
                        binding.asset,
                        app_id=binding.app_id,
                        page=page,
                        element_id=binding.element_id,
                        app_package=ui.app_package,
                        device_id=self.session.device_id,
                        prepared_reference=(
                            self.image_references.get(binding.asset)
                            if binding.asset.comparison.mode == "structure"
                            else None
                        ),
                    )
                decisions.append(proof.verification)
                proofs.append({"binding": binding.page_id, **asdict(proof)})
                if proof.verification == "confirmed":
                    after = after.model_copy(
                        update={
                            "page_id": page.page_id,
                            "diagnostics": {
                                **after.diagnostics,
                                "page_fingerprint": page_fingerprint(page),
                                "page_source": "verification_image",
                            },
                        }
                    )
            verification = (
                "confirmed"
                if "confirmed" in decisions
                else "suspected_noop"
                if all(d == "suspected_noop" for d in decisions)
                else "unverifiable"
            )
            after = after.model_copy(
                update={
                    "diagnostics": {
                        **after.diagnostics,
                        "verification_method": "image",
                        "verification_image": proofs,
                    }
                }
            )
            self.remember(after)
            return after, verification
        if prepared.method == "T1" and prepared.asset is not None:
            if not all(
                verification_conditions_match(
                    binding.asset.conditions,
                    after,
                    next(p for p in ui.pages if p.page_id == binding.page_id),
                    app_package=ui.app_package,
                    device_id=self.session.device_id,
                )
                for binding in prepared.bindings
            ):
                return after, "unverifiable"
        # Each leaf has its own concrete binding. A compound predicate shares
        # one acquisition, while the original result semantics stay intact.
        decisions = []
        for binding in prepared.bindings:
            binding_ui = self._binding_ui(binding, request.trial_id)
            binding_request = request.model_copy(update={"target": binding.target})
            bound_expected = binding.expected
            if (
                bound_expected.target is not None
                or bound_expected.type
                in {"element_present", "element_absent", "element_focused", "text_equals", "number_delta"}
                or (bound_expected.type == "changed" and request.action_type == "type_text")
            ):
                bound_expected = bound_expected.model_copy(update={"target": binding.target})
            field_region = self._text_region(binding)
            regional_ocr = field_region is not None and list(field_region.model_dump().values()) in (
                after.diagnostics.get("ocr_regions", [])
            )
            complete_observation = binding.source.scope != "observation" or (
                after.app_package == binding_ui.app_package
                and not after.diagnostics.get(prepared.method)
                and not after.diagnostics.get(prepared.method + "_error")
                and (
                    prepared.method == "T0"
                    and after.diagnostics.get("tree_complete") is not False
                    or prepared.method == "T1"
                    and (after.diagnostics.get("ocr_complete") is True or regional_ocr)
                )
            )
            if not complete_observation:
                decisions.append("unverifiable")
            elif binding.requires_before and not self.before_usable(
                replace(prepared, bindings=(binding,), requires_before=True), before, request
            ):
                decisions.append("unverifiable")
            else:
                decisions.append(verify(bound_expected, before, after, binding_request, binding_ui))
        verification = (
            "confirmed"
            if "confirmed" in decisions
            else "suspected_noop"
            if all(d == "suspected_noop" for d in decisions)
            else "unverifiable"
        )
        return after, verification

    @staticmethod
    def _text_region(binding):
        if (
            binding.source.scope == "observation"
            and binding.expected.type in {"text_equals", "text_present"}
            and binding.expected.has_field_target
        ):
            return binding.target.region
        return None

    def _tier_unavailable(self, prepared, tier):
        if tier == "T1":
            backend = self.cascade.ocr_backend
            if backend is None and callable(getattr(self.observer, "read_tree", None)):
                return "verification_ocr_unavailable"
            if prepared.asset is not None and not callable(getattr(backend, "read_region_candidates", None)):
                return "verification_region_unavailable"
        return None

    def _foreign_result(self, observation, prepared, tier, package, attempts):
        attempts.append(
            {"method": tier, "reason": "foreground_app_changed", "observation_id": observation.observation_id}
        )
        observation = observation.model_copy(
            update={
                "diagnostics": {
                    **observation.diagnostics,
                    "verification_policy": {
                        "configured_order": list(prepared.configured_order),
                        "execution_order": list(prepared.execution_order),
                        "skipped_layers": [list(item) for item in prepared.skipped_layers],
                        "actual_method": None,
                        "attempts": attempts,
                        "foreign_app_package": package,
                    },
                },
            }
        )
        self.remember(observation)
        return observation, "unverifiable"

    async def _observe_policy(
        self,
        request,
        before,
        ui,
        app_id,
        expected,
        prepared,
        deadline,
        policy_state=None,
        *,
        scene=None,
        protect_unknown_t0=False,
    ):
        if prepared.branches:
            return await self._observe_any(
                request, before, ui, app_id, expected, prepared, deadline, policy_state
            )
        policy_state = {} if policy_state is None else policy_state
        cached_baselines = policy_state.setdefault("baselines", {})
        scene = scene or self.scene(app_id, request.trial_id, page_id=prepared.page_id, phase="verify")
        scene.page_id = prepared.page_id
        # An explicit cross-App destination page may legitimately take time
        # to appear. Short-circuit only predicates scoped to the source App.
        required_package = ui.app_package if before.app_package == ui.app_package else None
        attempts = []
        final, decision = None, "unverifiable"
        tiers = (policy_state["method"],) if policy_state.get("method") else prepared.execution_order
        for tier in tiers:
            if attempts and expected.timeout_ms > 0 and deadline is not None and time.monotonic() >= deadline:
                break
            unavailable = self._tier_unavailable(prepared, tier)
            if unavailable:
                attempts.append({"method": tier, "reason": unavailable})
                continue
            if tier == "T0" and scene.base is not None:
                current = await scene.observation()
                if current.page_id is None and protect_unknown_t0:
                    attempts.append({"method": tier, "reason": "destination_t0_permission_unknown"})
                    break
                if current.page_id is not None and not t0_read_allowed(
                    self.override(app_id, request.trial_id), current.page_id
                ):
                    attempts.append({"method": tier, "reason": "actual_page_t0_forbidden"})
                    break
            concrete = for_method(prepared, tier)
            field_region = (
                self._text_region(concrete.bindings[0])
                if tier == "T1" and len(concrete.bindings) == 1
                else None
            )
            baseline = before
            parse_before = None
            if prepared.requires_before:
                reference = before.diagnostics.get("verification_before_layers", {}).get(tier)
                source = cached_baselines.get(tier) or (
                    self.session.observations.get(reference) if reference else None
                )
                if source is None:
                    attempts.append({"method": tier, "reason": "before_unavailable"})
                    continue
                baseline = self.view(source, concrete, request.trial_id)
                if not self.before_usable(concrete, baseline, request):
                    if tier == "T1" and source.screenshot_ref:
                        parse_before = source
                    if parse_before is None and not self._before_branch_usable(concrete, baseline, request):
                        attempts.append({"method": tier, "reason": "before_unavailable"})
                        continue
                cached_baselines[tier] = baseline
            if tier == "T1" and concrete.asset is not None:
                left, top, right, bottom = concrete.asset.bounds
                conditions = concrete.asset.conditions
                region = NormalizedRegion(
                    left=left / conditions.screen_width,
                    top=top / conditions.screen_height,
                    right=right / conditions.screen_width,
                    bottom=bottom / conditions.screen_height,
                )
                await scene.ensure_ocr(
                    tier, "postcondition", region=region, required_package=required_package
                )
            elif field_region is not None:
                await scene.ensure_ocr(
                    tier, "postcondition", region=field_region, required_package=required_package
                )
            else:
                await self.ensure_scene_layer(scene, tier, "postcondition", ocr_package=required_package)
            raw = await scene.observation()
            package = foreign_verification_package(raw, required_package)
            if package:
                return self._foreign_result(raw, prepared, tier, package, attempts)
            if raw.page_id is None and not raw.screenshot_ref:
                await scene.ensure_frame("image", "verification_diagnostic")
                raw = await scene.observation()
            selected = self.source_observation(raw, {tier}, app_id, request.trial_id)
            selected = self.view(selected, concrete, request.trial_id, comparison_only=False)
            checked, decision = await self.observe(
                request, baseline, ui, app_id, expected, concrete, after=selected
            )
            if (
                decision == "unverifiable"
                and field_region is not None
                and not raw.diagnostics.get("ocr_complete")
                and not self.interruptions(raw, app_id, request.trial_id)
                and (deadline is None or time.monotonic() < deadline)
            ):
                await scene.ensure_full_ocr_for_region(field_region)
                raw = await scene.observation()
                selected = self.source_observation(raw, {tier}, app_id, request.trial_id)
                selected = self.view(selected, concrete, request.trial_id, comparison_only=False)
                checked, decision = await self.observe(
                    request, baseline, ui, app_id, expected, concrete, after=selected
                )
            if (
                decision != "confirmed"
                and parse_before is not None
                and not self.interruptions(raw, app_id, request.trial_id)
            ):
                baseline = await self.fixed_observation(
                    concrete,
                    parse_before,
                    request.trial_id,
                    phase="verification_before",
                    initial=parse_before,
                )
                cached_baselines[tier] = baseline
                checked, decision = await self.observe(
                    request, baseline, ui, app_id, expected, concrete, after=selected
                )
            attempts.append(
                {
                    "method": tier,
                    "verification": decision,
                    "observation_id": checked.observation_id,
                    "resource_reads": dict(scene.reads),
                }
            )
            pending = (
                decision == "suspected_noop"
                and checked.page_id == before.page_id
                and any(
                    binding.expected.type == "page_id" and binding.expected.value != checked.page_id
                    for binding in prepared.bindings
                )
            )
            field_mismatch = None
            if decision == "suspected_noop" and expected.type != "any_of" and len(concrete.bindings) == 1:
                binding = concrete.bindings[0]
                field = read_mismatched_text_field(
                    binding.expected,
                    binding.target,
                    before,
                    checked,
                    self._binding_ui(binding, request.trial_id),
                )
                if field is not None:
                    field_mismatch = {
                        "page_id": checked.page_id,
                        "target": binding.target.model_dump(mode="json", exclude_none=True),
                        "text": field.text,
                        "content_desc": field.content_desc,
                        "source": tier,
                    }
            final = raw.model_copy(
                update={
                    "observation_id": "obs_" + uuid4().hex,
                    "page_id": checked.page_id,
                    "diagnostics": {
                        **raw.diagnostics,
                        "verification_method": tier,
                        "verification_selected_observation_id": checked.observation_id,
                        "page_source": checked.diagnostics.get("page_source"),
                        "page_fingerprint": checked.diagnostics.get("page_fingerprint"),
                        "verification_policy": {
                            "configured_order": list(prepared.configured_order),
                            "execution_order": list(prepared.execution_order),
                            "skipped_layers": [list(item) for item in prepared.skipped_layers],
                            "actual_method": tier,
                            "attempts": [dict(attempt) for attempt in attempts],
                            "reliable_mismatch": decision == "suspected_noop" and not pending,
                            "pending": pending,
                            **({"field_mismatch": field_mismatch} if field_mismatch is not None else {}),
                        },
                    },
                }
            )
            self.remember(final)
            if decision in {"confirmed", "suspected_noop"} or self.interruptions(
                final, app_id, request.trial_id
            ):
                break
        if final is None:
            raw = await scene.observation()
            final = raw.model_copy(
                update={
                    "observation_id": "obs_" + uuid4().hex,
                    "diagnostics": {
                        **raw.diagnostics,
                        "verification_policy": {
                            "configured_order": list(prepared.configured_order),
                            "execution_order": list(prepared.execution_order),
                            "skipped_layers": [list(item) for item in prepared.skipped_layers],
                            "actual_method": None,
                            "attempts": [dict(attempt) for attempt in attempts],
                            "reliable_mismatch": False,
                            "pending": False,
                        },
                    },
                }
            )
            self.remember(final)
        if final.diagnostics.get("verification_policy", {}).get("actual_method"):
            policy_state["method"] = final.diagnostics["verification_policy"]["actual_method"]
        return final, decision

    async def _observe_any(
        self, request, before, ui, app_id, expected, prepared, deadline, policy_state=None
    ):
        """Evaluate destination plans over one resource scene and one deadline."""
        policy_state = {} if policy_state is None else policy_state
        states = policy_state.setdefault("branches", {})
        scene = self.scene(app_id, request.trial_id, phase="verify")
        ordered = sorted(enumerate(prepared.branches), key=lambda pair: pair[1].bindings[0].allowed_t0)
        protect_t0 = any(not branch.bindings[0].allowed_t0 for branch in prepared.branches)
        attempts, outcomes, observations = [], [], []
        final, winner = None, None
        for index, branch in ordered:
            if outcomes and expected.timeout_ms > 0 and deadline is not None and time.monotonic() >= deadline:
                break
            leaf_expected = branch.bindings[0].expected.model_copy(update={"timeout_ms": expected.timeout_ms})
            reads_before = dict(scene.reads)
            final, decision = await self._observe_policy(
                request,
                before,
                ui,
                app_id,
                leaf_expected,
                branch,
                deadline,
                states.setdefault(index, {}),
                scene=scene,
                protect_unknown_t0=protect_t0,
            )
            detail = final.diagnostics["verification_policy"]
            observations.append(final)
            attempts.extend({**attempt, "branch_index": index} for attempt in detail["attempts"])
            outcomes.append(
                {
                    "branch_index": index,
                    "verification": decision,
                    "observation_id": final.observation_id,
                    "actual_method": detail.get("actual_method"),
                    "pending": detail.get("pending", False),
                    "resource_reads": {key: scene.reads[key] - reads_before[key] for key in scene.reads},
                }
            )
            if decision == "confirmed":
                winner = index
                break
            if detail.get("foreign_app_package") or self.interruptions(final, app_id, request.trial_id):
                break
        complete = len(outcomes) == len(prepared.branches)
        mismatch = complete and all(outcome["verification"] == "suspected_noop" for outcome in outcomes)
        pending = mismatch and any(outcome["pending"] for outcome in outcomes)
        decision = "confirmed" if winner is not None else "suspected_noop" if mismatch else "unverifiable"
        if final is None:
            final = await scene.observation()
        policy = {
            "configured_order": [],
            "execution_order": [],
            "skipped_layers": [],
            "actual_method": final.diagnostics.get("verification_policy", {}).get("actual_method"),
            "actual_branch": winner,
            "attempts": attempts,
            "branch_results": outcomes,
            "reliable_mismatch": mismatch and not pending,
            "pending": pending,
        }
        foreign_package = final.diagnostics.get("verification_policy", {}).get("foreign_app_package")
        if foreign_package:
            policy["foreign_app_package"] = foreign_package
        final = final.model_copy(update={"diagnostics": {**final.diagnostics, "verification_policy": policy}})
        # The final branch is the formal after; preserve earlier branches under
        # their own IDs so every branch_results source survives session teardown.
        policy_state["branch_observations"] = [value.model_dump(mode="json") for value in observations[:-1]]
        self.remember(final)
        return final, decision

    def prepare_plan(self, prepared, result):
        if prepared.method == "page_policy":
            unavailable = [
                self._tier_unavailable(branch, tier)
                for branch in (prepared.branches or (prepared,))
                for tier in branch.execution_order
            ]
            if all(unavailable):
                raise AgentError(
                    "E_PRECONDITION",
                    "No page policy verification collector is available",
                    reason=unavailable[0],
                    execution_order=list(prepared.execution_order),
                )
        if prepared.method == "state" and not callable(getattr(self.observer, "read_state", None)):
            raise AgentError("E_PRECONDITION", "State collector is unavailable")
        result["verification_plan"] = verification_plan_record(prepared)
        if prepared.method == "image":
            with timed("runtime.verification.image_reference_prepare"):
                result["verification_plan"]["image_references"] = [
                    self.image_references.prepare(binding.asset)
                    for binding in prepared.bindings
                    if binding.asset.comparison.mode == "structure"
                ]

    async def updates(self, request, before, expected, prepared, *, app_id, deadline, policy_state):
        """Yield each acquired result before checking whether another poll is needed."""
        while True:
            with timed("runtime.observe.after"):
                after, verification = await self.observe(
                    request,
                    before,
                    self.ui(app_id, request.trial_id),
                    app_id,
                    expected,
                    prepared,
                    deadline=deadline,
                    policy_state=policy_state,
                )
            yield after, verification
            policy_result = after.diagnostics.get("verification_policy", {})
            if (
                verification == "confirmed"
                or self.interruptions(after, app_id, request.trial_id)
                or policy_result.get("foreign_app_package")
                or policy_result.get("reliable_mismatch")
                or time.monotonic() >= deadline
            ):
                return
            with timed("runtime.verification_wait"):
                await asyncio.sleep(self.poll_interval())
