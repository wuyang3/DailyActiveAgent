"""Learn verified coordinates and apply them to the current session and YAML.

Runtime owns serialization, action delivery and the point at which learning runs.
The learner receives the current session for each operation and performs no device I/O.
"""

from datetime import datetime, timezone

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import resolve_order
from phone_agent.common.models import (
    ActionRequest,
    AppOverride,
    CachedCoordinate,
    LearningUpdate,
    LocatorConditions,
    Observation,
)
from phone_agent.perception.cascade import condition_mismatches
from phone_agent.perception.image_guards import build_image_guards, evaluate_image_guards
from phone_agent.runtime.verification import is_specific_postcondition


class CoordinateLearner:
    def __init__(self, store, *, ui, override, needs_pointer):
        self.store = store
        self.ui, self.override, self.needs_pointer = ui, override, needs_pointer
        self.counts: dict[tuple, tuple[int, CachedCoordinate]] = {}

    async def learn(self, session, request, target, record):
        result = record["result"]
        if (
            request.trial_id
            or not self.needs_pointer(request)
            or request.target.relative_offset is not None
            or not target.element_id
            or result.get("status") != "success"
            or result.get("verification") != "confirmed"
            or not is_specific_postcondition(request.expected_change)
            or result.get("verification_scope") == "observed_change"
            or result.get("verification_plan", {}).get("method") == "image_change"
            or result["resolved"]["layer"] not in {"T0", "T1"}
            or session.control_state != "agent_active"
        ):
            return None
        ui = self.ui(target.app_id)
        page = next((p for p in ui.pages if p.page_id == target.page_id), None)
        element = (
            next((e for e in page.elements if e.element_id == target.element_id), None) if page else None
        )
        if element is None or element.coordinate_learning == "off":
            return None
        order = resolve_order(self.override(target.app_id), target.page_id, target.element_id)
        if "T4" not in order:
            return None
        before = Observation.model_validate(record["before"])
        if before.page_id != target.page_id or before.keyboard_open is None:
            return {"status": "unavailable", "reason": "complete_target_context_required"}
        point = tuple(result["resolved"]["coordinates"])
        conditions = dict(
            page_id=before.page_id,
            page_fingerprint=before.diagnostics.get("page_fingerprint"),
            screen_width=before.screen_width,
            screen_height=before.screen_height,
            orientation=before.orientation,
            keyboard_open=before.keyboard_open,
        )
        try:
            guards = build_image_guards(before, page, point)
            cond = LocatorConditions(**conditions, guard="image", image_guards=guards)
        except (AgentError, OSError, ValueError):
            signature = before.diagnostics.get("layout_signatures", {}).get("T0")
            if result["resolved"]["layer"] != "T0" or not signature:
                return {"status": "unavailable", "reason": "verified_image_or_structure_guard_required"}
            cond = LocatorConditions(
                **conditions,
                guard="structure",
                signature_source="T0",
                layout_signature=signature,
                scroll_position=before.scroll_signature,
            )
        coordinate = CachedCoordinate(
            x=point[0], y=point[1], conditions=cond, verified_at=datetime.now(timezone.utc).isoformat()
        )
        key = (
            target.app_id,
            target.page_id,
            target.element_id,
            before.screen_width,
            before.screen_height,
            before.orientation,
            before.keyboard_open,
        )
        count = 1
        previous = self.counts.get(key)
        if previous:
            previous_count, previous_coordinate = previous
            evidence = before
            if previous_coordinate.conditions.guard == "image":
                try:
                    digests = evaluate_image_guards(before, previous_coordinate.conditions.image_guards)
                    evidence = before.model_copy(
                        update={
                            "diagnostics": {
                                **before.diagnostics,
                                "image_guard_digests": digests,
                            }
                        }
                    )
                except (AgentError, OSError, ValueError):
                    evidence = before
            if not condition_mismatches(previous_coordinate.conditions, evidence):
                target_guards = [
                    g for g in previous_coordinate.conditions.image_guards if g.purpose == "target"
                ]
                compatible = (
                    any(
                        g.region.left <= point[0] / before.screen_width < g.region.right
                        and g.region.top <= point[1] / before.screen_height < g.region.bottom
                        for g in target_guards
                    )
                    if target_guards
                    else point == (previous_coordinate.x, previous_coordinate.y)
                )
                if compatible:
                    count = previous_count + 1
        self.counts[key] = (count, coordinate)
        required = 1 if element.coordinate_learning == "fixed" else 2
        if count < required:
            return {"status": "observing", "successes": count, "required": required}
        update = LearningUpdate(
            action_id=result["action_id"],
            app_id=target.app_id,
            page_id=target.page_id,
            element_id=target.element_id,
            coordinate=coordinate,
            order=["T4", *[tier for tier in order if tier != "T4"]],
        )
        applied = await self.apply(session, update)
        return {
            **applied,
            "successes": count,
            "required": required,
            "target": {"app_id": target.app_id, "page_id": target.page_id, "element_id": target.element_id},
        }

    async def apply(self, session, update: LearningUpdate) -> dict:
        record = session.actions.get(update.action_id)
        if (
            not record
            or record["result"].get("verification") != "confirmed"
            or record["result"].get("status") != "success"
            or record["result"].get("evidence_error")
            or session.control_state != "agent_active"
        ):
            raise AgentError("E_UNVERIFIED_LEARNING", "A confirmed action in this session is required")
        request = ActionRequest.model_validate(record["request"])
        if not self.needs_pointer(request):
            raise AgentError("E_UNVERIFIED_LEARNING", "Coordinate learning requires a pointer action")
        if request.trial_id or request.target.relative_offset is not None:
            raise AgentError(
                "E_UNVERIFIED_LEARNING",
                "Relative anchor actions cannot teach anchor coordinates or policy",
            )
        result = record["result"]
        if (
            not request.expected_change
            or request.expected_change.type == "changed"
            or (
                request.target.app_id,
                result["resolved"]["page_id"],
                request.target.element_id,
            )
            != (update.app_id, update.page_id, update.element_id)
        ):
            raise AgentError("E_UNVERIFIED_LEARNING", "Learning must match an explicitly verified target")
        before = Observation.model_validate(record["before"])
        if update.coordinate:
            coordinate = update.coordinate
            cond = coordinate.conditions
            if result["resolved"]["layer"] not in ("T0", "T1") or list((coordinate.x, coordinate.y)) != list(
                result["resolved"]["coordinates"]
            ):
                raise AgentError(
                    "E_UNVERIFIED_LEARNING", "Coordinates need this action's structural location"
                )
            expected_conditions = {
                "page_id": before.page_id,
                "page_fingerprint": before.diagnostics.get("page_fingerprint"),
                "screen_width": before.screen_width,
                "screen_height": before.screen_height,
                "orientation": before.orientation,
                "keyboard_open": before.keyboard_open,
            }
            if any(value is None for value in expected_conditions.values()) or any(
                getattr(cond, key) != value for key, value in expected_conditions.items()
            ):
                raise AgentError("E_UNVERIFIED_LEARNING", "Coordinate context differs from action evidence")
            if cond.guard == "legacy":
                if (
                    before.scroll_signature is None
                    or before.layout_signature is None
                    or cond.scroll_position != before.scroll_signature
                    or cond.layout_signature != before.layout_signature
                ):
                    raise AgentError(
                        "E_UNVERIFIED_LEARNING", "Legacy layout conditions need complete evidence"
                    )
            elif cond.guard == "image":
                ui = self.ui(update.app_id, request.trial_id)
                page = next((p for p in ui.pages if p.page_id == before.page_id), None)
                try:
                    expected_guards = build_image_guards(before, page, (coordinate.x, coordinate.y))
                except (AgentError, OSError, ValueError) as exc:
                    raise AgentError("E_UNVERIFIED_LEARNING", "Image guard evidence is unavailable") from exc
                if cond.image_guards != expected_guards:
                    raise AgentError("E_UNVERIFIED_LEARNING", "Image guards differ from action evidence")
            elif condition_mismatches(cond, before):
                raise AgentError("E_UNVERIFIED_LEARNING", "Structural conditions differ from action evidence")
        override = self.override(update.app_id).model_dump(mode="json")
        if update.coordinate:
            override["coordinate_overrides"].setdefault(update.page_id, {})[update.element_id] = (
                update.coordinate.model_dump(mode="json")
            )
        if update.stale is not None:
            cache = override["coordinate_overrides"].get(update.page_id, {}).get(update.element_id)
            if not cache:
                raise AgentError("E_UNVERIFIED_LEARNING", "No coordinate exists to update stale state")
            cache["stale"] = update.stale
        if update.order is not None:
            if not update.order or len(set(update.order)) != len(update.order):
                raise AgentError("E_INVALID_POLICY", "Order must contain distinct tiers")
            cache = override["coordinate_overrides"].get(update.page_id, {}).get(update.element_id)
            if update.order[0] == "T4" and (not cache or cache["stale"]):
                raise AgentError("E_INVALID_POLICY", "T4 promotion needs an available coordinate")
            override["locator_policy"].setdefault(update.page_id, {})[update.element_id] = update.order
        session.effective_adjustments[update.app_id] = AppOverride.model_validate(override)
        # Merge unsaved fields for this target before attempting persistence.
        # A later order-only update must not erase an earlier unsaved coordinate.
        dirty_keys = [
            key
            for key, value in session.persistence_dirty.items()
            if (value["app_id"], value["page_id"], value["element_id"])
            == (update.app_id, update.page_id, update.element_id)
        ]
        merged = update.model_dump(mode="json")
        for key in dirty_keys:
            old = session.persistence_dirty[key]
            for field in ("coordinate", "order", "stale"):
                # A complete replacement owns its stale state. An older failed
                # stale-only patch must not invalidate the newly learned point.
                if field == "stale" and update.coordinate is not None:
                    continue
                if merged[field] is None:
                    merged[field] = old[field]
        for key in dirty_keys:
            session.persistence_dirty.pop(key)
        session.persistence_dirty[update.action_id] = merged
        try:
            persisted = self.store.write_learning(session.device_id, LearningUpdate.model_validate(merged))
        except Exception as exc:
            return {"status": "session_applied", "persisted": False, "error": str(exc)}
        session.persistence_dirty.pop(update.action_id, None)
        return {"status": "session_applied", "persisted": True, "storage": persisted}
