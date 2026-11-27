"""Native target continuity and task-local facts, derived only from registered evidence."""

import asyncio
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter_ns

from phone_agent.common.errors import AgentError
from phone_agent.common.locator_merge import t0_read_allowed
from phone_agent.common.models import Observation
from phone_agent.perception.t0_semantics import evaluate_t0_target, native_view


@dataclass(frozen=True)
class T0ActionGuard:
    name: str
    app_id: str
    page_id: str
    element_id: str
    observation_id: str
    trial_id: str | None
    expected: tuple[tuple[str, object], ...]
    reader: Callable[[Observation], Mapping[str, object]]


@dataclass
class _Lease:
    runtime: object
    session: object
    generation: int
    guard: T0ActionGuard
    owner: object
    active: bool = True


_ACTIVE: ContextVar[_Lease | None] = ContextVar("t0_action_context", default=None)


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class T0SemanticMixin:
    @contextmanager
    def t0_action_context(self, guard: T0ActionGuard):
        if not isinstance(guard, T0ActionGuard) or not callable(guard.reader):
            raise AgentError("E_PRECONDITION", "A native action context requires a software fact reader")
        if (
            type(guard.expected) is not tuple
            or not guard.expected
            or len(dict(guard.expected)) != len(guard.expected)
            or any(
                not name or value is None or type(value) not in {str, int, bool}
                for name, value in guard.expected
            )
        ):
            raise AgentError("E_PRECONDITION", "A native action context requires complete scalar facts")
        lease = _Lease(self, self.session, self.session.generation, guard, _task())
        token = _ACTIVE.set(lease)
        try:
            yield
        finally:
            lease.active = False
            _ACTIVE.reset(token)

    def _t0_core_proof(self, request, original, current, located, *, guard_only=False):
        active = _ACTIVE.get()
        if request.action_type != "tap" or located is None or located.get("layer") != "T0":
            return None
        if guard_only and active is None:
            return None
        started = perf_counter_ns()

        def failed(reason):
            return {
                "method": "t0_core_fields",
                "matched": False,
                "from": original.observation_id,
                "to": current.observation_id,
                "reason": reason,
            }

        session, generation, guard = self.session, self.session.generation, None
        if active is not None:
            guard = active.guard
            if (
                not active.active
                or active.runtime is not self
                or active.owner is not _task()
                or active.session is not session
                or active.generation != generation
                or session.control_state != "agent_active"
                or request.origin is None
                or request.origin.observation_id != guard.observation_id
                or request.target.app_id != guard.app_id
                or request.target.page_id != guard.page_id
                or request.target.element_id != guard.element_id
                or request.trial_id != guard.trial_id
                or original.observation_id != guard.observation_id
            ):
                return failed("native_guard_binding_mismatch")
        target = request.target
        if (
            target.coordinates is not None
            or target.index is not None
            or target.relative_offset is not None
            or not target.page_id
            or not (target.element_id or target.text)
            or located.get("anchor_element") is not None
            or not t0_read_allowed(self._override(target.app_id, request.trial_id), target.page_id)
        ):
            return failed("semantic_target_required") if guard is not None else None
        resolved = self._resolved(target, request.trial_id)
        if "T0" not in resolved.order:
            return failed("native_target_policy_excludes_t0") if guard is not None else None
        scope = {
            "session_id": session.session_id,
            "device_id": session.device_id,
            "app_id": target.app_id,
            "trial_id": request.trial_id,
        }
        for obs in (original, current):
            registered = session.observations.get(obs.observation_id)
            if (
                session.control_state != "agent_active"
                or registered is None
                or registered.model_dump() != obs.model_dump()
                or obs.device_generation != generation
                or obs.diagnostics.get("device_id") != session.device_id
                or obs.diagnostics.get("origin_eligible") is False
                or obs.diagnostics.get("back_guard")
                or any(
                    key in obs.diagnostics and obs.diagnostics[key] != scope
                    for key in ("observation_scope", "input_scope")
                )
            ):
                return failed("source_scope_or_registration_mismatch")
        proof, _ = evaluate_t0_target(
            original, current, self._ui(target.app_id, request.trial_id), target, resolved.structural
        )
        if guard is None:
            proof["elapsed_ms"] = (perf_counter_ns() - started) / 1_000_000
            return proof
        proof.update(
            context_name=guard.name,
            expected_facts=dict(guard.expected),
            reader=getattr(guard.reader, "__module__", type(guard.reader).__module__)
            + "."
            + getattr(guard.reader, "__qualname__", type(guard.reader).__qualname__),
        )
        if proof["matched"]:
            try:
                values = [
                    dict(guard.reader(native_view(o).model_copy(deep=True))) for o in (original, current)
                ]
                selected = [{key: facts.get(key) for key, _ in guard.expected} for facts in values]
                proof.update(before_facts=selected[0], current_facts=selected[1])
                if any(
                    facts != dict(guard.expected)
                    or any(type(facts[key]) is not type(value) for key, value in guard.expected)
                    for facts in selected
                ):
                    proof.update(matched=False, reason="required_business_facts_missing_or_changed")
                else:
                    proof["reason"] = "core_target_and_business_facts_match"
            except Exception as exc:
                proof.update(matched=False, reason="business_facts_unreadable", detail=str(exc))
        proof["elapsed_ms"] = (perf_counter_ns() - started) / 1_000_000
        return proof

    def _t0_refresh_target(self, request, current, ui, target):
        # Re-run the existing locator resolver against only already acquired T0.
        refreshed, effective = self._locate(request, native_view(current), ui)
        if (
            refreshed.get("status") != "located"
            or refreshed.get("layer") != "T0"
            or effective.page_id != target.page_id
        ):
            raise AgentError("E_STALE_OBSERVATION", "Current native target could not be uniquely rebound")
        return refreshed, effective
