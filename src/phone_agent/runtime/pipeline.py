from __future__ import annotations

import asyncio
import hashlib
import random
import re
import time
from contextlib import ExitStack
from uuid import uuid4

from phone_agent.common.action_validation import (
    summarize_ambiguous_candidates,
    validate_action_request,
    validate_knowledge_target,
)
from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import resolve, resolve_order, resolve_t0_dump_mode, t0_read_allowed
from phone_agent.common.models import (
    ActionRequest,
    AppOverride,
    ExpectedChange,
    LearningUpdate,
    Locator,
    Observation,
    Target,
    UiElement,
    UIFile,
)
from phone_agent.common.read_deadline import (
    ReadDeadlineError,
    limit_reads,
    validate_observation_timeout_ms,
)
from phone_agent.common.timing import TimingRecorder, timed
from phone_agent.config import AppConfig
from phone_agent.device.mapping import content_rectangle, map_point
from phone_agent.perception import (
    Cascade,
    identify_page,
    page_fingerprint,
)
from phone_agent.perception.back_guard import evaluate_back_guard, evaluate_back_semantics
from phone_agent.perception.cascade import condition_mismatches
from phone_agent.perception.fingerprints import PageRecognition, layout_signature
from phone_agent.perception.image_guards import evaluate_image_guards
from phone_agent.perception.matching import locator_matches, matching_elements
from phone_agent.perception.scene_semantics import evaluate_scene_semantics
from phone_agent.runtime.action_batch import ActionBatchMixin
from phone_agent.runtime.app_context import resolve_observation_app, snapshot_app_identities
from phone_agent.runtime.coordinate_learning import CoordinateLearner
from phone_agent.runtime.image_references import ImageReferenceCache
from phone_agent.runtime.input_reuse import InputReuseMixin, same_observation
from phone_agent.runtime.interruption import InterruptionMixin
from phone_agent.runtime.observation import Scene
from phone_agent.runtime.observation_continuation import ObservationContinuationMixin
from phone_agent.runtime.session import Session
from phone_agent.runtime.t0_semantics import T0SemanticMixin
from phone_agent.runtime.trials import TrialManager
from phone_agent.runtime.verification import (
    is_specific_postcondition,
    prepare_verification,
)
from phone_agent.runtime.verification_execution import VerificationExecutor
from phone_agent.runtime.verification_learning import VerificationLearningMixin


def _window_mapping_record(window):
    return {
        "reused": window.reused,
        "screenshot_ref": str(window.screenshot_path),
        "canvas_width": window.width,
        "canvas_height": window.height,
        "bounds": dict(window.bounds),
    }


def _mapped_points(window, observation, config, x, y, end):
    width, height = observation.screen_width, observation.screen_height
    content = content_rectangle(
        window.width,
        window.height,
        width,
        height,
        config.content_rect,
        borderless=config.borderless,
        calibration=config.content_calibration,
        bounds=window.bounds,
    )
    return map_point(x, y, width, height, content), (map_point(*end, width, height, content) if end else None)


def _action_record(request, result, sources, verification_observations, baselines):
    """Freeze each observation role independently for the existing Evidence contract."""
    return {
        "request": request.model_dump(mode="json"),
        "result": result,
        **{
            role: observation.model_dump(mode="json") if observation else None
            for role, observation in sources.items()
        },
        "verification_observations": verification_observations,
        "verification_baselines": {
            tier: observation.model_dump(mode="json") for tier, observation in baselines.items()
        },
    }


