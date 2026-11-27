"""Per-scene read-only resources, acquired only when their consumer asks."""

from __future__ import annotations

import asyncio
import inspect
from copy import deepcopy
from uuid import uuid4

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import resolve_t0_dump_mode, t0_read_allowed
from phone_agent.common.timing import timed
from phone_agent.perception.fingerprints import layout_signature
from phone_agent.runtime.observation_resources import (
    OCRResources,
    foreign_verification_package,
    ocr_binding,
    ocr_hints,
    t0_resources_compatible,
)


class Scene:
    def __init__(
        self,
        runtime,
        app_id,
        trial_id=None,
        *,
        page_id=None,
        element_id=None,
        phase="locate",
        initial=None,
        fixed_method=None,
    ):
        self.runtime = runtime
        self.app_id, self.trial_id = app_id, trial_id
        self.page_id, self.element_id = page_id, element_id
        self.phase = phase
        self.fixed_method = fixed_method
        self.generation = runtime.session.generation
        self.base = initial
        self.inherited_source_id = initial.observation_id if initial else None
        self.native = [e for e in initial.elements if e.source == "T0"] if initial else []
        self.ocr = [e for e in initial.elements if e.source == "T1"] if initial else []
        self.tree_done = bool(self.native) or bool(
            initial
            and initial.diagnostics.get("t0_attempted")
            and not initial.diagnostics.get("T0")
            and not initial.diagnostics.get("T0_error")
        )
        override = runtime._override(app_id, trial_id) if app_id else None
        self.tree_mode_changed = bool(initial and not t0_resources_compatible(initial, override, page_id))
        if self.tree_mode_changed:
            self.native = []
            self.tree_done = False
        self.ocr_done = initial.diagnostics.get("ocr_complete", bool(self.ocr)) if initial else False
        if initial and (initial.diagnostics.get("T1") or initial.diagnostics.get("T1_error")):
            self.ocr_done = False
        self.tree_package = (
            initial.app_package
            if initial
            and not self.tree_mode_changed
            and initial.xml_ref
            and initial.diagnostics.get("app_package_source") == "xml"
            else None
        )
        self.xml_ref = initial.xml_ref if initial and not self.tree_mode_changed else None
        # A later frame replaces base's pixel/context metadata. Keep the
        # inherited tree's provenance with its nodes, including absent errors
        # that must override capture_frame's synthetic T0 skip marker.
        self.tree_diagnostics = (
            {
                key: initial.diagnostics.get(key)
                for key in ("T0", "T0_error", "tree_complete", "t0_dump_mode")
                if key in initial.diagnostics or key in {"T0", "T0_error"}
            }
            if initial
            and not self.tree_mode_changed
            and (initial.diagnostics.get("t0_attempted") or self.native)
            else {}
        )
        self.measurements = {}
        self.reads = {"T0": 0, "frame": 0, "T1": 0}
        self.events = []
        self.regions = {tuple(r) for r in initial.diagnostics.get("ocr_regions", [])} if initial else set()
        self.full_ocr = list(self.ocr) if self.ocr_done and not self.regions else None
        fallback_regions = (
            {tuple(r) for r in initial.diagnostics.get("ocr_full_fallback_regions", [])} if initial else set()
        )
        self.crop_ocr = {
            area: tuple(e for e in self.ocr if self._inside_ocr_region(e, area))
            if area not in fallback_regions
            else ()
            for area in self.regions
        }
        self._ocr_parameters = None
        if initial:
            self._restore_ocr_resources(initial)
        self.ocr_attempts = list(initial.diagnostics.get("ocr_attempts", [])) if initial else []
        self._input_started = initial is not None
        self._input_start = (
            {**initial.diagnostics["input_stamp"], "ready": True, "input_active": False}
            if initial is not None and runtime.input_observation_valid(initial, trial_id=trial_id)
            else None
        )
        self._context_metadata = None

    def _begin_input_interval(self):
        if not self._input_started:
            self._input_start = self.runtime.input_snapshot()
            self._input_started = True

    def _input_diagnostics(self):
        start = self.runtime._idle_stamp(self._input_start)
        end = self.runtime._idle_stamp(self.runtime.input_snapshot())
        if start is None or start != end:
            return {"input_stamp": None}
        return {
            "input_stamp": start,
            "input_scope": {
                "session_id": self.runtime.session.session_id,
                "device_id": self.runtime.session.device_id,
                "app_id": self.app_id,
                "trial_id": self.trial_id,
            },
        }

    def event(self, tier, resource, *, reused=False, purpose="locate", status="ok"):
        self.events.append(
            {
                "phase": self.phase,
                "tier": tier,
                "resource": resource,
                "reused": reused,
                "purpose": purpose,
                "status": status,
            }
        )

    def _detach_base(self, *, view_change=False):
        """Real enrichment gets an identity without overwriting its registered source."""
        if (
            self.base is not None
            and (view_change or self.base.observation_id == self.inherited_source_id)
            and self.base.observation_id in self.runtime.session.observations
        ):
            source = self.base
            self.base = source.model_copy(
                update={
                    "observation_id": "obs_" + uuid4().hex,
                    "diagnostics": {**source.diagnostics, "source_observation_id": source.observation_id},
                }
            )

    def rebind_page(self, page_id):
        """Change collection context, retaining only compatible acquired resources.

        Incompatible native data stay in the archived observation. A later T0
        consumer may read the new mode; rebinding itself performs no device IO.
        """
        if self.page_id == page_id:
            return
        self.page_id = page_id
        override = self.runtime._override(self.app_id, self.trial_id) if self.app_id else None
        if self.base is None:
            return
        self._detach_base(view_change=True)
        diagnostics = {**self.base.diagnostics, **self.tree_diagnostics, "t0_attempted": self.tree_done}
        tree_view = self.base.model_copy(update={"elements": self.native, "diagnostics": diagnostics})
        if (
            t0_read_allowed(override, page_id)
            and diagnostics.get("T0") != "disabled_by_collection_policy"
            and t0_resources_compatible(tree_view, override, page_id)
        ):
            return
        self.native = []
        self.tree_done = False
        self.tree_mode_changed = True
        self.tree_package = self.xml_ref = None
        # Suppress metadata from the old tree as well as its nodes. Pixel and
        # OCR resources retain their original frame, input interval and caches.
        removed = {"T0", "T0_error", "tree_complete", "t0_dump_mode", "layout_source", "page_fingerprint"}
        self.tree_diagnostics = {
            key: value for key, value in self.tree_diagnostics.items() if key not in removed
        }
        self.base = self.base.model_copy(
            update={
                "elements": [e for e in self.base.elements if e.source != "T0"],
                "xml_ref": None,
                "layout_signature": None,
                "scroll_signature": None,
                "diagnostics": {
                    key: value for key, value in self.base.diagnostics.items() if key not in removed
                },
            }
        )

    async def ensure_frame(self, tier="state", purpose="locate"):
        if self.base is not None and self.base.screenshot_ref:
            self.event(tier, "frame", reused=True, purpose=purpose)
            return
        previous = self.base
        stamp = self._input_diagnostics().get("input_stamp") if previous is not None else None
        native_stamp = (
            self.runtime._idle_stamp(self._input_start)
            if self.native and "context_read" in self.tree_diagnostics
            else None
        )
        if native_stamp is not None and native_stamp != self._input_diagnostics().get("input_stamp"):
            raise AgentError("E_STALE_OBSERVATION", "Input changed before native frame enrichment")
        self._begin_input_interval()
        cached = self._context_metadata

        def metadata_valid():
            return (
                cached is not None
                and cached["session"] is self.runtime.session
                and self.generation == self.runtime.session.generation
                and self.runtime.session.control_state == "agent_active"
                and cached["input_stamp"] == self._input_diagnostics().get("input_stamp")
            )

        metadata = cached["metadata"] if metadata_valid() else None
        with timed("runtime.observe.capture", measurements=self.measurements):
            frame = await asyncio.to_thread(
                self.runtime.observer.capture_frame,
                **({"context_metadata": metadata} if metadata is not None else {}),
            )
        self._context_metadata = None
        self.reads["frame"] += 1
        self.event(tier, "frame", purpose=purpose)
        if (metadata is not None and not metadata_valid()) or (
            native_stamp is not None and native_stamp != self._input_diagnostics().get("input_stamp")
        ):
            frame = frame.model_copy(
                update={
                    "diagnostics": {
                        **frame.diagnostics,
                        "context_read": self.tree_diagnostics.get("context_read", {}),
                        "input_stamp": None,
                        "origin_eligible": False,
                    }
                }
            )
            self.runtime._remember_observation(frame)
            raise AgentError("E_STALE_OBSERVATION", "Input changed during native frame enrichment")
        if previous is not None:
            same_input = stamp is not None and stamp == self._input_diagnostics().get("input_stamp")
            context = previous.diagnostics.get("context_read", previous.diagnostics)
            xml_package = self.tree_package or (
                previous.app_package
                if self.native
                and previous.xml_ref
                and previous.diagnostics.get("app_package_source") == "xml"
                else None
            )
            focus = previous.diagnostics.get("window_current_focus")
            if (
                same_input
                and context.get("capture_kind") == "context"
                and context.get("app_package_source") == "xml"
                and xml_package == previous.app_package
                and xml_package is not None
                and frame.app_package is None
                and focus
                and focus == frame.diagnostics.get("window_current_focus")
            ):
                frame = frame.model_copy(
                    update={
                        "app_package": xml_package,
                        "diagnostics": {
                            **frame.diagnostics,
                            "app_package_source": "xml",
                            "frame_app_package": None,
                        },
                    }
                )
            fields = ("screen_width", "screen_height", "orientation", "app_package", "keyboard_open")
            if not same_input or any(getattr(previous, key) != getattr(frame, key) for key in fields):
                self.runtime._remember_observation(frame)
                raise AgentError("E_STALE_OBSERVATION", "Context changed while acquiring the required frame")
            frame = frame.model_copy(
                update={
                    "diagnostics": {**frame.diagnostics, "source_observation_id": previous.observation_id}
                }
            )
        self.base = frame

    async def ensure_context(self):
        """A complete native tree can use current metadata without pixels."""
        if self.base is not None:
            return
        reader = getattr(self.runtime.observer, "capture_context", None)
        if self.native and callable(reader) and self.runtime._idle_stamp(self._input_start) is not None:
            context_diagnostics = {}
            context = None
            status = "unavailable"
            try:
                with timed("runtime.observe.context", measurements=self.measurements):
                    context = await asyncio.to_thread(
                        reader, tree_package=self.tree_package, diagnostics=context_diagnostics
                    )
                status = "ok" if context else "unavailable"
            except AgentError:
                status = "error"
                raise
            finally:
                self.reads["context"] = self.reads.get("context", 0) + 1
                self.tree_diagnostics["context_read"] = context_diagnostics
                self.event("T0", "context", purpose=self.phase, status=status)
            metadata = {
                name: deepcopy(context_diagnostics[name + "_metadata"])
                for name in ("window", "keyboard")
                if name + "_metadata" in context_diagnostics
            }
            stamp = self._input_diagnostics().get("input_stamp")
            if stamp is None:
                raise AgentError("E_STALE_OBSERVATION", "Input changed during native observation")
            if metadata and self.generation == self.runtime.session.generation:
                self._context_metadata = {
                    "session": self.runtime.session,
                    "input_stamp": stamp,
                    "metadata": metadata,
                }
            if context is not None:
                self.base = context
                return
        await self.ensure_frame()

    async def ensure_tree(self, tier="T0", purpose="locate"):
        override = self.runtime._override(self.app_id, self.trial_id) if self.app_id else None
        if not t0_read_allowed(override, self.page_id):
            self.native = []
            self.xml_ref = None
            self.tree_done = True
            self.tree_diagnostics["T0"] = "disabled_by_collection_policy"
            self.event(tier, "T0", purpose=purpose, status="forbidden")
            return
        if self.tree_done:
            self.event(tier, "T0", reused=True, purpose=purpose)
            return
        self.tree_done = True
        self.reads["T0"] += 1
        self._detach_base()
        self._begin_input_interval()
        mode = resolve_t0_dump_mode(override, self.page_id)
        with timed("runtime.observe.tree", measurements=self.measurements):
            tree = await asyncio.to_thread(self.runtime.observer.read_tree, mode=mode)
        self.native = list(tree.elements)
        self.tree_package, self.xml_ref = tree.app_package, tree.xml_ref
        # This read replaces T0's state. Missing fields must not inherit an
        # earlier failed/partial tree's status from the reused frame.
        self.tree_diagnostics = {
            **self.tree_diagnostics,
            "T0": None,
            "T0_error": None,
            "tree_complete": None,
            "t0_dump_mode": mode,
            **tree.diagnostics,
        }
        self.event(tier, "T0", purpose=purpose, status="ok" if self.native else "unavailable")

    def _ocr_hints(self):
        return ocr_hints(self.runtime._ui(self.app_id, self.trial_id))

    def _ocr_parameter_key(self):
        backend = self.runtime.cascade.ocr_backend
        return (
            id(backend),
            getattr(backend, "min_confidence", 0.5),
            tuple(self._ocr_hints()) if self.app_id else (),
        )

    def _restore_ocr_resources(self, initial):
        diagnostics = initial.diagnostics
        scope = diagnostics.get("observation_scope", diagnostics.get("input_scope", {}))
        if (
            scope
            != {
                "session_id": self.runtime.session.session_id,
                "device_id": self.runtime.session.device_id,
                "app_id": self.app_id,
                "trial_id": self.trial_id,
            }
            or initial.device_generation != self.generation
            or diagnostics.get("origin_eligible") is False
            or diagnostics.get("back_guard")
            or diagnostics.get("back_only_observation")
        ):
            return
        resources = self._find_ocr_resources(initial)
        if resources is None:
            return
        if resources.parameters == self._ocr_parameter_key():
            self._use_ocr_resources(resources)
        else:
            self.ocr, self.full_ocr, self.crop_ocr = [], None, {}
            self.ocr_done, self.regions = False, set()

    def _find_ocr_resources(self, initial):
        cache = self.runtime.session.ocr_resources
        diagnostics = initial.diagnostics
        ids = (
            initial.observation_id,
            diagnostics.get("source_observation_id"),
            diagnostics.get("observation_reuse", {}).get("from_observation_id"),
        )
        for source_id in ids:
            resources = cache.get(source_id)
            if resources and source_id in self.runtime.session.observations and resources.matches(initial):
                return resources
        return None

    def _use_ocr_resources(self, resources):
        self._ocr_parameters = resources.parameters
        self.full_ocr = resources.full
        self.crop_ocr = dict(resources.crops)

    def _set_region_ocr(self, key, elements):
        view = [element for element in self.ocr if not self._inside_ocr_region(element, key)]
        view.extend(elements)
        if view != self.ocr:
            self._detach_base(view_change=True)
            self.ocr = view
        fallbacks = {tuple(r) for r in self.base.diagnostics.get("ocr_full_fallback_regions", [])}
        fallbacks.update(tuple(r) for r in self.tree_diagnostics.get("ocr_full_fallback_regions", []))
        fallbacks.discard(key)
        self.tree_diagnostics["ocr_full_fallback_regions"] = [list(r) for r in sorted(fallbacks)]

    def _discard_inherited_trial_ocr(self):
        self._detach_base(view_change=True)
        diagnostics = dict(self.base.diagnostics)
        for key in ("trial_ocr_source_observation_id", "ocr_full_fallback_regions", "T1", "T1_error"):
            diagnostics.pop(key, None)
        self.base = self.base.model_copy(update={"diagnostics": diagnostics})
        self.ocr, self.full_ocr, self.crop_ocr = [], None, {}
        self.ocr_done, self.regions, self.ocr_attempts = False, set(), []

    async def ensure_ocr(
        self, tier="T1", purpose="locate", region=None, regional_retry=False, *, required_package=None
    ):
        await self.ensure_frame(tier, purpose)
        if required_package and foreign_verification_package(self.base, required_package):
            self.event(tier, "T1", purpose=purpose, status="foreground_app_changed")
            return
        key = tuple(region.model_dump().values()) if region is not None else None
        inherited = self.base.diagnostics.get("trial_ocr_source_observation_id")
        if region is not None and key in self.regions and not inherited:
            self._set_region_ocr(key, self.crop_ocr.get(key, ()))
            self.event(tier, "T1", reused=True, purpose=purpose)
            return
        if self.ocr_done and not regional_retry and not (inherited and region is not None):
            self.event(tier, "T1", reused=True, purpose=purpose)
            return
        if inherited:
            self._discard_inherited_trial_ocr()
        if region is None:
            self.ocr_done = True
        else:
            self.regions.add(key)
            # A requested crop owns its anchor basis even when recognition fails;
            # retaining a full-frame match would silently change that basis.
            self.crop_ocr[key] = ()
            self._set_region_ocr(key, ())
        backend = self.runtime.cascade.ocr_backend
        self._ocr_parameters = self._ocr_parameter_key()
        if backend is None or not self.base.screenshot_ref:
            self.event(tier, "T1", purpose=purpose, status="unavailable")
            return
        try:
            hints = list(self._ocr_parameters[2]) if self._ocr_parameters is not None else None
            kwargs = {}
            if region is not None:
                reader = getattr(backend, "read_region_candidates", None)
                if not reader:
                    return
                args = (self.base.screenshot_ref, region)
                try:
                    parameters = inspect.signature(reader).parameters.values()
                except (TypeError, ValueError):
                    parameters = ()
                if self.app_id and any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    or (
                        p.name == "hints"
                        and p.kind
                        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                    )
                    for p in parameters
                ):
                    kwargs["hints"] = hints if hints is not None else self._ocr_hints()
            else:
                reader = getattr(backend, "recognize_with_hints", None)
                if reader and self.app_id:
                    args = (self.base.screenshot_ref, hints if hints is not None else self._ocr_hints())
                else:
                    reader, args = backend.recognize, (self.base.screenshot_ref,)
            self.reads["T1"] += 1
            self._detach_base()
            self._begin_input_interval()
            with timed("runtime.observe.ocr", measurements=self.measurements):
                elements = await asyncio.to_thread(reader, *args, **kwargs)
            if any(element.source != "T1" for element in elements):
                raise AgentError("E_OCR_RESULT_INVALID", "OCR must return T1 elements")
            threshold = getattr(backend, "min_confidence", 0.5)
            raw_count = len(elements)
            if region is not None:
                elements = [element for element in elements if element.confidence >= threshold]
                self.crop_ocr[key] = tuple(elements)
            else:
                self.full_ocr = list(elements)
                # A cropped anchor has different OCR geometry from a full-frame
                # anchor. Keep one basis per region, including after a full read.
                elements = [
                    element
                    for element in elements
                    if not any(self._inside_ocr_region(element, area) for area in self.regions)
                ]
            self.ocr_attempts.append(
                {
                    "region": list(key) if key is not None else None,
                    "raw_count": raw_count,
                    "retained_count": len(elements),
                    "status": "ok",
                }
            )
            seen = {element.model_dump_json() for element in self.ocr}
            self.ocr.extend(element for element in elements if element.model_dump_json() not in seen)
            self.tree_diagnostics.update(T1=None, T1_error=None)
            if self.phase == "verify" and self.native:
                self.tree_diagnostics["verification_ocr"] = True
            self.event(tier, "T1", purpose=purpose)
        except Exception as exc:  # Optional OCR failures belong to this tier's fallback.
            self.ocr_attempts.append(
                {"region": list(key) if key is not None else None, "status": "error", "error": str(exc)}
            )
            self.tree_diagnostics["T1"] = str(exc)
            if self.phase == "verify":
                self.tree_diagnostics["verification_ocr_error"] = str(exc)
            self.event(tier, "T1", purpose=purpose, status="error")

    async def ensure_full_ocr_for_region(self, region):
        """Use full-frame geometry for a plain target, retaining other crop anchors."""
        key = tuple(region.model_dump().values())
        if self.full_ocr is None:
            self.ocr_done = False
            await self.ensure_ocr("T1", "regional_fallback")
        if self.full_ocr is None:
            return
        self._set_region_ocr(key, (e for e in self.full_ocr if self._inside_ocr_region(e, key)))
        self.tree_diagnostics["ocr_full_fallback_regions"].append(list(key))

    def _inside_ocr_region(self, element, area):
        x, y = element.bounds.center
        return (
            area[0] <= x / self.base.screen_width < area[2]
            and area[1] <= y / self.base.screen_height < area[3]
        )

    async def observation(self):
        await self.ensure_context()
        return self._publish_observation(self._build_observation())

    def reuse_semantics(self, source, frame):
        """Carry resources after Runtime proves exact pixels and context match."""
        inherited = Scene(
            self.runtime,
            self.app_id,
            self.trial_id,
            page_id=self.page_id,
            element_id=self.element_id,
            phase=self.phase,
            initial=source,
            fixed_method=self.fixed_method,
        )
        inherited.base = frame
        inherited.reads = dict(self.reads)
        inherited.events = list(self.events)
        inherited.measurements = dict(self.measurements)
        observation = inherited._build_observation()
        observation = observation.model_copy(
            update={
                # Exact pixels also retain the page identified by image guards.
                # A frame-only view cannot independently repeat that match.
                "page_id": source.page_id,
                "layout_signature": source.layout_signature,
                "scroll_signature": source.scroll_signature,
                "diagnostics": {
                    **observation.diagnostics,
                    **{
                        key: source.diagnostics[key]
                        for key in ("page_fingerprint", "page_source", "image_guard_digests")
                        if key in source.diagnostics
                    },
                    # Keep the actual acquisition stamp mandatory even when
                    # input occurs between the probe and this pure projection.
                    "input_stamp": frame.diagnostics.get("input_stamp"),
                    **{
                        key: frame.diagnostics[key]
                        for key in ("input_scope", "observation_scope")
                        if key in frame.diagnostics
                    },
                    "semantic_reuse": {
                        "from_observation_id": source.observation_id,
                        "method": "exact_rgb_sha256",
                    },
                },
            }
        )
        return inherited._publish_observation(observation)

    def _build_observation(self):
        # Fixed verification must discard companion resources before computing
        # signatures or identifying a page.
        if self.fixed_method is not None:
            self.native = [e for e in self.native if e.source == "T0"] if self.fixed_method == "T0" else []
            self.ocr = [e for e in self.ocr if e.source == "T1"] if self.fixed_method == "T1" else []
            if self.fixed_method != "T0":
                self.tree_package = None
                self.xml_ref = None
        if self.tree_package and self.base.app_package and self.tree_package != self.base.app_package:
            raise AgentError("E_STALE_OBSERVATION", "App changed between tree and frame acquisition")
        signatures = {}
        if self.tree_done:
            signatures["T0"] = layout_signature(self.native)
        if self.ocr_done or self.ocr:
            signatures["T1"] = layout_signature(self.ocr)
        preferred = "T0" if self.native else "T1" if self.ocr else None
        base_diag = self.base.diagnostics
        if self.fixed_method == "image":
            base_diag = {
                key: value
                for key, value in base_diag.items()
                if key not in {"page_fingerprint", "page_source", "layout_source", "interruptions"}
            }
        diagnostics = {
            **base_diag,
            **self.tree_diagnostics,
            **self._input_diagnostics(),
            "observation_scope": {
                "session_id": self.runtime.session.session_id,
                "device_id": self.runtime.session.device_id,
                "app_id": self.app_id,
                "trial_id": self.trial_id,
            },
            "phase": self.phase,
            "t0_attempted": self.tree_done,
            "t1_attempted": self.ocr_done or bool(self.regions),
            "ocr_complete": self.ocr_done,
            "ocr_regions": [list(r) for r in sorted(self.regions)],
            "ocr_attempts": list(self.ocr_attempts),
            "layout_signatures": signatures,
            "scroll_signatures": {
                "T0": signatures.get("T0"),
                "T1": None,
            },
            "resource_reads": dict(self.reads),
            "resource_events": list(self.events),
            "timings_ms": {**base_diag.get("timings_ms", {}), **self.measurements},
        }
        diagnostics["app_package_source"] = (
            "xml" if self.tree_package else base_diag.get("app_package_source")
        )
        for key in ("T0", "T0_error", "tree_complete", "T1", "T1_error"):
            if key in self.tree_diagnostics and self.tree_diagnostics[key] is None:
                diagnostics.pop(key, None)
        if preferred:
            diagnostics["layout_source"] = preferred
        observation = self.base.model_copy(
            update={
                "elements": [*self.native, *self.ocr],
                "xml_ref": self.xml_ref,
                "app_package": self.base.app_package or self.tree_package,
                "layout_signature": signatures.get(preferred, self.base.layout_signature),
                "scroll_signature": signatures.get("T0") if self.native else None,
                "device_generation": self.generation,
                "diagnostics": diagnostics,
            }
        )
        # A resource enrichment retains the frame identity, but its current
        # semantic data are always re-identified by Runtime from actual evidence.
        if self.fixed_method == "image":
            observation = observation.model_copy(update={"page_id": None})
        else:
            observation = self.runtime._identify_observation(observation, self.app_id, self.trial_id)
        if self.app_id:
            allowed = t0_read_allowed(
                self.runtime._override(self.app_id, self.trial_id), observation.page_id or self.page_id
            )
            observation = observation.model_copy(
                update={"diagnostics": {**observation.diagnostics, "t0_allowed": allowed}}
            )
        return observation

    def _publish_observation(self, observation):
        registered = self.runtime.session.observations.get(observation.observation_id)
        resource_keys = (
            "input_stamp",
            "T0",
            "T0_error",
            "T1",
            "T1_error",
            "t0_dump_mode",
            "t0_attempted",
            "t1_attempted",
            "ocr_complete",
            "ocr_regions",
            "ocr_full_fallback_regions",
        )
        if (
            registered is not None
            # Only unchanged locating views retain their registered diagnostics.
            # Verification and phase transitions must publish this pass's events.
            and self.phase == "locate"
            and self.fixed_method is None
            and registered.diagnostics.get("phase") == self.phase
            and (
                observation.observation_id == self.inherited_source_id
                or observation.observation_id in self.runtime.session.ocr_resources
            )
            and registered.model_dump(exclude={"diagnostics"})
            == observation.model_dump(exclude={"diagnostics"})
            and all(
                registered.diagnostics.get(key) == observation.diagnostics.get(key) for key in resource_keys
            )
        ):
            return registered
        self.runtime._remember_observation(observation)
        self._remember_ocr_resources(observation)
        return observation

    def _remember_ocr_resources(self, observation):
        if self._ocr_parameters is not None and observation.screenshot_ref:
            self.runtime.session.ocr_resources[observation.observation_id] = OCRResources(
                source_id=observation.observation_id,
                screenshot_ref=observation.screenshot_ref,
                binding=ocr_binding(observation),
                parameters=self._ocr_parameters,
                full=tuple(self.full_ocr) if self.full_ocr is not None else None,
                crops=tuple(self.crop_ocr.items()),
            )
            cache = self.runtime.session.ocr_resources
            for source_id in cache.keys() - self.runtime.session.observations.keys():
                del cache[source_id]
