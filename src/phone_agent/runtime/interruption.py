"""Agent handoff for configured interruptions, using existing observations only."""

from phone_agent.common.errors import AgentError
from phone_agent.perception.fingerprints import matching_interruptions


class InterruptionMixin:
    def _interruptions(self, observation, app_id, trial_id=None):
        if observation is None:
            return []
        return [
            {"page_id": page.page_id, "kind": page.interruption}
            for page in matching_interruptions(observation, self._ui(app_id, trial_id))
        ]

    def _interruption_handoff(self, observation, request, *, phase, delivered, verified_field_page=None):
        matches = self._interruptions(observation, request.target.app_id, request.trial_id)
        if not matches:
            return None
        if phase == "before" and len(matches) == 1 and request.target.page_id == matches[0]["page_id"]:
            return None
        # A deliberate arrival at an interruption is a valid page transition.
        # Handling its controls still requires the Agent's next scoped request.
        expected = request.expected_change
        if phase == "after" and len(matches) == 1 and observation.page_id == matches[0]["page_id"]:
            destination = expected.value if expected is not None and expected.type == "page_id" else None
            if observation.page_id in (destination, verified_field_page):
                return None
        return {
            "observation_id": observation.observation_id,
            "phase": phase,
            "delivered": delivered,
            "matches": matches,
        }

    def _check_interruption(self, observation, request):
        handoff = self._interruption_handoff(observation, request, phase="before", delivered=False)
        if handoff is not None:
            raise AgentError(
                "E_INTERACTION_BLOCKED",
                "Handle the observed interruption before continuing background actions",
                interruption=handoff,
                possibly_delivered=False,
            )
