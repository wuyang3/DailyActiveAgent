"""Input continuity proofs for real, registered scene resources."""

import time
from contextlib import contextmanager

from phone_agent.common.errors import AgentError


def same_observation(left, right):
    return left is right or left.model_dump() == right.model_dump()


class InputReuseMixin:
    def latest_input_observation(self, app_id, page_id, trial_id=None, *, any_page=False):
        for observation in reversed(self.session.observations.values()):
            if (
                (any_page or observation.page_id == page_id)
                and observation.diagnostics.get("phase") != "screenshot"
                # An ordinary scene imported into a trial is selected by its returned origin.
                and not observation.diagnostics.get("trial_source_observation_id")
                and observation.diagnostics.get("input_scope", {}).get("app_id") == app_id
                and self.input_observation_valid(observation, trial_id=trial_id)
            ):
                return observation
        return None

    def input_snapshot(self):
        monitor = getattr(self, "input_monitor", None)
        return monitor.snapshot() if monitor is not None else None

    @staticmethod
    def _idle_stamp(state):
        if state and state.get("ready") is True and state.get("input_active") is False:
            return {"epoch": state["epoch"], "seq": state["seq"]}
        return None

    def input_observation_valid(self, observation, *, trial_id=None):
        """Pure in-memory check; never acquire phone resources for freshness."""
        return self._input_observation_valid_at(observation, self.input_snapshot(), trial_id=trial_id)

    def _input_observation_valid_at(self, observation, state, *, trial_id=None):
        if observation is None or self.session.control_state != "agent_active":
            return False
        registered = self.session.observations.get(observation.observation_id)
        scope = observation.diagnostics.get("input_scope", {})
        stamp = observation.diagnostics.get("input_stamp")
        return bool(
            stamp
            and stamp == self._idle_stamp(state)
            and registered is not None
            and same_observation(registered, observation)
            and observation.device_generation == self.session.generation
            and observation.diagnostics.get("origin_eligible") is not False
            and not observation.diagnostics.get("back_guard")
            and scope.get("session_id") == self.session.session_id
            and scope.get("device_id") == self.session.device_id
            and scope.get("trial_id") == trial_id
        )

    def input_reuse_check(self, observation, *, trial_id=None):
        started = time.perf_counter_ns()
        state = self.input_snapshot()
        valid = self._input_observation_valid_at(observation, state, trial_id=trial_id)
        return {
            "observation_id": observation.observation_id,
            "input_stamp": observation.diagnostics.get("input_stamp"),
            "current": state,
            "matched": valid,
            "checked_at": time.time(),
            "elapsed_ms": (time.perf_counter_ns() - started) / 1_000_000,
        }

    def _input_baseline_matches(self, before, baseline, trial_id=None):
        """Allow a same-input comparison baseline without granting it origin eligibility."""
        registered = self.session.observations.get(baseline.observation_id)
        source = self.session.observations.get(before.observation_id)
        scope = before.diagnostics.get("input_scope", {})
        return bool(
            before.diagnostics.get("input_stamp")
            and before.device_generation == self.session.generation
            and before.diagnostics.get("origin_eligible") is not False
            and not before.diagnostics.get("back_guard")
            and scope.get("session_id") == self.session.session_id
            and scope.get("device_id") == self.session.device_id
            and scope.get("trial_id") == trial_id
            and source is not None
            and same_observation(source, before)
            and baseline.diagnostics.get("input_stamp") == before.diagnostics.get("input_stamp")
            and baseline.diagnostics.get("input_scope") == before.diagnostics.get("input_scope")
            and baseline.device_generation == before.device_generation
            and not baseline.diagnostics.get("back_guard")
            and (
                baseline.diagnostics.get("verification_before_layers")
                or baseline.diagnostics.get("phase") == "verification_before"
            )
            and registered is not None
            and same_observation(registered, baseline)
        )

    @contextmanager
    def _input_delivery_guard(self, request, observation, expected_stamp, result):
        # CuaDriver calls this after its final desktop window checks. The monitor
        # atomically compares the stamp and advances its own input sequence.
        self._check_session(request)
        monitor = getattr(self, "input_monitor", None)
        token = None
        if monitor is not None:
            started = time.perf_counter_ns()
            previous = self.input_snapshot()
            token = monitor.begin_runtime_input(expected_stamp)
            transition = (
                token if isinstance(token, dict) else {"before": previous, "started": self.input_snapshot()}
            )
            result.setdefault("observation_reuse", {})["submission"] = {
                "observation_id": observation.observation_id,
                "expected_stamp": expected_stamp,
                "before": transition["before"],
                "started": transition["started"],
                "elapsed_ms": (time.perf_counter_ns() - started) / 1_000_000,
            }
        elif expected_stamp is not None:
            raise AgentError("E_STALE_OBSERVATION", "Input listener is unavailable", possibly_delivered=False)
        try:
            yield
        finally:
            if token is not None:
                ended = monitor.end_runtime_input(token)
                result["observation_reuse"]["submission"]["ended"] = (
                    ended if ended is not None else self.input_snapshot()
                )
