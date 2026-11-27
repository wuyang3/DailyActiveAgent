"""Bind an installed script's Runtime calls to one explicit UI/device trial.

Helpers such as navigation.open_app receive this facade too. Action execution,
verification and UI/device coverage remain owned by the underlying Runtime.
"""

from phone_agent.common.errors import AgentError
from phone_agent.common.models import ActionRequest
from phone_agent.runtime.pipeline import Runtime


class SkillCallContext:
    """Expose invocation metadata while retaining the wrapped Runtime guards."""

    def __init__(self, runtime, skill_id, skill_snapshot, trial_id=None):
        self._runtime = runtime
        self._skill_id = skill_id
        self._skill_snapshot = skill_snapshot
        self._trial_id = trial_id

    @property
    def skill_id(self):
        return self._skill_id

    @property
    def skill_snapshot(self):
        return self._skill_snapshot

    @property
    def trial_id(self):
        return self._trial_id

    def __getattr__(self, name):
        return getattr(self._runtime, name)


class SkillTrialContext:
    def __init__(self, runtime: Runtime, skill_id: str, trial_id: str):
        self._runtime = runtime
        self._session = runtime.session
        self._generation = runtime.session.generation
        self._skill_id = skill_id
        self._trial_id = trial_id
        snapshot = self._validate()
        # Validate the UI/device candidate once before script execution.
        # Subsequent calls use session facts without reloading knowledge.
        current = runtime.store.load_pending(snapshot["pending_id"])
        if current["content_hash"] != snapshot["pending_hash"]:
            raise AgentError("E_PENDING_HASH_MISMATCH", "Candidate changed before Skill execution")

    @property
    def trial_id(self) -> str:
        return self._trial_id

    def _validate(self, trial_id: str | None = None) -> dict:
        if trial_id is not None and trial_id != self.trial_id:
            raise AgentError("E_TRIAL_CONFLICT", "Skill call conflicts with its bound trial")
        runtime = self._runtime
        if runtime.session is not self._session or runtime.trials.session_id != self._session.session_id:
            raise AgentError("E_TRIAL_NOT_FOUND", "Trial does not belong to this session")
        snapshot = runtime.trials.snapshot(self.trial_id)
        if snapshot["candidate"].get("skill_id") != self._skill_id:
            raise AgentError("E_TRIAL_SKILL_MISMATCH", "Trial belongs to a different Skill")
        if snapshot["result"] is not None:
            raise AgentError("E_TRIAL_CLOSED", "Trial is already finalized")
        if self.trial_id not in self._session.trial_overlays:
            raise AgentError("E_TRIAL_NOT_FOUND", "Trial overlay is no longer active in this session")
        if self._session.generation != self._generation:
            raise AgentError("E_TRIAL_EXPIRED", "Skill trial session generation changed")
        if self._session.control_state != "agent_active":
            raise AgentError("E_TASK_STOPPED", "Task is stopped; start a new session after user handling")
        return snapshot

    async def act(self, request: ActionRequest | dict) -> dict:
        trial_id = request.trial_id if isinstance(request, ActionRequest) else request.get("trial_id")
        self._validate(trial_id)
        bound = (
            request.model_copy(update={"trial_id": self.trial_id})
            if isinstance(request, ActionRequest)
            else {**request, "trial_id": self.trial_id}
        )
        return await self._runtime.act(bound)

    async def observe(
        self,
        app_id: str | None = None,
        trial_id: str | None = None,
        *,
        force_ocr: bool = False,
        page_id: str | None = None,
        element_id: str | None = None,
        initial=None,
        accept=None,
        purpose: str = "inspect",
        timeout_ms: int = 0,
        retry_if=None,
    ):
        self._validate(trial_id)
        return await self._runtime.observe(
            app_id,
            self.trial_id,
            force_ocr=force_ocr,
            page_id=page_id,
            element_id=element_id,
            initial=initial,
            accept=accept,
            purpose=purpose,
            **({} if type(timeout_ms) is int and timeout_ms == 0 else {"timeout_ms": timeout_ms}),
            **({"retry_if": retry_if} if retry_if is not None else {}),
        )

    def _ui(self, app_id: str, trial_id: str | None = None):
        self._validate(trial_id)
        return self._runtime._ui(app_id, self.trial_id)

    def request_agent_vision(
        self,
        observation,
        target,
        *,
        action_type="tap",
        reason="locate_unresolved",
        trial_id: str | None = None,
    ):
        self._validate(trial_id)
        return self._runtime.request_agent_vision(
            observation,
            target,
            action_type=action_type,
            reason=reason,
            trial_id=self.trial_id,
        )

    def _override(self, app_id: str, trial_id: str | None = None):
        self._validate(trial_id)
        return self._runtime._override(app_id, self.trial_id)

    def __getattr__(self, name):
        return getattr(self._runtime, name)