class Runtime(
    ActionBatchMixin,
    ObservationContinuationMixin,
    InputReuseMixin,
    InterruptionMixin,
    T0SemanticMixin,
    VerificationLearningMixin,
):
    def __init__(
        self, config: AppConfig, store, observer, driver, device_id: str, cascade=None, *, input_monitor=None
    ):
        self.config, self.store, self.observer, self.driver = config, store, observer, driver
        self.session = Session(device_id, store.load_device(device_id))
        self.session.app_identities, self.session.app_identity_diagnostics = snapshot_app_identities(store)
        self.cascade = cascade or Cascade()
        self._execution = asyncio.Lock()
        self._dispatch = asyncio.Lock()
        self._last_dispatch = 0.0
        self._handed_off: set[tuple] = set()
        self.trials = TrialManager(store, self.session.session_id)
        self.learning = CoordinateLearner(
            store, ui=self._ui, override=self._override, needs_pointer=self._needs_pointer
        )
        self._last_verified_after: tuple[str, str | None, bool, Observation] | None = None
        self._image_references = ImageReferenceCache(store.root)
        self.input_monitor = input_monitor
        self.verification = self._create_verification_executor()

    def _create_verification_executor(self):
        return VerificationExecutor(
            get_session=lambda: self.session,
            get_observer=lambda: self.observer,
            get_cascade=lambda: self.cascade,
            get_image_references=lambda: self._image_references,
            poll_interval=lambda: self.config.runtime.verification_poll_ms / 1000,
            scene=lambda *args, **kwargs: Scene(self, *args, **kwargs),
            ui=self._ui,
            override=self._override,
            identify=self._identify_observation,
            source_observation=self._source_observation,
            remember=self._remember_observation,
            fresh=self._fresh,
            frame_reusable=self._frame_reusable,
            input_baseline_matches=self._input_baseline_matches,
            interruptions=self._interruptions,
            ensure_scene_layer=self._ensure_scene_layer,
        )

    def _ui(self, app_id: str, trial_id: str | None = None) -> UIFile:
        if app_id not in self.session.ui_cache:
            self.session.ui_cache[app_id] = self.store.load_app_ui(app_id).model_copy(deep=True)
        baseline = getattr(self.session, "verification_ui_adjustments", {}).get(
            app_id, self.session.ui_cache[app_id]
        )
        if trial_id:
            if trial_id not in self.session.trial_overlays:
                raise AgentError("E_TRIAL", "Trial does not belong to this session")
            value = baseline.model_dump(mode="json")
            pages = {page["page_id"]: page for page in value["pages"]}
            for item in self.session.trial_overlays[trial_id]:
                if item.get("target_type") == "ui" and item.get("app_id") == app_id:
                    payload = item["payload"]
                    for removed_page_id in item.get("removed_page_ids", []):
                        pages.pop(removed_page_id, None)
                    for page in payload.get("pages", []):
                        pages[page["page_id"]] = page
                    if payload.get("app_package"):
                        value["app_package"] = payload["app_package"]
            return UIFile.model_validate({**value, "pages": list(pages.values())})
        return baseline

    def has_page_verification(self, app_id: str, page_id: str) -> bool:
        """Read configured page verification from the loaded, verified snapshot only.

        Validated session adjustments take precedence over the baseline. Pending
        trial candidates are excluded; action preparation still checks whether a
        configured plan is applicable. This query performs no loading or I/O.
        """
        ui = self.session.verification_ui_adjustments.get(app_id, self.session.ui_cache.get(app_id))
        return ui is not None and any(
            page.page_id == page_id and page.verification is not None for page in ui.pages
        )

    def get_page_t0_dump_mode(self, app_id: str, page_id: str) -> str:
        """Read the effective verified session mode, excluding pending trials and I/O."""
        return resolve_t0_dump_mode(self._override(app_id), page_id)

    def _override(self, app_id: str, trial_id: str | None = None) -> AppOverride:
        if app_id in self.session.effective_adjustments:
            value = self.session.effective_adjustments[app_id]
        elif app_id in self.session.device_config.overrides:
            value = self.session.device_config.overrides[app_id]
        else:
            value = AppOverride()
        verification_overlay = getattr(self.session, "verification_device_adjustments", {}).get(app_id, {})
        if verification_overlay:
            data = value.model_dump(mode="json")
            for key in ("verification_assets", "page_t0_dump_mode"):
                data[key].update(verification_overlay.get(key, {}))
            if "default_t0_dump_mode" in verification_overlay:
                data["default_t0_dump_mode"] = verification_overlay["default_t0_dump_mode"]
            value = AppOverride.model_validate(data)
        # Device candidates can override structural locators, never coordinates.
        if trial_id:
            for item in self.session.trial_overlays.get(trial_id, []):
                if item.get("target_type") == "device":
                    payload = item["payload"].get("overrides", {}).get(app_id)
                    if payload:
                        data = value.model_dump(mode="json")
                        for key in ("locator_policy", "locator_overrides"):
                            for page_id, entries in payload.get(key, {}).items():
                                data[key].setdefault(page_id, {}).update(entries)
                        for key in ("verification_assets", "page_t0_dump_mode"):
                            data[key].update(payload.get(key, {}))
                        if "default_t0_dump_mode" in payload:
                            data["default_t0_dump_mode"] = payload["default_t0_dump_mode"]
                        value = AppOverride.model_validate(data)
        return value

    async def capture_frame(self, app_id: str | None = None) -> Observation:
        """Archive one phone frame and context, without a tree or OCR read."""
        self._last_verified_after = None
        scene = Scene(self, app_id, phase="screenshot", fixed_method="image")
        await scene.ensure_frame("image", "screenshot")
        return await scene.observation()

    async def observe(
        self,
        app_id: str | None = None,
        trial_id: str | None = None,
        *,
        force_ocr: bool = False,
        page_id: str | None = None,
        element_id: str | None = None,
        initial: Observation | None = None,
        accept=None,
        purpose: str = "inspect",
        timeout_ms: int = 0,
        retry_if=None,
    ) -> Observation:
        """Read once by default; poll fresh scenes within an explicit readiness budget.

        Navigation also bounds the reads in each scene. Business readiness
        allows a started scene to finish its configured order.
        Input continuity permits initial resource reuse but cannot prove that an
        asynchronous business response has finished loading.
        """
        validate_observation_timeout_ms(timeout_ms, label="Observation timeout_ms")
        if timeout_ms == 0:
            return await self._observe_once(
                app_id,
                trial_id,
                force_ocr=force_ocr,
                page_id=page_id,
                element_id=element_id,
                initial=initial,
                accept=accept,
                purpose=purpose,
                check_context=lambda: None,
            )

        from copy import deepcopy

        started = time.monotonic()
        deadline = started + timeout_ms / 1000
        session, generation = self.session, self.session.generation
        overlay = deepcopy(session.trial_overlays.get(trial_id)) if trial_id else None
        trial = self.trials.snapshot(trial_id) if trial_id else None

        def check_context():
            if self.session is not session or session.generation != generation:
                raise AgentError("E_STALE_GENERATION", "Observation session generation changed")
            if session.control_state != "agent_active":
                raise AgentError("E_TASK_STOPPED", "Task stopped during observation")
            if trial_id:
                if self.trials.session_id != session.session_id or overlay is None:
                    raise AgentError("E_TRIAL_NOT_FOUND", "Observation trial is no longer active")
                current = self.trials.snapshot(trial_id)
                if current["result"] is not None:
                    raise AgentError("E_TRIAL_CLOSED", "Observation trial is finalized")
                if (
                    session.trial_overlays.get(trial_id) != overlay
                    or current["pending_hash"] != trial["pending_hash"]
                    or current["candidate"] != trial["candidate"]
                ):
                    raise AgentError("E_TRIAL_EXPIRED", "Observation trial context changed")

        attempts = []
        reads = {"T0": 0, "frame": 0, "T1": 0}
        observation = None
        while True:
            check_context()
            remaining = deadline - time.monotonic() if purpose == "navigation" else None
            try:
                async with limit_reads(remaining):
                    candidate = await self._observe_once(
                        app_id,
                        trial_id,
                        force_ocr=force_ocr,
                        page_id=page_id,
                        element_id=element_id,
                        initial=initial,
                        accept=accept,
                        purpose=purpose,
                        check_context=check_context,
                    )
            except ReadDeadlineError:
                check_context()
                if observation is None:
                    raise
                break
            observation = candidate
            check_context()
            accepted = bool(accept(observation) if accept is not None else observation.elements)
            # Decide on a new Scene only after this entire configured order.
            # Partial facts must not suppress an allowed fallback tier.
            retry_eligible = not accepted and (retry_if is None or bool(retry_if(observation)))
            resources = observation.diagnostics.get("resource_reads", {})
            for resource in reads:
                reads[resource] += resources.get(resource, 0)
            attempts.append(
                {
                    "observation_id": observation.observation_id,
                    "screenshot_ref": observation.screenshot_ref,
                    "xml_ref": observation.xml_ref,
                    "captured_at": observation.captured_at,
                    "accepted": accepted,
                    "retry_eligible": retry_eligible,
                    "elapsed_ms": (time.monotonic() - started) * 1000,
                    "attempts": observation.diagnostics["observation_policy"]["attempts"],
                    "resource_reads": dict(resources),
                    "resource_events": observation.diagnostics.get("resource_events", []),
                }
            )
            observation = observation.model_copy(
                update={
                    "diagnostics": {
                        **observation.diagnostics,
                        "business_readiness": {
                            "timeout_ms": timeout_ms,
                            "elapsed_ms": (time.monotonic() - started) * 1000,
                            "ready": accepted or not retry_eligible,
                            "retry_eligible": retry_eligible,
                            "attempts": list(attempts),
                            "resource_reads": dict(reads),
                        },
                    }
                }
            )
            self._remember_observation(observation)
            remaining = deadline - time.monotonic()
            scope_changed = (
                page_id is not None and observation.page_id is not None and observation.page_id != page_id
            ) or (
                app_id is not None
                and observation.app_package is not None
                and observation.app_package != self._ui(app_id, trial_id).app_package
            )
            if not retry_eligible or remaining <= 0 or scope_changed:
                return observation
            await asyncio.sleep(min(self.config.runtime.verification_poll_ms / 1000, remaining))
            check_context()
            if time.monotonic() >= deadline:
                break
            # Deliberately discard the previous Scene's frame/tree/OCR even if
            # the input sequence is unchanged while the app is loading data.
            initial = None
        observation = observation.model_copy(
            update={
                "diagnostics": {
                    **observation.diagnostics,
                    "business_readiness": {
                        **observation.diagnostics["business_readiness"],
                        "elapsed_ms": (time.monotonic() - started) * 1000,
                    },
                }
            }
        )
        self._remember_observation(observation)
        return observation

    async def _observe_once(
        self,
        app_id: str | None = None,
        trial_id: str | None = None,
        *,
        force_ocr: bool = False,
        page_id: str | None = None,
        element_id: str | None = None,
        initial: Observation | None = None,
        accept=None,
        purpose: str = "inspect",
        check_context,
        continuation: bool = False,
    ) -> Observation:
        app_id, app_context = await resolve_observation_app(self, app_id, trial_id, initial)
        check_context()
        self._last_verified_after = None
        source = initial
        reused_source = False
        reset_reason = "input_or_frame_proof_unavailable"
        if continuation and self._continuation_input_changed(source, self.input_snapshot()):
            initial = None
            reset_reason = "input_changed"
        collection_compatible = initial is not None and (
            initial.diagnostics.get("t0_allowed")
            == t0_read_allowed(self._override(app_id, trial_id), page_id)
            or (continuation and not any(e.source == "T0" for e in initial.elements))
        )
        if initial is not None and not collection_compatible:
            reset_reason = "collection_policy_changed"
        scene = Scene(self, app_id, trial_id, page_id=page_id, element_id=element_id, phase=purpose)
        reuse_probe = None
        if initial is not None and self.input_observation_valid(initial, trial_id=trial_id):
            scope = initial.diagnostics.get("input_scope", {})
            navigation_rebind = bool(
                purpose == "navigation"
                and app_id
                and initial.app_package == self._ui(app_id, trial_id).app_package
                and not initial.elements
                and not initial.diagnostics.get("back_guard")
            )
            if (scope.get("app_id") == app_id and collection_compatible) or navigation_rebind:
                scene = Scene(
                    self,
                    app_id,
                    trial_id,
                    page_id=page_id,
                    element_id=element_id,
                    phase=purpose,
                    initial=initial,
                )
                if navigation_rebind:
                    scene.base = initial.model_copy(
                        update={
                            "observation_id": "obs_" + uuid4().hex,
                            "page_id": None,
                            "diagnostics": {
                                **initial.diagnostics,
                                "source_observation_id": initial.observation_id,
                            },
                        }
                    )
                reused_source = True
                initial = None
        if initial is not None and app_id is not None:
            registered = self.session.observations.get(initial.observation_id)
            if (
                registered is not None
                and same_observation(registered, initial)
                and initial.device_generation == self.session.generation
                and initial.diagnostics.get("origin_eligible") is not False
                and not initial.diagnostics.get("back_guard")
                and self._frame_reusable(initial)
                and collection_compatible
            ):
                await scene.ensure_frame("state", purpose)
                check_context()
                probe = await scene.observation()
                check_context()
                reset_reason = "frame_or_context_changed"
                fields = ("screen_width", "screen_height", "orientation", "app_package", "keyboard_open")
                if (
                    self._frame_reusable(probe)
                    and all(getattr(initial, key) == getattr(probe, key) for key in fields)
                    and initial.diagnostics["frame_sha256"] == probe.diagnostics["frame_sha256"]
                ):
                    reuse_probe = probe
                    reused_source = True
                    reused = probe.model_copy(
                        update={
                            "elements": initial.elements,
                            "xml_ref": initial.xml_ref,
                            "captured_at": initial.captured_at,
                            "page_id": initial.page_id,
                            "layout_signature": initial.layout_signature,
                            "scroll_signature": initial.scroll_signature,
                            "diagnostics": {
                                **initial.diagnostics,
                                **probe.diagnostics,
                                "layout_source": initial.diagnostics.get("layout_source"),
                                "layout_signatures": initial.diagnostics.get("layout_signatures", {}),
                                "scroll_signatures": initial.diagnostics.get("scroll_signatures", {}),
                                "ocr_complete": initial.diagnostics.get("ocr_complete", False),
                                "ocr_regions": initial.diagnostics.get("ocr_regions", []),
                                "t0_attempted": initial.diagnostics.get("t0_attempted", False),
                                "observation_reuse": {
                                    "from_observation_id": initial.observation_id,
                                    "method": "exact_rgb_sha256",
                                    "checked_at": probe.captured_at,
                                    "check_observation_id": probe.observation_id,
                                },
                            },
                        }
                    )
                    self._remember_observation(reused)
                    scene = Scene(
                        self,
                        app_id,
                        trial_id,
                        page_id=page_id,
                        element_id=element_id,
                        phase=purpose,
                        initial=reused,
                    )
        order = resolve_order(self._override(app_id, trial_id), page_id) if app_id else ["T0", "T1"]
        previous = self._observation_layers(source) & set(order) if continuation and reused_source else set()
        if scene.tree_mode_changed:
            previous.discard("T0")
        if continuation and reused_source:
            # Enrichment gets its own identity; keep the registered source and
            # its original input interval immutable, including failed tiers.
            scene.base = scene.base.model_copy(update={"observation_id": "obs_" + uuid4().hex})
            scene.tree_done = scene.tree_done or "T0" in previous
            scene.ocr_done = scene.ocr_done or "T1" in previous
        continuity_stamp = (
            scene.base.diagnostics.get("input_stamp") if continuation and reused_source else None
        )
        reached = set(previous)
        observation = None
        attempts = []
        # A complete valid initial may already contain the needed later tier.
        # Check it before acquiring any missing earlier resource.
        available = {e.source for e in [*scene.native, *scene.ocr]} & set(order) if scene.base else set()
        if available and accept is not None and not force_ocr and not continuation:
            current = self._source_observation(await scene.observation(), available, app_id, trial_id)
            check_context()
            if accept(current):
                observation = current
                attempts = [{"layer": tier, "status": "accepted"} for tier in order if tier in available]
        for tier in order if observation is None else []:
            check_context()
            if continuation:
                self._check_continuation_input(continuity_stamp)
            if tier not in {"T0", "T1"}:
                attempts.append({"layer": tier, "status": "skipped", "reason": "observation_not_supported"})
                continue
            if continuation and tier in previous:
                attempts.append({"layer": tier, "status": "skipped", "reason": "already_attempted"})
                continue
            await self._ensure_scene_layer(scene, tier, purpose)
            check_context()
            if continuation:
                self._check_continuation_input(continuity_stamp)
            reached.add(tier)
            observation = self._source_observation(await scene.observation(), reached, app_id, trial_id)
            check_context()
            usable = any(e.source == tier for e in observation.elements)
            accepted = usable and (accept(observation) if accept is not None else bool(observation.elements))
            attempts.append({"layer": tier, "status": "accepted" if accepted else "insufficient"})
            if continuation or (accepted and not force_ocr):
                break
        if force_ocr and "T1" not in reached:
            await scene.ensure_ocr("T1", purpose)
            check_context()
            reached.add("T1")
            observation = self._source_observation(await scene.observation(), reached, app_id, trial_id)
        if observation is None:
            await scene.ensure_frame("inspect", purpose)
            check_context()
            observation = await scene.observation()
        if observation.page_id is None and not observation.screenshot_ref:
            await scene.ensure_frame("image", "unknown_page")
            observation = self._source_observation(await scene.observation(), reached, app_id, trial_id)
        check_context()
        if reuse_probe is not None:
            # The RGB reuse probe preceded the final Scene; account for its
            # actual frame read as well as any subsequent resource enrichment.
            observation = observation.model_copy(
                update={
                    "diagnostics": {
                        **observation.diagnostics,
                        "resource_reads": {
                            key: value + reuse_probe.diagnostics.get("resource_reads", {}).get(key, 0)
                            for key, value in observation.diagnostics.get("resource_reads", {}).items()
                        },
                        "resource_events": [
                            *reuse_probe.diagnostics.get("resource_events", []),
                            *observation.diagnostics.get("resource_events", []),
                        ],
                    }
                }
            )
        observation = observation.model_copy(
            update={
                "diagnostics": {
                    **observation.diagnostics,
                    "app_context": app_context,
                    **(
                        {
                            "resource_reads": {
                                **observation.diagnostics.get("resource_reads", {}),
                                "state": observation.diagnostics.get("resource_reads", {}).get("state", 0)
                                + app_context["state_reads"],
                            }
                        }
                        if app_context["state_reads"]
                        else {}
                    ),
                    "observation_policy": {
                        "purpose": purpose,
                        "page_id": page_id,
                        "configured_order": list(order),
                        "attempts": attempts,
                    },
                }
            }
        )
        if continuation:
            observation = self._finish_continuation(
                source,
                observation,
                order,
                previous,
                added=[item["layer"] for item in attempts if item["status"] != "skipped"],
                reused=reused_source,
                validation="exact_rgb_sha256"
                if reuse_probe is not None
                else "input_stamp"
                if reused_source
                else "failed",
                reset_reason=None if reused_source else reset_reason,
            )
        self._remember_observation(observation)
        return observation

    async def _ensure_scene_layer(self, scene, tier, purpose, *, ocr_package=None):
        try:
            if tier == "T0":
                await scene.ensure_tree(tier, purpose)
            else:
                await scene.ensure_ocr(tier, purpose, required_package=ocr_package)
        except (AgentError, OSError, ValueError) as exc:
            if tier == "T0":
                scene.tree_done = True
                scene.native = []
                scene.tree_diagnostics["T0_error"] = str(exc)
            else:
                scene.ocr_done = True
                scene.ocr = []
                scene.tree_diagnostics["T1_error"] = str(exc)
            scene.event(tier, tier, purpose=purpose, status="error")

    def _source_observation(self, original, sources, app_id, trial_id=None):
        """Register actual resource provenance without changing the source snapshot."""
        elements = [element for element in original.elements if element.source in sources]
        source = "T0" if any(e.source == "T0" for e in elements) else "T1" if elements else None
        diagnostics = {**original.diagnostics, "source_observation_id": original.observation_id}
        if source:
            diagnostics["layout_source"] = source
        signatures = {
            tier: layout_signature([e for e in elements if e.source == tier])
            for tier in sources
            if any(e.source == tier for e in elements)
        }
        diagnostics["layout_signatures"] = signatures
        diagnostics["scroll_signatures"] = {
            tier: original.diagnostics.get("scroll_signatures", {}).get(tier) for tier in signatures
        }
        result = original.model_copy(
            update={
                "observation_id": "obs_" + uuid4().hex,
                "elements": elements,
                "xml_ref": original.xml_ref if "T0" in sources else None,
                "layout_signature": signatures.get(source),
                "scroll_signature": diagnostics["scroll_signatures"].get(source),
                "diagnostics": diagnostics,
            }
        )
        if app_id:
            result = self._identify_observation(result, app_id, trial_id)
        self._remember_observation(result)
        return result

    async def locate_element(self, request: ActionRequest) -> tuple[Observation, dict, Target]:
        """Locate through Scene and retain the final evidence used by the matcher."""
        async with self._execution:
            self._precheck_knowledge_target(request)
            self._last_verified_after = None
            initial = self.latest_input_observation(
                request.target.app_id, request.target.page_id, request.trial_id
            )
            scene = Scene(
                self,
                request.target.app_id,
                request.trial_id,
                page_id=request.target.page_id,
                element_id=request.target.element_id,
                initial=initial,
            )
            return await self._locate_scene(request, scene, self._ui(request.target.app_id, request.trial_id))

    def archive_supplemental_observation(
        self, action_id: str, observation: Observation, source_observation_id: str, purpose: str
    ) -> str:
        """Archive an already collected follow-up without replacing action evidence."""
        record = self.session.actions.get(action_id)
        stored = self.session.observations.get(observation.observation_id)
        if (
            not record
            or record["result"].get("status") != "success"
            or record["result"].get("observations", {}).get("after") != source_observation_id
            or stored is None
            or stored.model_dump() != observation.model_dump()
            or observation.device_generation != self.session.generation
            or not purpose.strip()
        ):
            raise AgentError(
                "E_EVIDENCE_BINDING",
                "Supplemental observation must bind an existing successful action and session observation",
                action_id=action_id,
                observation_id=observation.observation_id,
            )
        return self.store.write_evidence(
            self.session.session_id,
            "supplemental_observation",
            {
                "action_id": action_id,
                "source_observation_id": source_observation_id,
                "purpose": purpose,
                "observation": observation.model_dump(mode="json"),
            },
        )

    def _identify_observation(self, observation, app_id, trial_id=None):
        observation = observation.model_copy(
            update={"diagnostics": {**observation.diagnostics, "device_id": self.session.device_id}}
        )
        if app_id:
            ui = self._ui(app_id, trial_id)
            detection = PageRecognition(observation, ui)
            matches = detection.matches
            interruptions = [
                {"page_id": page.page_id, "kind": page.interruption}
                for page in matches
                if page.interruption is not None
            ]
            if (
                not interruptions
                and len(matches) > 1
                and matches[0].detection.priority == matches[1].detection.priority
            ):
                raise AgentError(
                    "E_AMBIGUOUS_PAGE",
                    "Multiple page fingerprints have equal priority",
                    page_detection=detection.explain(),
                )
            actual_page = detection.page_id
            diagnostics = dict(observation.diagnostics)
            diagnostics.pop("interruptions", None)
            if interruptions:
                diagnostics["interruptions"] = interruptions
            page = next((p for p in ui.pages if p.page_id == actual_page), None)
            if page:
                diagnostics["page_fingerprint"] = page_fingerprint(page)
                diagnostics.pop("page_detection", None)
            elif observation.elements:
                diagnostics["page_detection"] = detection.explain()
            observation = observation.model_copy(update={"page_id": actual_page, "diagnostics": diagnostics})
            include_t0 = t0_read_allowed(self._override(app_id, trial_id), actual_page or None)
            observation = observation.model_copy(
                update={"diagnostics": {**observation.diagnostics, "t0_allowed": include_t0}}
            )
        return observation

    def _remember_observation(self, observation: Observation):
        self.session.observations[observation.observation_id] = observation
        # Keep bounded in-process evidence for origin checks. Persisted artifacts remain.
        while len(self.session.observations) > 256:
            self.session.observations.pop(next(iter(self.session.observations)))

    @staticmethod
    def _needs_pointer(request: ActionRequest) -> bool:
        return request.action_type != "press_key" and (
            request.action_type != "type_text" or request.focus_first
        )

    @staticmethod
    def _semantic_request(request: ActionRequest) -> bool:
        return (
            request.action_type in {"tap", "long_press", "type_text"}
            and request.target.coordinates is None
            and bool(request.target.element_id or request.target.text)
        )

    def _reusable_before(self, request: ActionRequest, cached) -> Observation | None:
        if not cached:
            return None
        app_id, trial_id, include_t0, observation = cached
        input_valid = self.input_observation_valid(observation, trial_id=request.trial_id)
        if not self._semantic_request(request) and not input_valid:
            return None
        if (
            app_id != request.target.app_id
            or trial_id != request.trial_id
            or (not observation.page_id and not (request.origin is not None and input_valid))
            or observation.page_id != request.target.page_id
            or observation.device_generation != self.session.generation
            or (request.origin is not None and request.origin.observation_id != observation.observation_id)
            or not (
                self.input_observation_valid(observation, trial_id=request.trial_id)
                or (
                    self._frame_reusable(observation)
                    and callable(getattr(self.observer, "capture_frame", None))
                )
            )
        ):
            return None
        current_t0 = t0_read_allowed(self._override(app_id, trial_id), request.target.page_id)
        return observation if include_t0 == current_t0 else None

    @staticmethod
    def _frame_reusable(observation: Observation) -> bool:
        digest = observation.diagnostics.get("frame_sha256")
        return (
            observation.diagnostics.get("frame_reusable") is True
            and isinstance(digest, str)
            and len(digest) == 64
            and observation.app_package is not None
            and observation.keyboard_open is not None
        )

    def _back_guard_page(self, request, before):
        target = request.target
        if (
            request.action_type != "press_key"
            or request.key != "android_back"
            or request.origin is not None
            or target.coordinates is not None
            or target.element_id
            or target.text
            or target.relative_offset is not None
            or target.region is not None
            or target.index is not None
            or not before.page_id
            or before.page_id != target.page_id
            or before.diagnostics.get("back_guard")
        ):
            return None
        ui = self._ui(target.app_id, request.trial_id)
        page = next((p for p in ui.pages if p.page_id == before.page_id), None)
        if page is None or page.back_guard is None:
            return None

        def transition(expected):
            if expected is None:
                return False
            if expected.type == "any_of":
                return bool(expected.alternatives) and all(transition(e) for e in expected.alternatives)
            if expected.type == "page_id":
                return expected.value != before.page_id and any(p.page_id == expected.value for p in ui.pages)
            if expected.type == "keyboard_state":
                return before.keyboard_open is not None and before.keyboard_open != (expected.value == "open")
            return False

        return page if transition(request.expected_change) else None

    @staticmethod
    def _focus_identity(observation):
        value = observation.diagnostics.get("window_current_focus", "")
        if not isinstance(value, str):
            return None
        active = re.findall(r"mCurrentFocus\s*=\s*Window\{([^}\n]+)\}", value)
        if len(active) != 1 or not observation.app_package:
            return None
        return active[0] if f" {observation.app_package}/" in active[0] else None

    def _back_context_matches(self, before, current, page, app_id, trial_id):
        ui = self._ui(app_id, trial_id)
        fields = ("screen_width", "screen_height", "orientation", "app_package", "keyboard_open")
        focus = self._focus_identity(before)
        return (
            self._frame_reusable(before)
            and self._frame_reusable(current)
            and before.app_package == ui.app_package
            and before.keyboard_open is not None
            and before.device_generation == current.device_generation == self.session.generation
            and all(getattr(before, field) == getattr(current, field) for field in fields)
            and current.page_id in {None, before.page_id}
            and before.diagnostics.get("page_fingerprint") == page_fingerprint(page)
            and focus is not None
            and focus == self._focus_identity(current)
        )

    async def _back_preflight(self, request, before, page):
        attempts = []
        for _ in range(page.back_guard.max_frame_probes):
            scene = Scene(
                self,
                request.target.app_id,
                request.trial_id,
                page_id=before.page_id,
                phase="preflight",
            )
            await scene.ensure_frame("key", "back_guard")
            current = await scene.observation()
            context = self._back_context_matches(
                before, current, page, request.target.app_id, request.trial_id
            )
            with timed("runtime.back_guard"):
                proof = (
                    evaluate_back_guard(before, current, page)
                    if context
                    else {"matched": False, "reason": "context_or_focus_mismatch"}
                )
            attempts.append({"observation": current.model_dump(mode="json"), "comparison": proof})
            if proof["matched"] or proof["reason"] != "outside_regions_changed":
                break
        proof = {**proof, "method": "exact_rgb"}
        if (
            not proof["matched"]
            and proof["reason"] == "outside_regions_changed"
            and page.back_guard.semantic_fallback
        ):
            rgb_comparison = dict(proof)
            for tier in resolve_order(
                self._override(request.target.app_id, request.trial_id), before.page_id
            ):
                if tier == "T4":
                    continue
                if tier == "T0":
                    await scene.ensure_tree(tier, "back_semantics")
                elif tier == "T1":
                    await scene.ensure_ocr(tier, "back_semantics")
                current = await scene.observation()
                if not self._back_context_matches(
                    before, current, page, request.target.app_id, request.trial_id
                ):
                    proof = {**proof, "matched": False, "reason": "context_or_focus_mismatch"}
                    break
                semantic = evaluate_back_semantics(before, current, page, tier)
                proof = {
                    **proof,
                    **semantic,
                    "method": "semantic_" + tier,
                    "rgb_comparison": rgb_comparison,
                    "semantic_observation": current.model_dump(mode="json"),
                }
                if semantic["matched"]:
                    break
        proof = {
            **proof,
            "from_observation_id": before.observation_id,
            "current_observation_id": current.observation_id,
            "config_hash": hashlib.sha256(page.back_guard.model_dump_json().encode()).hexdigest(),
            "scope": "back_preflight",
            "frame_probes": attempts,
        }
        if proof["matched"]:
            regions = page.back_guard.ignored_regions
            base_elements = current.elements if proof["method"].startswith("semantic_") else before.elements
            elements = [
                e
                for e in base_elements
                if not any(
                    e.bounds.left < r.right * before.screen_width
                    and e.bounds.right > r.left * before.screen_width
                    and e.bounds.top < r.bottom * before.screen_height
                    and e.bounds.bottom > r.top * before.screen_height
                    for r in regions
                )
            ]
            from phone_agent.perception.fingerprints import layout_signature

            current = current.model_copy(
                update={
                    "elements": elements,
                    "page_id": before.page_id,
                    "layout_signature": layout_signature(elements),
                    "scroll_signature": None,
                    "xml_ref": None,
                }
            )
        current = current.model_copy(
            update={
                "diagnostics": {
                    **current.diagnostics,
                    "back_guard": proof,
                    "origin_eligible": False,
                    "t0_allowed": before.diagnostics.get("t0_allowed"),
                    "page_fingerprint": before.diagnostics.get("page_fingerprint"),
                }
            }
        )
        self._remember_observation(current)
        return current

    async def _preflight_observe(self, request, before, located) -> Observation:
        if self.input_observation_valid(before, trial_id=request.trial_id):
            return before
        page = self._back_guard_page(request, before)
        if page is not None:
            return await self._back_preflight(request, before, page)
        native_baseline = (
            located.get("layer") == "T1"
            and before.diagnostics.get("layout_source") == "T0"
            and any(element.source == "T0" for element in before.elements)
        )
        probe_eligible = (
            self._semantic_request(request) and before.page_id is not None and self._frame_reusable(before)
        )
        scene = Scene(
            self,
            request.target.app_id,
            request.trial_id,
            page_id=request.target.page_id,
            element_id=request.target.element_id,
            phase="preflight",
        )
        probe, probe_error = None, None
        if probe_eligible:
            try:
                with timed("runtime.observe.frame_probe"):
                    await scene.ensure_frame(located.get("layer", "state"), "preflight")
                probe = await scene.observation()
            except (AgentError, OSError, ValueError) as exc:
                probe_error = str(exc)
                scene = Scene(
                    self,
                    request.target.app_id,
                    request.trial_id,
                    page_id=request.target.page_id,
                    element_id=request.target.element_id,
                    phase="preflight",
                )
        fields = ("screen_width", "screen_height", "orientation", "app_package", "keyboard_open")
        if (
            probe is not None
            and before.page_id
            and self._frame_reusable(before)
            and self._frame_reusable(probe)
            # A matching frame can retain OCR, but it cannot make old native
            # fields current after input. The tree can update ahead of pixels.
            and not (
                any(element.source == "T0" for element in before.elements)
                and before.diagnostics.get("input_stamp") != probe.diagnostics.get("input_stamp")
            )
            and before.device_generation == probe.device_generation
            and all(getattr(before, key) == getattr(probe, key) for key in fields)
            and probe.diagnostics["frame_sha256"] == before.diagnostics["frame_sha256"]
        ):
            current = scene.reuse_semantics(before, probe)
            self._remember_observation(current)
            return current
        if located.get("layer") == "T4":
            return await self._prepare_t4(
                scene,
                request.target,
                self._resolved(request.target, request.trial_id),
                self._ui(request.target.app_id, request.trial_id),
            )
        if located.get("layer") == "T0":
            await scene.ensure_tree("T0", "preflight")
        elif located.get("layer") == "T1":
            if native_baseline:
                # A mixed before may locate through OCR while retaining native
                # primary signatures. Reacquire that baseline; _fresh stays strict.
                await scene.ensure_tree("T0", "freshness_baseline")
            await scene.ensure_ocr("T1", "preflight")
            if callable(getattr(self.cascade.ocr_backend, "read_region_candidates", None)):
                for region in self._offset_ocr_regions(request.target, request.trial_id):
                    await scene.ensure_ocr("T1", "preflight", region=region, regional_retry=True)
        elif request.origin:
            original = self.session.observations.get(request.origin.observation_id)
            order = resolve_order(
                self._override(request.target.app_id, request.trial_id), request.target.page_id
            )
            if original and any(e.source == "T0" for e in original.elements) and "T0" in order:
                await scene.ensure_tree("origin", "preflight")
            if original and any(e.source == "T1" for e in original.elements) and "T1" in order:
                await scene.ensure_ocr("T1", "preflight")
        elif request.action_type in {"swipe", "scroll"} or (
            request.action_type == "press_key" and request.key not in {"android_home", "android_recents"}
        ):
            order = resolve_order(
                self._override(request.target.app_id, request.trial_id), request.target.page_id
            )
            for tier in order:
                if tier == "T0":
                    await scene.ensure_tree(tier, "preflight")
                elif tier == "T1":
                    await scene.ensure_ocr(tier, "preflight")
                else:
                    continue
                if (await scene.observation()).page_id is not None:
                    break
        await self._origin_resources(request, scene, located)
        current = await scene.observation()
        if native_baseline:
            current = current.model_copy(
                update={
                    "diagnostics": {
                        **current.diagnostics,
                        "freshness_baseline": {
                            "observation_id": before.observation_id,
                            "signature_source": "T0",
                            "available": any(element.source == "T0" for element in current.elements),
                        },
                    }
                }
            )
        if probe is not None or probe_error:
            fallback = (
                {"observation_id": probe.observation_id, "status": "changed"}
                if probe
                else {
                    "status": "error",
                    "message": probe_error,
                }
            )
            current = current.model_copy(
                update={
                    "diagnostics": {
                        **current.diagnostics,
                        "frame_probe_fallback": fallback,
                    }
                }
            )
        self._remember_observation(current)
        return current

    def _check_session(self, request: ActionRequest):
        if self.session.recording_active:
            raise AgentError("E_RECORDING_ACTIVE", "Finish recording before submitting Agent actions")
        if self.session.control_state != "agent_active":
            raise AgentError("E_TASK_STOPPED", "Task is stopped; start a new session after user handling")
        if request.session_id and request.session_id != self.session.session_id:
            raise AgentError("E_STALE_GENERATION", "Request belongs to an ended session")
        if request.session_generation is not None and request.session_generation != self.session.generation:
            raise AgentError("E_STALE_GENERATION", "Request generation is stale")

    async def stop(self) -> dict:
        async with self._dispatch:
            self._last_verified_after = None
            self.session.control_state = "needs_takeover"
            self.session.generation += 1
            if self.input_monitor is not None:
                self.input_monitor.stop()
        return self.get_task_state()

    @staticmethod
    def _fresh(
        original: Observation,
        current: Observation,
        *,
        check_layout: bool = True,
        check_page_state: bool = True,
    ):
        fields = [
            "screen_width",
            "screen_height",
            "orientation",
            "app_package",
        ]
        if check_page_state:
            fields.extend(("page_id", "keyboard_open"))
        source = original.diagnostics.get("layout_source")

        def signatures(observation, key):
            value = observation.diagnostics.get(key)
            return value if isinstance(value, dict) else {}

        old_signatures = signatures(original, "layout_signatures")
        new_signatures = signatures(current, "layout_signatures")
        layered = check_layout and source in {"T0", "T1"} and bool(old_signatures.get(source))
        if check_layout and not layered:
            fields.extend(("scroll_signature", "layout_signature"))
        changed = [name for name in fields if getattr(original, name) != getattr(current, name)]
        if layered:
            old_layout = old_signatures.get(source)
            new_layout = new_signatures.get(source)
            old_scroll = signatures(original, "scroll_signatures").get(source)
            new_scroll = signatures(current, "scroll_signatures").get(source)
            if not any(e.source == source for e in current.elements) or not new_layout:
                changed.append("signature_source")
            else:
                if old_scroll != new_scroll or (
                    source == current.diagnostics.get("layout_source")
                    and original.scroll_signature != current.scroll_signature
                ):
                    changed.append("scroll_signature")
                if old_layout != new_layout:
                    changed.append("layout_signature")
        if check_layout and (not original.elements or original.keyboard_open is None):
            if not original.image_hash or original.image_hash != current.image_hash:
                changed.append("image_hash")
        if changed:
            proof = None
            if (
                changed == ["layout_signature"]
                and check_page_state
                and original.app_package
                and original.page_id
                and original.keyboard_open is not None
                and current.keyboard_open is not None
                and original.device_generation == current.device_generation
                and original.device_generation > 0
                and original.diagnostics.get("device_id")
                and original.diagnostics.get("device_id") == current.diagnostics.get("device_id")
                and all(
                    observation.elements
                    and all(element.source == "T1" for element in observation.elements)
                    and observation.layout_signature
                    and observation.screenshot_ref
                    and observation.diagnostics.get("layout_source") == "T1"
                    and observation.diagnostics.get("ocr_complete") is True
                    and observation.diagnostics.get("ocr_regions") == []
                    and observation.diagnostics.get("origin_eligible") is not False
                    and not observation.diagnostics.get("back_guard")
                    and not observation.diagnostics.get("T1")
                    and not observation.diagnostics.get("T1_error")
                    and isinstance(observation.diagnostics.get("layout_signatures"), dict)
                    and observation.diagnostics.get("layout_signatures", {}).get("T1")
                    == observation.layout_signature
                    for observation in (original, current)
                )
            ):
                proof = {
                    **evaluate_scene_semantics(original, current, "T1", ignored_regions=()),
                    "method": "pure_t1_scene",
                    "original_observation_id": original.observation_id,
                    "current_observation_id": current.observation_id,
                    "signature_source": "T1",
                    "original_layout_signature": original.layout_signature,
                    "current_layout_signature": current.layout_signature,
                    "ignored_regions": [],
                }
                if proof["matched"]:
                    return proof
            raise AgentError(
                "E_STALE_OBSERVATION",
                "The observed layout changed",
                changed=changed,
                **({"scene_equivalence": proof} if proof is not None else {}),
            )

    def _randomized_point(self, located: dict) -> tuple[float, float]:
        x, y = located["coordinates"]
        element = located.get("element")
        if isinstance(element, dict):
            element = UiElement.model_validate(element)
        jitter = self.config.runtime.jitter_pixels
        if element:
            bounds = element.bounds
            x = random.uniform(max(bounds.left, x - jitter), min(bounds.right, x + jitter))
            y = random.uniform(max(bounds.top, y - jitter), min(bounds.bottom, y + jitter))
        elif located.get("layer") not in ("agent", "gesture", "key"):
            x, y = x + random.uniform(-jitter, jitter), y + random.uniform(-jitter, jitter)
        return x, y

    async def _origin_resources(self, request, scene, located):
        if request.origin is None or located.get("layer") == "T4":
            return False
        original = self.session.observations.get(request.origin.observation_id)
        if original is None:
            return False
        if self.input_observation_valid(original, trial_id=request.trial_id):
            return False
        source = original.diagnostics.get("layout_source")
        order = resolve_order(
            self._override(request.target.app_id, request.trial_id),
            request.target.page_id,
            request.target.element_id,
        )
        if source in order and source in {"T0", "T1"}:
            await self._ensure_scene_layer(scene, source, "origin_baseline")
            return True
        return False

    def _revalidate(self, request, before, current, ui, located, target, *, equivalence=None):
        if request.origin is None:
            guard_proof = self._t0_core_proof(request, before, current, located, guard_only=True)
            if guard_proof is not None and not guard_proof.get("matched"):
                raise AgentError(
                    "E_STALE_OBSERVATION", "Native action guard failed", t0_core_comparison=guard_proof
                )
        if request.origin is not None:
            origin_proof = self._remember_origin(request, current, located=located)
            if origin_proof and origin_proof.get("method") == "t0_core_fields":
                self._fresh(before, current, check_layout=False)
                refreshed, effective = self._t0_refresh_target(request, current, ui, target)
                if equivalence is not None:
                    equivalence["preflight_origin"] = origin_proof
                return (
                    current,
                    refreshed,
                    effective,
                    {
                        "from": before.observation_id,
                        "to": current.observation_id,
                        "method": "t0_core_fields",
                    },
                )
        if before.observation_id == current.observation_id and self.input_observation_valid(
            current, trial_id=request.trial_id
        ):
            if located.get("layer") == "T4":
                cached = self._resolved(target, request.trial_id).coordinate_fallback
                if (
                    cached is None
                    or not cached.verified_at
                    or cached.stale
                    or condition_mismatches(cached.conditions, current)
                ):
                    raise AgentError("E_STALE_OBSERVATION", "Cached coordinate conditions changed")
            return current, located, target, None
        if "back_guard" in current.diagnostics:
            page = self._back_guard_page(request.model_copy(update={"target": target}), before)
            proof = current.diagnostics["back_guard"]
            if (
                page is None
                or not proof.get("matched")
                or proof.get("from_observation_id") != before.observation_id
                or proof.get("current_observation_id") != current.observation_id
                or proof.get("config_hash")
                != hashlib.sha256(page.back_guard.model_dump_json().encode()).hexdigest()
                or not self._back_context_matches(before, current, page, target.app_id, request.trial_id)
            ):
                raise AgentError(
                    "E_STALE_OBSERVATION",
                    "Back image guard could not confirm the current scene",
                    back_guard=proof,
                )
            self._fresh(before, current, check_layout=False)
            return (
                current,
                located,
                target,
                {
                    "from": before.observation_id,
                    "to": current.observation_id,
                    "method": "back_guard_" + proof.get("method", "exact_rgb"),
                },
            )
        if located.get("layer") == "T4":
            cached = self._resolved(target, request.trial_id).coordinate_fallback
            if cached is None or condition_mismatches(cached.conditions, current):
                raise AgentError("E_STALE_OBSERVATION", "Cached coordinate conditions changed")
            self._fresh(before, current, check_layout=cached.conditions.guard == "legacy")
            return current, located, target, {"from": before.observation_id, "to": current.observation_id}
        unbound = (
            request.origin is None
            and request.target.coordinates is None
            and not (request.target.element_id or request.target.text)
        )
        global_key = (
            unbound
            and request.action_type == "press_key"
            and request.key in {"android_home", "android_recents"}
        )
        global_gesture = unbound and request.action_type in {"scroll", "swipe"}
        if global_key or global_gesture:
            self._fresh(before, current, check_layout=False, check_page_state=not global_key)
            return current, located, target, None
        try:
            proof = self._fresh(before, current)
            if proof is not None and equivalence is not None:
                equivalence["preflight"] = proof
            if current.diagnostics.get("semantic_reuse"):
                return (
                    current,
                    located,
                    target,
                    {
                        "from": before.observation_id,
                        "to": current.observation_id,
                    },
                )
            return before, located, target, None
        except AgentError as stale:
            if (
                stale.code != "E_STALE_OBSERVATION"
                or request.origin is not None
                or request.target.coordinates is not None
                or located.get("layer") not in {"T0", "T1"}
                or before.page_id is None
            ):
                raise
            if located.get("layer") == "T0":
                proof = self._t0_core_proof(request, before, current, located)
                if proof is None:
                    raise
                if not proof.get("matched"):
                    stale.details["t0_core_comparison"] = proof
                    raise
                refreshed, refreshed_target = self._t0_refresh_target(request, current, ui, target)
                if equivalence is not None:
                    equivalence["preflight"] = proof
                return (
                    current,
                    refreshed,
                    refreshed_target,
                    {
                        "from": before.observation_id,
                        "to": current.observation_id,
                        "method": "t0_core_fields",
                    },
                )
            # The semantic target can be resolved again from the already captured
            # current frame. Explicit image origins and cached pixels stay strict.
            self._fresh(before, current, check_layout=False)
            refreshed, refreshed_target = self._locate(request, current, ui)
            if (
                refreshed.get("status") != "located"
                or refreshed.get("layer") not in {"T0", "T1"}
                or refreshed_target.page_id != target.page_id
            ):
                raise stale
            return (
                current,
                refreshed,
                refreshed_target,
                {
                    "from": before.observation_id,
                    "to": current.observation_id,
                },
            )

    def _remember_origin(self, request: ActionRequest, current: Observation, *, located=None):
        if request.origin:
            original = self.session.observations.get(request.origin.observation_id)
            if original and original.diagnostics.get("origin_eligible") is False:
                raise AgentError("E_STALE_OBSERVATION", "A Back-only observation cannot supply an origin")
            if not original or original.device_generation != request.origin.device_generation:
                raise AgentError("E_STALE_OBSERVATION", "Origin observation is missing or stale")
            if request.origin.action_type != request.action_type:
                raise AgentError("E_STALE_OBSERVATION", "Origin action type does not match")
            scope = original.diagnostics.get("input_scope")
            if scope is not None and scope != {
                "session_id": self.session.session_id,
                "device_id": self.session.device_id,
                "app_id": request.target.app_id,
                "trial_id": request.trial_id,
            }:
                raise AgentError("E_STALE_OBSERVATION", "Origin scope differs from the current request")
            guard_proof = self._t0_core_proof(request, original, current, located, guard_only=True)
            if guard_proof is not None and not guard_proof.get("matched"):
                raise AgentError(
                    "E_STALE_OBSERVATION", "Native action guard failed", t0_core_comparison=guard_proof
                )
            if self.input_observation_valid(
                original, trial_id=request.trial_id
            ) and self.input_observation_valid(current, trial_id=request.trial_id):
                self._fresh(original, current, check_layout=False)
                return {
                    "method": "input_unchanged",
                    "from": original.observation_id,
                    "to": current.observation_id,
                }
            try:
                return self._fresh(original, current)
            except AgentError as stale:
                if stale.code != "E_STALE_OBSERVATION":
                    raise
                proof = guard_proof or self._t0_core_proof(request, original, current, located)
                if proof is not None:
                    if proof.get("matched"):
                        return proof
                    stale.details["t0_core_comparison"] = proof
                raise
        elif request.target.coordinates is not None:
            raise AgentError("E_STALE_OBSERVATION", "Screenshot coordinates require an origin observation")

    def request_agent_vision(
        self, observation, target, *, action_type="tap", reason="locate_unresolved", trial_id=None
    ):
        """Hand over the actual archived scene without acquiring more resources."""
        if self.session.control_state != "agent_active":
            raise AgentError("E_TASK_STOPPED", "The task has stopped")
        if observation.device_generation != self.session.generation:
            raise AgentError("E_STALE_GENERATION", "Vision source generation differs")
        registered = self.session.observations.get(observation.observation_id)
        if registered is not None and not same_observation(registered, observation):
            raise AgentError("E_STALE_OBSERVATION", "Vision source differs from the registered observation")
        if observation.diagnostics.get("origin_eligible") is False or not observation.screenshot_ref:
            raise AgentError("E_PRECONDITION", "Vision handoff requires an origin-eligible phone frame")
        key = (target.app_id, target.page_id, target.element_id, target.text)
        if reason == "unknown_page" and target.page_id is None and not (target.element_id or target.text):
            if self.input_observation_valid(observation, trial_id=trial_id):
                stamp = observation.diagnostics["input_stamp"]
                scene_key = ("input", stamp["epoch"], stamp["seq"])
            else:
                # Without input monitoring, a new observation ID alone must
                # not reopen the budget. Only a real Runtime delivery does.
                delivered = next(
                    (
                        action_id
                        for action_id, record in reversed(self.session.actions.items())
                        if record.get("result", {}).get("delivery_diagnostics", {}).get("status")
                        == "delivered"
                    ),
                    None,
                )
                scene_key = ("runtime_input", delivered)
            key = (*key, scene_key)
        if key in self._handed_off:
            raise AgentError("E_LOCATE_UNRESOLVED", "This target already exhausted its vision handoff")
        self._remember_observation(observation)
        self._handed_off.add(key)
        return {
            "status": "needs_agent_vision",
            "reason": reason,
            "screenshot_ref": observation.screenshot_ref,
            "origin": {
                "observation_id": observation.observation_id,
                "device_generation": observation.device_generation,
                "action_type": action_type,
            },
            "app_id": target.app_id,
            "app_package": observation.app_package,
            "requested_page_id": target.page_id,
            "recognized_page_id": observation.page_id,
            "configured_order": resolve_order(
                self._override(target.app_id, trial_id), target.page_id, target.element_id
            ),
            "observation_diagnostics": dict(observation.diagnostics),
        }

    def _locate(self, request: ActionRequest, observation: Observation, ui: UIFile) -> tuple[dict, Target]:
        target = request.target
        if ui.app_package and observation.app_package and ui.app_package != observation.app_package:
            raise AgentError("E_APP_ID_MISMATCH", "The foreground package differs from the target app")
        if observation.page_id and target.page_id != observation.page_id:
            target = target.model_copy(update={"page_id": observation.page_id})
        if target.coordinates is not None:
            return {"status": "located", "coordinates": list(target.coordinates), "layer": "agent"}, target
        if request.action_type == "press_key" and not (target.element_id or target.text):
            return {
                "status": "located",
                "coordinates": [observation.screen_width / 2, observation.screen_height / 2],
                "layer": "key",
            }, target
        if request.action_type in ("scroll", "swipe") and not (target.element_id or target.text):
            return {
                "status": "located",
                "coordinates": [observation.screen_width / 2, observation.screen_height / 2],
                "layer": "gesture",
            }, target
        if not target.page_id and target.element_id:
            raise AgentError("E_PAGE_REQUIRED", "Named element actions require page_id")
        page = next((item for item in ui.pages if item.page_id == target.page_id), None)
        locators = resolve(
            page,
            self._override(target.app_id, request.trial_id),
            target.element_id,
            page_id=target.page_id,
        )
        return self.cascade.locate(target, locators, observation), target

    def _resolved(self, target, trial_id=None):
        ui = self._ui(target.app_id, trial_id)
        page = next((p for p in ui.pages if p.page_id == target.page_id), None)
        return resolve(
            page, self._override(target.app_id, trial_id), target.element_id, page_id=target.page_id
        )

    def _offset_ocr_regions(self, target, trial_id=None):
        """Use the same crop geometry for offset anchors in every action phase."""
        if target.relative_offset is not None:
            return [target.region] if target.region is not None else []
        if target.element_id is None:
            return []
        regions = []
        for locator in self._resolved(target, trial_id).structural:
            if (
                locator.strategy in {"text", "ocr"}
                and locator.relative_offset is not None
                and locator.region is not None
                and locator.region not in regions
            ):
                regions.append(locator.region)
        return regions

    async def _prepare_t4(self, scene, target, resolved, ui):
        cached = resolved.coordinate_fallback
        if cached is None or target.relative_offset is not None:
            return await scene.observation()
        if cached.conditions.guard == "image":
            await scene.ensure_frame("T4", "cache_conditions")
        else:
            if "T0" in resolved.order:
                await scene.ensure_tree("T4", "cache_conditions")
            await scene.ensure_context()
        observation = await scene.observation()
        cond = cached.conditions
        static = ("screen_width", "screen_height", "orientation", "keyboard_open")
        if (
            observation.app_package != ui.app_package
            or any(getattr(cond, k) != getattr(observation, k) for k in static)
            or cond.page_id != target.page_id
        ):
            return observation
        if cond.guard == "image":
            page = next((p for p in ui.pages if p.page_id == cond.page_id), None)
            if page is None or page_fingerprint(page) != cond.page_fingerprint:
                return observation
            try:
                with timed("runtime.cache.image_guards"):
                    digests = evaluate_image_guards(observation, cond.image_guards)
                diagnostics = {**observation.diagnostics, "image_guard_digests": digests}
                if all(
                    a == g.sha256 for a, g in zip(digests, cond.image_guards, strict=True)
                ) and observation.page_id in {None, cond.page_id}:
                    diagnostics.update(page_fingerprint=cond.page_fingerprint, page_source="image_guard")
                    observation = observation.model_copy(update={"page_id": cond.page_id})
                observation = observation.model_copy(update={"diagnostics": diagnostics})
            except (AgentError, OSError, ValueError) as exc:
                observation = observation.model_copy(
                    update={"diagnostics": {**observation.diagnostics, "image_guard_error": str(exc)}}
                )
            self._remember_observation(observation)
            return observation
        # Assisted T0 reads respect the complete effective policy. No OCR is
        # requested here: OCR evidence may only be consumed if already present.
        if "T0" in resolved.order:
            await scene.ensure_tree("T4", "cache_conditions")
        return await scene.observation()

    async def _locate_scene(self, request, scene, ui):
        target = request.target
        if target.coordinates is not None or not (target.element_id or target.text):
            if request.origin:
                original = self.session.observations.get(request.origin.observation_id)
                if original:
                    allowed = resolve_order(self._override(target.app_id, request.trial_id), target.page_id)
                    if any(e.source == "T0" for e in original.elements) and "T0" in allowed:
                        await scene.ensure_tree("origin", "origin")
                    if any(e.source == "T1" for e in original.elements) and "T1" in allowed:
                        await scene.ensure_ocr("T1", "origin")
            elif request.action_type in {"swipe", "scroll"} or (
                request.action_type == "press_key" and request.key not in {"android_home", "android_recents"}
            ):
                for tier in resolve_order(self._override(target.app_id, request.trial_id), target.page_id):
                    if tier == "T0":
                        await scene.ensure_tree(tier)
                    elif tier == "T1":
                        await scene.ensure_ocr(tier)
                    else:
                        continue
                    if (await scene.observation()).page_id is not None:
                        break
            observation = await scene.observation()
            if (
                request.action_type == "press_key"
                and request.key == "android_back"
                and observation.page_id is None
                and request.origin is None
            ):
                raise AgentError(
                    "E_PRECONDITION",
                    "Observe the source and supply its origin for unknown-page Back",
                    reason="unknown_page_origin_required",
                )
            located, target = self._locate(request, observation, ui)
            return observation, located, target
        tried, diagnostics = [], []
        result = {"status": "needs_agent_vision"}
        # Page correction can change the effective policy. A single bounded
        # restart consumes existing scene resources, rather than reacquiring.
        for _ in range(2):
            resolved = self._resolved(target, request.trial_id)
            corrected = False
            for tier in resolved.order:
                if tier == "T4" and (
                    resolved.coordinate_fallback is None or target.relative_offset is not None
                ):
                    tried.append(tier)
                    diagnostics.append({"layer": tier, "reason": "missing_coordinate"})
                    result = {"status": "needs_agent_vision", "t4_state": "unavailable"}
                    continue
                if tier == "T0":
                    await scene.ensure_tree(tier)
                elif tier == "T1":
                    region = target.region or next(
                        (locator.region for locator in resolved.structural if locator.region), None
                    )
                    known_page = bool(
                        scene.base is not None
                        and (scene.native or scene.ocr)
                        and (await scene.observation()).page_id == target.page_id
                    )
                    await scene.ensure_ocr(tier, region=region if known_page else None)
                if tier == "T4":
                    observation = await self._prepare_t4(scene, target, resolved, ui)
                else:
                    observation = await scene.observation()
                interruption = self._interruption_handoff(
                    observation, request, phase="before", delivered=False
                )
                if interruption is not None:
                    return (
                        observation,
                        {"status": "needs_agent_action", "interruption": interruption, "tiers_tried": tried},
                        target,
                    )
                if ui.app_package and observation.app_package and ui.app_package != observation.app_package:
                    raise AgentError(
                        "E_APP_ID_MISMATCH", "The foreground package differs from the target app"
                    )
                if observation.page_id and observation.page_id != target.page_id:
                    tried.append(tier)
                    diagnostics.append(
                        {
                            "layer": tier,
                            "reason": "page_id_corrected",
                            "from_page_id": target.page_id,
                            "to_page_id": observation.page_id,
                        }
                    )
                    target = target.model_copy(update={"page_id": observation.page_id})
                    scene.rebind_page(target.page_id)
                    try:
                        self._precheck_knowledge_target(request.model_copy(update={"target": target}), ui)
                    except AgentError as exc:
                        if exc.code not in {"E_UNKNOWN_ELEMENT", "E_UNKNOWN_PAGE"}:
                            raise
                        return (
                            observation,
                            {
                                "status": "error",
                                "error": "E_PAGE_MISMATCH",
                                "reason": "target_not_defined_on_actual_page",
                                "message": "The requested element is not defined on the recognized page",
                                "details": {
                                    "app_id": target.app_id,
                                    "requested_page_id": request.target.page_id,
                                    "recognized_page_id": target.page_id,
                                    "element_id": target.element_id,
                                    "available_element_ids": exc.details.get("available_element_ids", []),
                                    "possibly_delivered": False,
                                },
                                "origin": {
                                    "observation_id": observation.observation_id,
                                    "device_generation": observation.device_generation,
                                    "action_type": request.action_type,
                                },
                                "tiers_tried": tried,
                                "diagnostics": diagnostics,
                            },
                            target,
                        )
                    corrected = True
                    break
                if tier == "T1" and callable(
                    getattr(self.cascade.ocr_backend, "read_region_candidates", None)
                ):
                    # Identify the page and validate its target before acquiring
                    # an offset anchor tied to the requested page's geometry.
                    for offset_region in self._offset_ocr_regions(target, request.trial_id):
                        await scene.ensure_ocr(tier, region=offset_region, regional_retry=True)
                    observation = await scene.observation()
                result = self.cascade.locate(
                    target, resolved.model_copy(update={"order": [tier]}), observation
                )
                if tier == "T1" and result.get("status") == "needs_agent_vision":
                    region = target.region or next(
                        (locator.region for locator in resolved.structural if locator.region), None
                    )
                    if region is not None:
                        has_offset = target.relative_offset is not None or any(
                            locator.relative_offset is not None for locator in resolved.structural
                        )
                        if has_offset:
                            await scene.ensure_ocr("T1", region=region, regional_retry=True)
                        else:
                            await scene.ensure_full_ocr_for_region(region)
                        observation = await scene.observation()
                        result = self.cascade.locate(
                            target,
                            resolved.model_copy(update={"order": [tier]}),
                            observation,
                        )
                tried.append(tier)
                diagnostics.extend(result.get("diagnostics", []))
                if result.get("status") in {"located", "error"}:
                    result.update(tiers_tried=tried, diagnostics=diagnostics)
                    if result.get("error") == "E_AMBIGUOUS_TARGET":
                        summary = summarize_ambiguous_candidates(result, observation, request.action_type)
                        if summary is not None:
                            result["candidate_summary"] = summary
                    return observation, result, target
            if not corrected:
                break
        await scene.ensure_frame("image", "agent_vision")
        observation = await scene.observation()
        result.update(tiers_tried=tried, diagnostics=diagnostics)
        return observation, result, target

    def _uses_candidate_detection(self, request, target, item, located, observation):
        """Credit a semantic target's actually observed, changed page detection.

        The trial context holds the effective UI frozen at trial start. This
        path checks the actual matched structural locator and performs no
        knowledge reload. Named elements and dynamic text use the same proof.
        """
        if (
            not (target.element_id or target.text)
            or observation is None
            or observation.page_id != target.page_id
            or located.get("status") != "located"
            or located.get("layer") not in {"T0", "T1"}
        ):
            return False
        context = self._verification_context(request.trial_id)
        baseline = context["uis"].get(target.app_id)
        frozen = next(
            (value for value in context["candidate"]["targets"] if value["target_id"] == item["target_id"]),
            None,
        )
        if baseline is None or frozen is None or frozen["payload"] != item["payload"]:
            return False
        candidate = UIFile.model_validate(frozen["payload"])
        if (
            candidate.app_id != target.app_id
            or not baseline.app_package
            or candidate.app_package != baseline.app_package
            or observation.app_package != candidate.app_package
        ):
            return False
        page = next((value for value in candidate.pages if value.page_id == target.page_id), None)
        previous = next((value for value in baseline.pages if value.page_id == target.page_id), None)
        if page is None or (previous is not None and page.detection == previous.detection):
            return False
        matched = located.get("anchor_element") or located.get("element")
        if isinstance(matched, dict):
            matched = UiElement.model_validate(matched)
        locators = resolve(
            page,
            self._override(target.app_id, request.trial_id),
            target.element_id,
            page_id=target.page_id,
        ).structural
        if (
            matched is None
            or matched.source != located["layer"]
            or matched not in observation.elements
            or not matching_elements(
                [matched], target, locators, ocr=located["layer"] == "T1", observation=observation
            )
        ):
            return False
        # identify_page requires a unique highest-priority match and independently
        # evaluates the actual nodes; observation.page_id alone supplies no proof.
        return identify_page(observation, candidate) == target.page_id

    def _used_targets(
        self, request: ActionRequest, target: Target, located: dict, observation=None, preflight=None
    ) -> list[str]:
        if target.relative_offset is not None:
            return []
        if not request.trial_id:
            return []
        if located.get("layer") == "key":
            proof = preflight.diagnostics.get("back_guard", {}) if preflight is not None else {}
            source = self.session.observations.get(proof.get("from_observation_id"))
            page = self._back_guard_page(request, source) if source is not None else None
            if (
                page is None
                or not proof.get("matched")
                or proof.get("scope") != "back_preflight"
                or proof.get("current_observation_id") != preflight.observation_id
                or proof.get("config_hash")
                != hashlib.sha256(page.back_guard.model_dump_json().encode()).hexdigest()
            ):
                return []
            context = self._verification_context(request.trial_id)
            baseline = context["uis"].get(target.app_id)
            old = next((p for p in baseline.pages if p.page_id == page.page_id), None) if baseline else None
            if old is not None and old.back_guard == page.back_guard:
                return []
            return [
                item["target_id"]
                for item in self.session.trial_overlays.get(request.trial_id, [])
                if item.get("target_type") == "ui"
                and item.get("app_id") == target.app_id
                and any(
                    candidate.get("page_id") == page.page_id
                    and candidate.get("back_guard") == page.back_guard.model_dump(mode="json")
                    for candidate in item["payload"].get("pages", [])
                )
            ]
        if located.get("layer") not in ("T0", "T1"):
            return []
        used = []
        for item in self.session.trial_overlays.get(request.trial_id, []):
            if item.get("app_id") != target.app_id or item.get("target_type") != "ui":
                continue
            declared = item.get("verification_requirements", {}).get("expected_change")
            if declared:
                try:
                    required = ExpectedChange.model_validate(declared)
                except ValueError:
                    continue
                if request.expected_change is None or required.model_dump(exclude={"timeout_ms"}) != (
                    request.expected_change.model_dump(exclude={"timeout_ms"})
                ):
                    continue
            context = self._verification_context(request.trial_id)
            if any(
                plan.get("step_id") == request.step_id for plan in self._page_metadata_plans(item, context)
            ):
                if self._page_metadata_used(request, target, item, located, observation):
                    used.append(item["target_id"])
                continue
            if any(
                plan.get("kind") == "element_update"
                and plan.get("target_id") == item["target_id"]
                and plan.get("step_id") == request.step_id
                for plan in context["candidate"].get("action_plan", [])
            ):
                if self._element_update_used(request, target, item, located, observation):
                    used.append(item["target_id"])
                continue
            if self._uses_candidate_detection(request, target, item, located, observation):
                used.append(item["target_id"])
                continue
            for page in item["payload"].get("pages", []):
                if page["page_id"] != target.page_id:
                    continue
                matched_element = located.get("element") or located.get("anchor_element")
                if isinstance(matched_element, dict):
                    matched_element = UiElement.model_validate(matched_element)
                for spec in page.get("elements", []):
                    if (
                        spec["element_id"] == target.element_id
                        and matched_element
                        and any(
                            locator_matches(
                                matched_element,
                                Locator.model_validate(locator),
                                ocr=located.get("layer") == "T1",
                                observation=observation,
                            )
                            for locator in spec["locators"]
                        )
                    ):
                        used.append(item["target_id"])
        return used

    def _precheck_trial_action(self, request: ActionRequest) -> None:
        """Reject incomplete trial actions and known origin scope errors before I/O."""
        if request.origin is not None:
            original = self.session.observations.get(request.origin.observation_id)
            if original is not None:
                scope = original.diagnostics.get("observation_scope", original.diagnostics.get("input_scope"))
                if isinstance(scope, dict) and scope.get("trial_id") != request.trial_id:
                    raise AgentError(
                        "E_STALE_OBSERVATION",
                        "Origin trial scope differs from the current request",
                        observation_id=original.observation_id,
                        origin_trial_id=scope.get("trial_id"),
                        trial_id=request.trial_id,
                        field="trial_id",
                        possibly_delivered=False,
                    )
        if request.trial_id is not None:
            self.trials.validate_action(request.trial_id, request.step_id)
            if (
                self.trials.session_id != self.session.session_id
                or request.trial_id not in self.session.trial_overlays
            ):
                raise AgentError(
                    "E_TRIAL_NOT_FOUND",
                    "Trial overlay is no longer active in this session",
                    trial_id=request.trial_id,
                    field="trial_id",
                    possibly_delivered=False,
                )

    def _precheck_knowledge_target(self, request: ActionRequest, ui: UIFile | None = None) -> None:
        if request.target.element_id is not None:
            validate_knowledge_target(
                request.target,
                ui if ui is not None else self._ui(request.target.app_id, request.trial_id),
                self._override(request.target.app_id, request.trial_id),
            )

    async def act(self, request: ActionRequest | dict) -> dict:
        request = validate_action_request(request)
        timings = TimingRecorder()
        with timings.activate():
            with timed("runtime.queue_wait"):
                await self._execution.acquire()
            try:
                return await self._act_locked(request, timings)
            finally:
                self._execution.release()

    def _action_before(self, request, cached_after):
        cached = self._reusable_before(request, cached_after)
        if cached is not None:
            return cached
        candidate = (
            self.latest_input_observation(request.target.app_id, request.target.page_id, request.trial_id)
            if request.origin is None
            else self.session.observations.get(request.origin.observation_id)
        )
        if candidate is None:
            return None
        return self._reusable_before(
            request,
            (
                request.target.app_id,
                request.trial_id,
                t0_read_allowed(
                    self._override(request.target.app_id, request.trial_id), request.target.page_id
                ),
                candidate,
            ),
        )

    def _action_gesture(self, request, located, before, needs_pointer):
        x, y = self._randomized_point(located) if needs_pointer else (None, None)
        hold = request.duration_ms or random.randint(
            self.config.runtime.hold_min_ms, self.config.runtime.hold_max_ms
        )
        if request.action_type == "long_press":
            hold = request.duration_ms or random.randint(600, 850)
        end = request.end
        if request.action_type in ("scroll", "swipe") and end is None:
            w, h = before.screen_width, before.screen_height
            direction = request.direction or "down"
            x, y, end = {
                "down": (w * 0.5, h * 0.75, (w * 0.5, h * 0.3)),
                "up": (w * 0.5, h * 0.3, (w * 0.5, h * 0.75)),
                "right": (w * 0.75, h * 0.5, (w * 0.25, h * 0.5)),
                "left": (w * 0.25, h * 0.5, (w * 0.75, h * 0.5)),
            }[direction]
            hold = request.duration_ms or random.randint(350, 550)
        return x, y, end, hold

    async def _act_locked(self, request: ActionRequest, timings: TimingRecorder) -> dict:
        cached_after = self._last_verified_after
        action_id = "act_" + uuid4().hex
        before = after = preflight = verification_before = None
        prepared = None
        verification_observations = []
        located = {}
        effective_target = request.target
        delivery = None
        input_context = ExitStack()
        clipboard_lease = None
        result = {"action_id": action_id, "status": "failed", "verification": "unverifiable"}
        scene_equivalence = {}
        policy_state = {}
        trial_action_validated = False
        try:
            self._check_session(request)
            self._precheck_trial_action(request)
            trial_action_validated = True
            if request.action_type == "type_text" and request.text is None:
                raise AgentError("E_ACTION", "type_text requires text")
            if request.action_type == "press_key" and not request.key:
                raise AgentError("E_ACTION", "press_key requires an explicit key")
            with timed("runtime.knowledge_snapshot"):
                ui = self._ui(request.target.app_id, request.trial_id)
                self._precheck_knowledge_target(request, ui)
            self._last_verified_after = None
            with timed("runtime.observe.before"):
                cached_before = self._action_before(request, cached_after)
                scene = Scene(
                    self,
                    request.target.app_id,
                    request.trial_id,
                    page_id=request.target.page_id,
                    element_id=request.target.element_id,
                    initial=cached_before,
                )
            with timed("runtime.locate"):
                before, located, effective_target = await self._locate_scene(request, scene, ui)
                self._check_interruption(before, request)
                if located.get("error") == "E_PAGE_MISMATCH":
                    result.update(located, status="failed")
                    return result
                if await self._origin_resources(request, scene, located):
                    before = await scene.observation()
            origin_proof = self._remember_origin(request, before, located=located)
            if origin_proof is not None:
                scene_equivalence["origin"] = origin_proof
            if request.expected_change and request.expected_change.type == "keyboard_state":
                wanted = request.expected_change.value == "open"
                if before.keyboard_open is None or before.keyboard_open == wanted:
                    raise AgentError(
                        "E_PRECONDITION", "Keyboard transition requires a known opposite initial state"
                    )
            if (
                cached_before is not None
                and located.get("status") != "located"
                and not self.input_observation_valid(before, trial_id=request.trial_id)
            ):
                with timed("runtime.observe.before_fallback"):
                    scene = Scene(
                        self,
                        request.target.app_id,
                        request.trial_id,
                        page_id=request.target.page_id,
                        element_id=request.target.element_id,
                    )
                    before, located, effective_target = await self._locate_scene(request, scene, ui)
                    self._check_interruption(before, request)
            elif cached_before is not None:
                result["observation_reuse"] = {"before_from": cached_before.observation_id}
            if before.orientation != "portrait":
                raise AgentError("E_ORIENTATION", "The first version supports portrait only")
            if located.get("status") != "located":
                if located.get("error") == "E_PAGE_MISMATCH":
                    result.update(located, status="failed")
                    return result
                if located.get("error") == "E_AMBIGUOUS_TARGET":
                    summary = summarize_ambiguous_candidates(located, before, request.action_type)
                    if summary is not None:
                        result["candidate_summary"] = summary
                    raise AgentError(
                        "E_AMBIGUOUS_TARGET", "Disambiguate by index or locator", candidates=located
                    )
                result.update(located)
                result.update(
                    self.request_agent_vision(
                        before, request.target, action_type=request.action_type, trial_id=request.trial_id
                    )
                )
                return result
            expected = request.expected_change or ExpectedChange(type="changed")
            effective_request = request.model_copy(update={"target": effective_target})
            if self._back_guard_page(effective_request, before) is not None and not before.screenshot_ref:
                await scene.ensure_frame("key", "back_guard_baseline")
                before = await scene.observation()
            with timed("runtime.verification.prepare"):
                prepared = prepare_verification(
                    effective_request,
                    expected,
                    effective_target,
                    self._ui(request.target.app_id, request.trial_id),
                    self._override(request.target.app_id, request.trial_id),
                    before,
                    device_id=self.session.device_id,
                )
                self.verification.prepare_plan(prepared, result)
            if (
                prepared.requires_before
                and not before.screenshot_ref
                and (prepared.method in {"T1", "image_change"} or "T1" in prepared.execution_order)
            ):
                await scene.ensure_frame("image", "verification_before")
                before = await scene.observation()
            deferred_gesture_baseline = (
                prepared.requires_before
                and prepared.method in {"T0", "T1", "page_policy"}
                and request.action_type in {"scroll", "swipe"}
                and request.origin is None
                and request.target.coordinates is None
                and not (request.target.element_id or request.target.text)
            )
            if prepared.requires_before and not deferred_gesture_baseline:
                with timed("runtime.verification.before"):
                    verification_before = await self.verification.prepare_before(
                        prepared, before, effective_request
                    )
                    self._check_interruption(verification_before, request)
            needs_pointer = self._needs_pointer(request)
            x, y, end, hold = self._action_gesture(request, located, before, needs_pointer)
            async with self._dispatch:
                self._check_session(request)
                interval = self.config.runtime.minimum_interval_ms / 1000
                with timed("runtime.interval_wait"):
                    await asyncio.sleep(max(0, interval - (time.monotonic() - self._last_dispatch)))
                window = None
                if needs_pointer:
                    mapping_window = getattr(self.driver, "mapping_window", None)
                    with timed("runtime.window_mapping" if mapping_window else "runtime.window_capture"):
                        path = self.observer.evidence_dir / (action_id + "_window.png")
                        if mapping_window:
                            geometry_context = (
                                before.screen_width,
                                before.screen_height,
                                self.config.window.model_dump_json(),
                            )
                            window = await asyncio.to_thread(
                                mapping_window,
                                path,
                                context=geometry_context,
                            )
                        else:
                            window = await asyncio.to_thread(self.driver.capture_window, path)
                    result["window_mapping"] = _window_mapping_record(window)
                with timed("runtime.observe.revalidate"):
                    current = await self._preflight_observe(
                        request.model_copy(update={"target": effective_target}), before, located
                    )
                    preflight = current
                    input_check = self.input_reuse_check(current, trial_id=request.trial_id)
                    if self.input_monitor is not None:
                        result.setdefault("observation_reuse", {})["input_check"] = input_check
                    # Every actual acquisition's stamp remains mandatory even
                    # if input invalidates it just after preflight returns.
                    submission_stamp = current.diagnostics.get("input_stamp")
                if current.diagnostics.get("semantic_reuse"):
                    result.setdefault("observation_reuse", {})["preflight"] = {
                        **current.diagnostics["semantic_reuse"],
                        "observation_id": current.observation_id,
                    }
                with timed("runtime.revalidate"):
                    self._check_interruption(current, request)
                    before, located, effective_target, refresh = self._revalidate(
                        request,
                        before,
                        current,
                        ui,
                        located,
                        effective_target,
                        equivalence=scene_equivalence,
                    )
                if refresh:
                    result["observation_refresh"] = refresh
                    if needs_pointer:
                        x, y = self._randomized_point(located)
                if deferred_gesture_baseline:
                    with timed("runtime.verification.preflight_before"):
                        baseline = await self.verification.prepare_before(
                            prepared, before, request.model_copy(update={"target": effective_target})
                        )
                    self._check_interruption(baseline, request)
                    self._fresh(before, baseline, check_layout=False, check_page_state=False)
                    if (
                        effective_target.page_id is not None
                        and baseline.page_id is not None
                        and baseline.page_id != effective_target.page_id
                    ):
                        raise AgentError(
                            "E_STALE_OBSERVATION", "Gesture verification page changed before delivery"
                        )
                    result["verification_baseline_refresh"] = {
                        "from_observation_id": before.observation_id,
                        "observation_id": baseline.observation_id,
                        "method": prepared.method,
                    }
                    before = preflight = verification_before = baseline
                if prepared.requires_before:
                    # Validate while delivery is still preventable. The same
                    # immutable baseline is later consumed by result checking.
                    verification_before = self.verification.comparison_before(
                        prepared,
                        preflight or before,
                        verification_before,
                        request.model_copy(update={"target": effective_target}),
                    )
                self._check_session(request)
                mapped = mapped_end = None
                if needs_pointer:
                    with timed("runtime.coordinate_mapping"):
                        mapped, mapped_end = _mapped_points(window, before, self.config.window, x, y, end)
                if request.action_type == "type_text":
                    factory = getattr(self.driver, "text_input_context", None)
                    if factory:
                        with timed("runtime.clipboard_prepare"):
                            clipboard_lease = await asyncio.to_thread(
                                input_context.enter_context, factory(request.text)
                            )
                with timed("runtime.delivery"):
                    dispatch_request = request.model_copy(
                        update={
                            "session_id": self.session.session_id,
                            "session_generation": self.session.generation,
                        }
                    )
                    input_options = (
                        {"focus_first": False}
                        if request.action_type == "type_text" and not request.focus_first
                        else {}
                    )

                    def guard():
                        return self._input_delivery_guard(dispatch_request, current, submission_stamp, result)

                    input_options["input_guard"] = guard
                    for mapping_attempt in range(2):
                        input_options.pop("expected_mapping_signature", None)
                        if window is not None and window.mapping_signature is not None:
                            input_options["expected_mapping_signature"] = window.mapping_signature

                        def dispatch():
                            return self.driver.deliver(
                                request.action_type,
                                mapped,
                                end=mapped_end,
                                duration_ms=hold,
                                text=request.text,
                                key=request.key,
                                clear_first=request.clear_first,
                                expected_window_bounds=(window.bounds or None) if window else None,
                                **input_options,
                            )

                        try:
                            self._check_session(dispatch_request)
                            delivery = await asyncio.to_thread(dispatch)
                            if mapping_attempt:
                                result["window_recovery"]["status"] = delivery.get("status")
                            break
                        except AgentError as exc:
                            if mapping_attempt:
                                result["window_recovery"]["status"] = "failed"
                            if not (
                                mapping_attempt == 0
                                and needs_pointer
                                and callable(mapping_window)
                                and exc.code == "E_STALE_WINDOW"
                                and exc.details.get("possibly_delivered") is False
                                and exc.details.get("input_started") is False
                                and exc.details.get("phase") == "window_preflight"
                            ):
                                raise
                            result["window_recovery"] = {
                                "attempts": 1,
                                "status": "revalidating",
                                "reason": exc.as_dict(),
                            }
                            self._check_session(dispatch_request)
                            previous_signature = window.mapping_signature
                            with timed("runtime.window_mapping.recovery"):
                                window = await asyncio.to_thread(
                                    mapping_window,
                                    path,
                                    context=geometry_context,
                                )
                            if previous_signature is not None and window.mapping_signature is None:
                                raise AgentError(
                                    "E_MAPPING_UNAVAILABLE",
                                    "Window recovery could not restore mapping conditions",
                                    possibly_delivered=False,
                                )
                            with timed("runtime.observe.revalidate.recovery"):
                                refreshed = await self._preflight_observe(
                                    request.model_copy(update={"target": effective_target}),
                                    current,
                                    located,
                                )
                                self._check_interruption(refreshed, request)
                                self._fresh(current, refreshed)
                            if prepared.requires_before:
                                verification_before = self.verification.comparison_before(
                                    prepared,
                                    refreshed,
                                    verification_before,
                                    request.model_copy(update={"target": effective_target}),
                                )
                            before = current = preflight = refreshed
                            submission_stamp = current.diagnostics.get("input_stamp")
                            self._check_session(dispatch_request)
                            with timed("runtime.coordinate_mapping.recovery"):
                                mapped, mapped_end = _mapped_points(
                                    window, before, self.config.window, x, y, end
                                )
                            result["window_mapping"] = _window_mapping_record(window)
                            result["window_recovery"]["status"] = "remapped"
                self._last_dispatch = time.monotonic()
            result["delivery_diagnostics"] = delivery
            if delivery["status"] != "delivered":
                raise AgentError("E_DRIVER_REFUSED", "Driver refused the action")
            result["verification_scope"] = (
                "postcondition"
                if prepared.method != "image_change" and is_specific_postcondition(expected)
                else "observed_change"
            )
            deadline = time.monotonic() + expected.timeout_ms / 1000
            verification = "unverifiable"
            after_app_id = prepared.app_id
            if expected.type == "app_package" and expected.value != ui.app_package:
                destinations = [
                    app_id
                    for app_id, profile in self.session.ui_cache.items()
                    if profile.app_package == expected.value
                ]
                if len(destinations) == 1:
                    after_app_id = destinations[0]
            effective_request = request.model_copy(update={"target": effective_target})
            async for after, verification in self.verification.updates(
                effective_request,
                verification_before or before,
                expected,
                prepared,
                app_id=after_app_id,
                deadline=deadline,
                policy_state=policy_state,
            ):
                verification_observations.extend(policy_state.pop("branch_observations", []))
                verification_observations.append(after.model_dump(mode="json"))
                policy_result = after.diagnostics.get("verification_policy", {})
                if prepared.method == "page_policy":
                    result["verification_plan"]["actual_method"] = policy_result.get("actual_method")
                    if prepared.branches:
                        result["verification_plan"]["actual_branch"] = policy_result.get("actual_branch")
                        result["verification_plan"]["branch_results"] = policy_result.get(
                            "branch_results", []
                        )
                    result["verification_plan"].setdefault("attempts", []).extend(
                        policy_result.get("attempts", [])
                    )
                    if foreign_package := policy_result.get("foreign_app_package"):
                        result["verification_plan"]["foreign_app_package"] = foreign_package
            result.update(
                status="success" if verification == "confirmed" else "needs_takeover",
                verification=verification,
            )
            field_mismatch = policy_result.get("field_mismatch")
            verified_field_page = None
            if (
                prepared.method == "page_policy"
                and expected.type in {"text_equals", "text_present"}
                and (expected.type == "text_equals" or expected.has_field_target)
                and (verification == "confirmed" or field_mismatch)
                and before.page_id == after.page_id == prepared.page_id == effective_target.page_id
            ):
                verified_field_page = after.page_id
            interruption = self._interruption_handoff(
                after, request, phase="after", delivered=True, verified_field_page=verified_field_page
            )
            if interruption is not None:
                result.update(status="needs_agent_action", interruption=interruption)
            elif field_mismatch:
                result.update(
                    status="needs_agent_action",
                    reason="postcondition_mismatch",
                    field_mismatch=field_mismatch,
                )
            elif verification in {"suspected_noop", "unverifiable"}:
                result.update(
                    status="needs_agent_action",
                    reason="postcondition_mismatch"
                    if verification == "suspected_noop"
                    else "verification_inconclusive",
                )
            if self.session.control_state != "agent_active":
                result.update(status="cancelled", verification="unverifiable")
            if verification != "confirmed" and result["status"] != "needs_agent_action":
                await self.stop()
        except AgentError as exc:
            result.update(exc.as_dict())
            if exc.code == "E_INTERACTION_BLOCKED":
                result.update(status="needs_agent_action", interruption=exc.details["interruption"])
            if "window_recovery" in result and delivery is None:
                result["window_recovery"]["status"] = "failed"
            if exc.code in ("E_STALE_OBSERVATION", "E_STALE_GENERATION", "E_STALE_WINDOW"):
                result["status"] = "stale"
            if exc.code == "E_TASK_STOPPED":
                result["status"] = "cancelled"
            if exc.code != "E_INTERACTION_BLOCKED" and (
                exc.details.get("possibly_delivered") or delivery and delivery.get("status") == "delivered"
            ):
                result["status"] = "needs_takeover"
                await self.stop()
        except Exception as exc:
            result.update(error="E_RUNTIME", message=str(exc))
            if delivery and delivery.get("status") == "delivered":
                result["status"] = "needs_takeover"
                await self.stop()
        finally:
            try:
                with timed("runtime.clipboard_cleanup"):
                    await asyncio.to_thread(input_context.close)
                if clipboard_lease is not None:
                    result["clipboard_diagnostics"] = getattr(clipboard_lease, "result", {})
            except Exception as exc:
                result["clipboard_cleanup_error"] = str(exc)
            result["resolved"] = {
                "coordinates": located.get("coordinates"),
                "layer": located.get("layer"),
                "page_id": effective_target.page_id,
                "page_id_input": request.target.page_id,
                "page_id_mismatch": effective_target.page_id != request.target.page_id,
                "matched_locator": located.get("matched_locator"),
                "anchor_element": located.get("anchor_element"),
                "tiers_tried": list(located.get("tiers_tried", [])),
                "diagnostics": list(located.get("diagnostics", [])),
            }
            result["observations"] = {
                "before": before.observation_id if before else None,
                "after": after.observation_id if after else None,
            }
            if scene_equivalence:
                result["scene_equivalence"] = scene_equivalence
            result["timing_action_id"] = action_id
            record = _action_record(
                request,
                result,
                {
                    "before": before,
                    "after": after,
                    "preflight": preflight,
                    "verification_before": verification_before,
                },
                verification_observations,
                policy_state.get("baselines", {}),
            )
            self.session.actions[action_id] = record
            evidence_ref = None
            try:
                with timed("runtime.evidence.write"):
                    evidence_ref = self.store.write_evidence(self.session.session_id, "observation", record)
                    if request.trial_id and trial_action_validated:
                        self.trials.note_action(
                            request.trial_id,
                            request.step_id or "",
                            action_id,
                            list(
                                dict.fromkeys(
                                    [
                                        *self._used_targets(
                                            request, effective_target, located, before, preflight
                                        ),
                                        *self.verification_used_targets(request, prepared),
                                    ]
                                )
                            ),
                            result["verification"],
                            [value for value in result["observations"].values() if value],
                            result.get("verification_scope") == "postcondition"
                            and result["status"] != "needs_agent_action",
                        )
            except Exception as exc:
                result["evidence_error"] = str(exc)
            if evidence_ref and not result.get("evidence_error"):
                try:
                    with timed("runtime.learning"):
                        update_result = await self.learning.learn(
                            self.session, request, effective_target, record
                        )
                    if update_result is not None:
                        result["learning_update"] = update_result
                        result["learning_ref"] = self.store.write_evidence(
                            self.session.session_id, "learning", {"action_id": action_id, **update_result}
                        )
                except (AgentError, OSError, ValueError) as exc:
                    result["learning_update"] = {"status": "unavailable", "reason": str(exc)}
            # Final timings include Observation/trial persistence. Their own
            # report write is outside this scope, avoiding self-measurement.
            result["timings"] = {**timings.snapshot(), "through": "observation_evidence"}
            try:
                result["timing_ref"] = self.store.write_evidence(
                    self.session.session_id,
                    "timing",
                    {
                        "action_id": action_id,
                        "session_id": self.session.session_id,
                        "observation_evidence_ref": evidence_ref,
                        "timings": result["timings"],
                    },
                )
            except Exception as exc:
                result["timing_error"] = str(exc)
        if (
            result["status"] == "success"
            and not result.get("evidence_error")
            and after is not None
            and self.session.control_state == "agent_active"
            and after.device_generation == self.session.generation
        ):
            self._last_verified_after = (
                after_app_id,
                request.trial_id,
                after.diagnostics.get("t0_allowed", True),
                after.model_copy(deep=True),
            )
        return result

    async def apply_learning_update(self, update: LearningUpdate | dict) -> dict:
        """Verified internal learning, serialized with normal Runtime actions."""
        update = LearningUpdate.model_validate(update)
        async with self._execution:
            return await self.learning.apply(self.session, update)

    def start_trial(self, skill_id: str, pending_id: str) -> dict:
        result = self.trials.start(skill_id, pending_id)
        try:
            context = self._verification_context(result["trial_id"])
            for item in context["candidate"]["targets"]:
                reason = self._page_metadata_source_reason(item, context)
                if reason:
                    raise AgentError(
                        "E_EVIDENCE_BINDING",
                        "Page metadata trial source does not match its templates",
                        reason=reason,
                    )
        except BaseException:
            self.trials.discard_empty(result["trial_id"])
            self.__dict__.get("_verification_learning_contexts", {}).pop(result["trial_id"], None)
            raise
        requirements = {
            item["target_id"]: item.get("verification_requirements", {}) for item in result["targets"]
        }
        for item in result["overlay"]:
            item["verification_requirements"] = requirements[item["target_id"]]
            removed = [
                plan["page_id"]
                for plan in self._page_metadata_plans(item, context)
                if plan["kind"] == "page_remove"
            ]
            if removed:
                item["removed_page_ids"] = removed
        self.session.trial_overlays[result["trial_id"]] = result["overlay"]
        return result

    def finalize_trial(self, trial_id: str) -> dict:
        return self.finalize_verification_trial(trial_id)

    def get_task_state(self) -> dict:
        return {
            **(
                {
                    "input_state": self.input_snapshot(),
                    "input_monitor_evidence_ref": getattr(self, "input_monitor_evidence_ref", None),
                }
                if getattr(self, "input_monitor", None) is not None
                else {}
            ),
            "session_id": self.session.session_id,
            "session_generation": self.session.generation,
            "control_state": self.session.control_state,
            "queue_length": int(self._execution.locked()),
            "dirty_updates": list(self.session.persistence_dirty),
            "verification_dirty_updates": list(self.session.verification_persistence_dirty),
            "trials": list(self.session.trial_overlays),
        }
