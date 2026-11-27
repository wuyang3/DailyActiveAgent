"""Explicit pending trials; only Runtime may supply action verification facts.

The overlay is a list of target mappings, consumed only by the owning trial.
The store keeps candidate contents immutable while recording per-target commits
separately, so ``content_hash`` remains stable across partial commits.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import uuid4

from phone_agent.common.errors import AgentError


class PendingStore(Protocol):
    def load_pending(self, pending_id: str) -> dict: ...

    def query_knowledge(self, target_type: str, identifier: str) -> dict: ...

    def commit_pending_target(self, pending_id: str, target_id: str, expected_hash: str) -> dict: ...


def _strings(value: Any, label: str, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise AgentError("E_INVALID_PENDING", f"{label} must be a list of nonempty strings")
    if len(set(value)) != len(value) or (not allow_empty and not value):
        raise AgentError("E_INVALID_PENDING", f"{label} must contain distinct values")
    return value


def _check_coordinates(value: Any) -> None:
    if isinstance(value, dict):
        if "coordinate_overrides" in value:
            raise AgentError("E_COORDINATE_WRITE_FORBIDDEN", "pending trials cannot write coordinates")
        for child in value.values():
            _check_coordinates(child)
    elif isinstance(value, list):
        for child in value:
            _check_coordinates(child)


def _ordered_targets(targets: list[dict]) -> list[str]:
    by_id: dict[str, dict] = {}
    for target in targets:
        if not isinstance(target, dict):
            raise AgentError("E_INVALID_PENDING", "each target must be a mapping")
        if target.get("target_type") not in {"ui", "device"}:
            raise AgentError(
                "E_UNKNOWN_TARGET_TYPE", "Unknown pending target type", target_type=target.get("target_type")
            )
        target_id = target.get("target_id")
        if not isinstance(target_id, str) or not target_id.strip() or target_id in by_id:
            raise AgentError("E_INVALID_PENDING", "target_id must be nonempty and unique")
        if not isinstance(target.get("payload"), dict):
            raise AgentError("E_INVALID_PENDING", "target payload must be a mapping", target_id=target_id)
        requirements = target.get("verification_requirements", {})
        if not isinstance(requirements, dict):
            raise AgentError("E_INVALID_PENDING", "verification_requirements must be a mapping")
        _strings(requirements.get("required_steps", []), "required_steps")
        _strings(target.get("dependencies", []), "dependencies")
        by_id[target_id] = target
    ordered: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(target_id: str) -> None:
        if target_id not in by_id:
            raise AgentError("E_INVALID_PENDING", "unknown target dependency", target_id=target_id)
        if target_id in visiting:
            raise AgentError("E_PENDING_DEPENDENCY_CYCLE", "candidate dependencies contain a cycle")
        if target_id in visited:
            return
        visiting.add(target_id)
        for dependency in by_id[target_id].get("dependencies", []):
            visit(dependency)
        visiting.remove(target_id)
        visited.add(target_id)
        ordered.append(target_id)

    for target_id in by_id:
        visit(target_id)
    return ordered


@dataclass
class _Trial:
    pending_id: str
    pending_hash: str
    candidate: dict
    order: list[str]
    actions: dict[str, dict] = field(default_factory=dict)
    result: dict | None = None


class TrialManager:
    """Session-local trial ledger with explicit, evidence-gated finalization.

    ``note_action`` is an internal Runtime callback, never an Agent-facing tool.
    A confirmed result counts only with an explicit request postcondition and
    archived Observation references. The latest action for a step is authoritative.
    Every required step must actually use its target. ``final_step_id`` may bind
    an additional final task check; otherwise the last required step is final.
    """

    def __init__(self, store: PendingStore, session_id: str):
        self.store = store
        self.session_id = session_id
        self._trials: dict[str, _Trial] = {}
        self._action_trials: dict[str, str] = {}

    def start(self, skill_id: str, pending_id: str) -> dict:
        candidate = deepcopy(self.store.load_pending(pending_id))
        if not isinstance(candidate, dict) or candidate.get("pending_id", pending_id) != pending_id:
            raise AgentError("E_INVALID_PENDING", "pending identity does not match")
        if candidate.get("skill_id") != skill_id:
            raise AgentError("E_PENDING_SKILL_MISMATCH", "candidate belongs to a different skill")
        content_hash = candidate.get("content_hash")
        if not isinstance(content_hash, str) or not content_hash:
            raise AgentError("E_INVALID_PENDING", "store must supply candidate content_hash")
        targets = candidate.get("targets")
        if not isinstance(targets, list) or not targets:
            raise AgentError("E_INVALID_PENDING", "pending must contain targets")
        order = _ordered_targets(targets)
        _check_coordinates(targets)
        for target in targets:
            payload = target.get("payload")
            if target.get("target_type") == "device" and isinstance(payload, dict):
                overrides = payload.get("overrides", {})
                for override in overrides.values() if isinstance(overrides, dict) else ():
                    if not isinstance(override, dict):
                        continue
                    if override.get("default_locator_policy") is not None or override.get(
                        "page_locator_policy"
                    ):
                        raise AgentError(
                            "E_INVALID_POLICY", "App/page collection policies require manual knowledge writes"
                        )
        for owner in [candidate, *(t.get("verification_requirements", {}) for t in targets)]:
            if "final_step_id" in owner and (
                not isinstance(owner["final_step_id"], str) or not owner["final_step_id"].strip()
            ):
                raise AgentError("E_INVALID_PENDING", "final_step_id must be a nonempty string")
        trial_id = f"trial_{uuid4().hex}"
        self._trials[trial_id] = _Trial(pending_id, content_hash, candidate, order)
        # Explicit allowlist: candidate-supplied confirmation/evidence is never an overlay fact.
        overlay = [
            {
                key: deepcopy(value)
                for key, value in target.items()
                if key in {"target_id", "target_type", "identifier", "app_id", "device_id", "payload"}
            }
            for target in targets
        ]
        return {
            "trial_id": trial_id,
            "session_id": self.session_id,
            "pending_id": pending_id,
            "pending_hash": content_hash,
            "targets": deepcopy(targets),
            "overlay": overlay,
            "action_requirements": self.action_requirements(trial_id),
        }

    def _get(self, trial_id: str) -> _Trial:
        try:
            return self._trials[trial_id]
        except KeyError as exc:
            raise AgentError(
                "E_TRIAL_NOT_FOUND",
                "trial does not belong to this session",
                trial_id=trial_id,
                field="trial_id",
                possibly_delivered=False,
            ) from exc

    def discard_empty(self, trial_id: str) -> None:
        """Roll back failed initialization without discarding action/finalization facts."""
        trial = self._get(trial_id)
        if trial.actions or trial.result is not None:
            raise AgentError(
                "E_TRIAL_CONFLICT", "Cannot discard a trial with recorded facts", trial_id=trial_id
            )
        del self._trials[trial_id]

    def action_requirements(self, trial_id: str) -> dict:
        trial = self._get(trial_id)
        return {
            "trial_id": trial_id,
            "required_fields": ["trial_id", "step_id"],
            "steps_by_target": {
                target["target_id"]: list(
                    target.get("verification_requirements", {}).get("required_steps", [])
                )
                for target in trial.candidate["targets"]
            },
        }

    def validate_action(self, trial_id: str, step_id: str | None) -> None:
        """Check explicit action parameters against session facts, without I/O."""
        trial = self._get(trial_id)
        if trial.result is not None:
            raise AgentError(
                "E_TRIAL_CLOSED",
                "trial is already finalized",
                trial_id=trial_id,
                field="trial_id",
                possibly_delivered=False,
            )
        if not isinstance(step_id, str) or not step_id.strip():
            raise AgentError(
                "E_INVALID_TRIAL_ACTION",
                "step_id is required for trial actions",
                trial_id=trial_id,
                field="step_id",
                possibly_delivered=False,
                action_requirements=self.action_requirements(trial_id),
            )

    def snapshot(self, trial_id: str) -> dict:
        """Detached internal facts for Runtime's additional verification gates."""
        trial = self._get(trial_id)
        return deepcopy(
            {
                "pending_id": trial.pending_id,
                "pending_hash": trial.pending_hash,
                "candidate": trial.candidate,
                "actions": trial.actions,
                "result": trial.result,
                "order": trial.order,
            }
        )

    def coverage_reason(self, trial_id: str, target_id: str) -> str | None:
        """Internal read-only coverage check; does not close or commit a trial."""
        trial = self._get(trial_id)
        target = next((t for t in trial.candidate["targets"] if t["target_id"] == target_id), None)
        if target is None:
            raise AgentError("E_INVALID_TRIAL_TARGET", "target does not belong to this trial")
        return self._coverage(trial, target)[1]

    @staticmethod
    def _target_file(target: dict) -> tuple[str, str]:
        kind = target["target_type"]
        field = {"ui": "app_id", "device": "device_id"}[kind]
        return kind, target.get("identifier", target.get(field))

    def read_set_state(
        self,
        trial_id: str,
        *,
        target_id: str | None = None,
        applied_results: dict[str, dict] | None = None,
        for_commit: bool = False,
    ) -> dict:
        """Check source baselines and committed dependencies without changing facts.

        Pending write baselines are included in previews. During commit their
        atomic CAS remains owned by the store; source hashes and already applied
        dependency files are rechecked here before each remaining write.
        """
        trial = self._get(trial_id)
        current = self.store.load_pending(trial.pending_id)
        return self._read_set_state(
            trial,
            current,
            self._knowledge_hash,
            target_id=target_id,
            applied_results=applied_results,
            for_commit=for_commit,
        )

    def _knowledge_hash(self, key: tuple[str, str]) -> str | None:
        try:
            return self.store.query_knowledge(*key)["content_hash"]
        except AgentError as exc:
            if exc.code != "E_FILE_NOT_FOUND":
                raise
            return None

    def _read_set_state(
        self, trial, current, read_hash, *, target_id=None, applied_results=None, for_commit=False
    ):
        """Project declared files/dependencies against the supplied current facts."""
        if current.get("content_hash") != trial.pending_hash:
            raise AgentError("E_PENDING_HASH_MISMATCH", "candidate changed after trial start")
        targets = {item["target_id"]: item for item in trial.candidate["targets"]}
        if target_id is not None and target_id not in targets:
            raise AgentError("E_INVALID_TRIAL_TARGET", "target does not belong to this trial")
        committed = {
            key: value
            for key, value in current.get("target_results", {}).items()
            if value.get("status") == "applied"
        }
        for value in (trial.result or {}).get("targets", []):
            if value.get("status") == "applied":
                committed[value["target_id"]] = value
        committed.update(
            {key: value for key, value in (applied_results or {}).items() if value.get("status") == "applied"}
        )
        files = {}
        groups = {}
        for key, item in targets.items():
            if "expected_hash" in item:
                groups.setdefault(self._target_file(item), []).append(key)
        duplicate_files = [
            {"target_type": kind, "identifier": identifier, "target_ids": ids}
            for (kind, identifier), ids in groups.items()
            if len(ids) > 1
        ]

        def include(key, expected, source):
            entry = files.setdefault(key, {"declared_hashes": [], "sources": []})
            if expected not in entry["declared_hashes"]:
                entry["declared_hashes"].append(expected)
            entry["sources"].append(source)

        selected = set()

        def select(key):
            if key not in selected:
                selected.add(key)
                for dependency in targets[key].get("dependencies", []):
                    select(dependency)

        for key in targets if target_id is None else [target_id]:
            select(key)
        for key in selected:
            item = targets[key]
            if "expected_hash" in item and (not for_commit or key in committed):
                include(self._target_file(item), item["expected_hash"], f"target:{key}")
        for kind, expected in trial.candidate.get("base_hashes", {}).items():
            if kind not in {"ui", "device"}:
                raise AgentError("E_INVALID_PENDING", "Unknown candidate read-set type", target_type=kind)
            identifier = trial.candidate.get("app_id" if kind == "ui" else "device_id")
            if identifier is None:
                identities = {
                    self._target_file(item)[1] for item in targets.values() if item["target_type"] == kind
                }
                identifier = next(iter(identities)) if len(identities) == 1 else None
            if not identifier:
                raise AgentError(
                    "E_INVALID_PENDING", "Candidate read-set identity is missing", target_type=kind
                )
            include((kind, identifier), expected, f"base_hashes.{kind}")
        checks = []
        for (kind, identifier), entry in files.items():
            owners = groups.get((kind, identifier), [])
            applied = [key for key in owners if key in committed]
            expected = (
                committed[applied[0]].get("memory_content_hash") if applied else entry["declared_hashes"][0]
            )
            actual = read_hash((kind, identifier))
            valid = actual == expected and (not applied or bool(expected))
            if not applied and len(entry["declared_hashes"]) != 1:
                valid = False
            checks.append(
                {
                    "target_type": kind,
                    "identifier": identifier,
                    "expected_hash": expected,
                    "actual_hash": actual,
                    "status": "matched" if valid else "conflict",
                    "expected_source": "committed_target" if applied else "candidate",
                    "applied_target_ids": applied,
                    **entry,
                }
            )
        conflicts = [entry for entry in checks if entry["status"] == "conflict"]
        reason = "same_file_targets_need_merge" if duplicate_files else "E_CONFLICT" if conflicts else None
        return {
            "reason": reason,
            "files": checks,
            "conflicts": conflicts,
            "same_file_targets": duplicate_files,
            "candidate_hash": trial.pending_hash,
        }

    def get_state(self, trial_id: str, *, before_commit: Callable[[dict], str | None] | None = None) -> dict:
        """Inspect coverage, dependencies and current CAS without closing the trial.

        The Runtime's read-only verification gate may supply additional reasons.
        This is a point-in-time preview; finalize rechecks all facts before writing.
        """
        trial = self._get(trial_id)
        current = self.store.load_pending(trial.pending_id)
        if current.get("content_hash") != trial.pending_hash:
            raise AgentError("E_PENDING_HASH_MISMATCH", "candidate changed after trial start")
        latest = {action["step_id"]: action for action in trial.actions.values()}
        previous = {item["target_id"]: item for item in (trial.result or {}).get("targets", [])}
        targets = {target["target_id"]: target for target in trial.candidate["targets"]}
        read_set = self._read_set_state(trial, current, self._knowledge_hash)
        hashes = {
            (entry["target_type"], entry["identifier"]): entry["actual_hash"] for entry in read_set["files"]
        }
        ready = set()
        results = []
        missing_actions = []
        for target_id in trial.order:
            target = targets[target_id]
            applied = previous.get(target_id, {}).get("status") == "applied"
            requirements = target.get("verification_requirements", {})
            steps = requirements.get("required_steps", [])
            missing, coverage = self._coverage(trial, target, latest=latest)
            if applied:
                missing = []
            missing_actions.extend({"target_id": target_id, **item} for item in missing)
            verification = before_commit(deepcopy(target)) if before_commit and not applied else None
            kind, identifier = self._target_file(target)
            target_read_set = self._read_set_state(trial, current, hashes.__getitem__, target_id=target_id)
            own = next(
                (
                    entry
                    for entry in target_read_set["files"]
                    if (entry["target_type"], entry["identifier"]) == (kind, identifier)
                ),
                None,
            )
            cas = {
                "expected_hash": own["expected_hash"] if own else target.get("expected_hash"),
                "actual_hash": own["actual_hash"] if own else None,
                "status": own["status"] if own else "unbound",
            }
            dependencies = target.get("dependencies", [])
            blocked_dependencies = [dependency for dependency in dependencies if dependency not in ready]
            reason = target_read_set["reason"] or (None if applied else coverage or verification)
            if reason is None and blocked_dependencies:
                reason = "dependency_not_verified"
            if reason is None and cas["status"] == "conflict":
                reason = "E_CONFLICT"
            if reason is None:
                ready.add(target_id)
            results.append(
                {
                    "target_id": target_id,
                    "target_type": target["target_type"],
                    "identifier": identifier,
                    "status": "applied" if applied else "ready" if reason is None else "pending",
                    "reason": reason,
                    "coverage_reason": None if applied else coverage,
                    "verification_reason": verification,
                    "required_steps": deepcopy(steps),
                    "missing_steps": missing,
                    "dependencies": deepcopy(dependencies),
                    "blocked_dependencies": blocked_dependencies,
                    "cas_precheck": cas,
                    "read_set_precheck": target_read_set,
                }
            )
        return {
            "trial_id": trial_id,
            "session_id": self.session_id,
            "pending_id": trial.pending_id,
            "pending_hash": trial.pending_hash,
            "candidate_hash": trial.pending_hash,
            "reason": read_set["reason"],
            "read_set_precheck": read_set,
            "status": trial.result["status"] if trial.result is not None else "open",
            "closed": trial.result is not None,
            "ready_to_finalize": len(ready) == len(targets),
            "action_ids": list(trial.actions),
            "missing_actions": missing_actions,
            "targets": results,
            "result": deepcopy(trial.result),
            "precheck_only": True,
        }

    def note_action(
        self,
        trial_id: str,
        step_id: str,
        action_id: str,
        used_targets: list[str],
        verification: Any,
        observation_refs: list[str],
        request_expected: bool,
    ) -> None:
        self.validate_action(trial_id, step_id)
        trial = self._get(trial_id)
        if not isinstance(action_id, str) or not action_id:
            raise AgentError("E_INVALID_TRIAL_ACTION", "action_id and step_id are required")
        _strings(used_targets, "used_targets")
        _strings(observation_refs, "observation_refs")
        if not isinstance(request_expected, bool):
            raise AgentError("E_INVALID_TRIAL_ACTION", "request_expected must be a boolean")
        if not set(used_targets).issubset(trial.order):
            raise AgentError("E_INVALID_TRIAL_ACTION", "action references targets outside this trial")
        if action_id in self._action_trials and self._action_trials[action_id] != trial_id:
            raise AgentError("E_INVALID_TRIAL_ACTION", "action is already bound to another trial")
        record = deepcopy(
            {
                "step_id": step_id,
                "action_id": action_id,
                "used_targets": used_targets,
                "verification": verification,
                "observation_refs": observation_refs,
                "request_expected": request_expected,
            }
        )
        if action_id in trial.actions:
            if trial.actions[action_id] != record:
                raise AgentError("E_INVALID_TRIAL_ACTION", "action facts cannot be rewritten")
            return
        trial.actions[action_id] = record
        self._action_trials[action_id] = trial_id

    @staticmethod
    def _confirmed(action: dict | None) -> bool:
        if action is None:
            return False
        verification = action["verification"]
        result = verification.get("result") if isinstance(verification, dict) else verification
        return (
            result == "confirmed" and action["request_expected"] is True and bool(action["observation_refs"])
        )

    def _coverage(
        self, trial: _Trial, target: dict, *, latest: dict | None = None
    ) -> tuple[list[dict], str | None]:
        """Compute missing steps and the first blocking reason from the same facts."""
        target_id = target["target_id"]
        requirements = target.get("verification_requirements", {})
        required_steps = requirements.get("required_steps", [])
        if not required_steps:
            return [], "required_steps_missing"
        if latest is None:
            latest = {action["step_id"]: action for action in trial.actions.values()}
        steps = list(required_steps)
        for step in (
            requirements.get("final_step_id", required_steps[-1]),
            trial.candidate.get("final_step_id", required_steps[-1]),
        ):
            if step not in steps:
                steps.append(step)
        missing = []
        first_reason = None
        for step_id in steps:
            action = latest.get(step_id)
            reason = None
            if not self._confirmed(action):
                reason = "step_unverified"
            elif step_id in required_steps and target_id not in action["used_targets"]:
                reason = "target_unused"
            if reason is not None:
                missing.append({"step_id": step_id, "reason": reason})
                if first_reason is None:
                    prefix = reason if step_id in required_steps else "final_step_unverified"
                    first_reason = f"{prefix}:{step_id}"
        return missing, first_reason

    def finalize(
        self,
        trial_id: str,
        *,
        retry: bool = False,
        before_commit: Callable[[dict], str | None] | None = None,
        after_commit: Callable[[dict, dict], None] | None = None,
    ) -> dict:
        """Finalize once by default; Runtime may retry persistence with extra gates.

        before_commit runs after ordinary coverage and dependency checks, before
        each store write. A returned reason keeps that target pending. after_commit
        receives the successful store result. Applied targets are never replayed.
        """
        trial = self._get(trial_id)
        if trial.result is not None and (not retry or trial.result["status"] == "applied"):
            return deepcopy(trial.result)
        current = self.store.load_pending(trial.pending_id)
        if current.get("content_hash") != trial.pending_hash:
            raise AgentError("E_PENDING_HASH_MISMATCH", "candidate changed after trial start")
        targets = {target["target_id"]: target for target in trial.candidate["targets"]}
        results: dict[str, dict] = {}
        previous = {item["target_id"]: item for item in (trial.result or {}).get("targets", [])}
        for target_id in trial.order:
            target = targets[target_id]
            if previous.get(target_id, {}).get("status") == "applied":
                results[target_id] = deepcopy(previous[target_id])
                continue
            read_set = self.read_set_state(
                trial_id, target_id=target_id, applied_results={**previous, **results}, for_commit=True
            )
            if read_set["reason"] is not None:
                results[target_id] = {
                    "target_id": target_id,
                    "status": "pending",
                    "reason": read_set["reason"],
                    "read_set_precheck": read_set,
                }
                continue
            _, reason = self._coverage(trial, target)
            if reason is None and any(
                results[dependency]["status"] != "applied" for dependency in target.get("dependencies", [])
            ):
                reason = "dependency_not_applied"
            if reason is not None:
                results[target_id] = {"target_id": target_id, "status": "pending", "reason": reason}
                continue
            # Recheck before every write; the store must also perform this comparison atomically.
            if self.store.load_pending(trial.pending_id).get("content_hash") != trial.pending_hash:
                results[target_id] = {
                    "target_id": target_id,
                    "status": "rejected",
                    "error": "E_PENDING_HASH_MISMATCH",
                }
                continue
            try:
                if before_commit is not None:
                    reason = before_commit(deepcopy(target))
                    if reason is not None:
                        results[target_id] = {"target_id": target_id, "status": "pending", "reason": reason}
                        continue
                read_set = self.read_set_state(
                    trial_id, target_id=target_id, applied_results={**previous, **results}, for_commit=True
                )
                if read_set["reason"] is not None:
                    results[target_id] = {
                        "target_id": target_id,
                        "status": "pending",
                        "reason": read_set["reason"],
                        "read_set_precheck": read_set,
                    }
                    continue
                committed = self.store.commit_pending_target(trial.pending_id, target_id, trial.pending_hash)
            except AgentError as exc:
                results[target_id] = {"target_id": target_id, "status": "rejected", **exc.as_dict()}
                continue
            except OSError as exc:
                if not retry:
                    raise
                results[target_id] = {
                    "target_id": target_id,
                    "status": "rejected",
                    "error": "E_STORAGE_IO",
                    "message": str(exc),
                }
                continue
            if not isinstance(committed, dict):
                raise AgentError("E_INVALID_COMMIT_RESULT", "store commit result must be a mapping")
            status = committed.get("status", "rejected")
            results[target_id] = {**deepcopy(committed), "target_id": target_id, "status": status}
            if status == "applied" and after_commit is not None:
                after_commit(deepcopy(target), deepcopy(committed))
        applied = sum(result["status"] == "applied" for result in results.values())
        trial.result = {
            "trial_id": trial_id,
            "session_id": self.session_id,
            "pending_id": trial.pending_id,
            "pending_hash": trial.pending_hash,
            "status": "applied" if applied == len(results) else "partial" if applied else "pending",
            "targets": list(results.values()),
        }
        return deepcopy(trial.result)
