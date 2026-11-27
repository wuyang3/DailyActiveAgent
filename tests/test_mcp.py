import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from phone_agent import server as server_module
from phone_agent.common.models import ActionRequest


@pytest.mark.asyncio
async def test_stdio_server_starts_without_device_and_serves_real_knowledge_query(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"knowledge_root": str(tmp_path / "knowledge")}))
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "phone_agent", "--config", str(config), "serve"],
    )
    async with stdio_client(parameters) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert {"act", "tap", "screenshot", "get_page_state", "query_knowledge", "run_skill"} <= names
            assert not {"takeover_enter", "takeover_exit", "write_learning", "consolidate_evidence"} & names
            response = await session.call_tool(
                "query_knowledge", {"target_type": "ui", "identifier": "fixture"}
            )
            assert not response.isError
            value = json.loads(response.content[0].text)
            assert value["payload"]["app_id"] == "fixture"
            assert value["content_hash"] is None
            assert not (tmp_path / "knowledge" / "Memory").exists()


@pytest.mark.parametrize("tool", ["type_text", "act"])
@pytest.mark.parametrize(
    "options",
    [{}, {"focus_first": False}, {"clear_first": True}, {"focus_first": False, "clear_first": True}],
)
async def test_mcp_input_options_reach_application_without_changing_defaults(
    monkeypatch, tmp_path, tool, options
):
    app = SimpleNamespace(
        act=AsyncMock(return_value={"status": "fixture"}),
        present_result=lambda tool, result, **options: result,
    )
    monkeypatch.setattr(server_module, "Application", lambda path: app)
    server = server_module.create_server(tmp_path / "unused.yaml")
    arguments = {
        "target": {"app_id": "fixture", "page_id": "search", "element_id": "query"},
        "text": "中文",
        **options,
    }
    if tool == "act":
        arguments = {"request": {"action_type": "type_text", **arguments}}
    await server.call_tool(tool, arguments)
    app.act.assert_awaited_once()
    submitted = app.act.await_args.args[0]
    assert submitted["focus_first"] is options.get("focus_first", True)
    assert submitted["clear_first"] is options.get("clear_first", False)
    request = ActionRequest.model_validate(submitted)
    assert request.text == "中文"
    assert request.target.element_id == "query"


@pytest.mark.parametrize("focus_first", [True, False])
def test_action_focus_option_round_trips_with_generic_default(focus_first):
    raw = {"action_type": "type_text", "target": {"app_id": "fixture"}, "text": "中文"}
    assert ActionRequest.model_validate(raw).focus_first is True
    request = ActionRequest.model_validate({**raw, "focus_first": focus_first})
    restored = ActionRequest.model_validate_json(request.model_dump_json())
    assert restored.focus_first is focus_first
    assert restored.clear_first is False
