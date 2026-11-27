"""Load installed scripts and enforce their captured execution restrictions."""

from copy import deepcopy

from phone_agent.common.errors import AgentError
from phone_agent.runtime.session import SkillSnapshot
from phone_agent.runtime.skill_registry import freeze_script


def script_snapshot(definition):
    if definition.get("builtin") is not None:
        raise AgentError("E_SKILL_MIGRATION_REQUIRED", "Legacy builtin Skill requires a scripts/run.py entry")
    if not definition.get("script_path"):
        return SkillSnapshot(deepcopy(definition))
    binding = definition.get("execution")
    names = [name for name in binding["source_manifest"] if not name.startswith("script:")] if binding else ()
    frozen = freeze_script(definition["script_path"], modules=names)
    if binding:
        frozen.validate(binding)
    return SkillSnapshot(deepcopy(definition), frozen.function, frozen)


class ScriptScopeContext:
    """Apply an installed script's action policy at the Runtime boundary."""

    def __init__(self, runtime, skill_id, binding):
        self._runtime, self._binding = runtime, binding
        self._executable = runtime.session.skill_cache[skill_id].executable
        self._executable.validate(binding)

    async def act(self, request):
        self._executable.validate(self._binding)
        step = request.step_id if hasattr(request, "step_id") else request.get("step_id")
        self._executable.verifier.guard_action(deepcopy(self._binding["policy"]), step)
        return await self._runtime.act(request)

    def __getattr__(self, name):
        return getattr(self._runtime, name)
