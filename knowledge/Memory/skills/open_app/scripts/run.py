from phone_agent.common.errors import AgentError
from phone_agent.runtime.navigation import open_app


async def run(runtime, params):
    if set(params) != {"app_id"} or not isinstance(params["app_id"], str) or not params["app_id"].strip():
        raise AgentError("E_SKILL_PARAMS", "Provide one nonempty app_id")
    return await open_app(runtime, params["app_id"])
