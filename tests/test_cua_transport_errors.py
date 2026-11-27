"""The same offline driver faults must preserve delivery facts on both transports."""

import json
import subprocess
from unittest.mock import MagicMock, Mock

import pytest
from test_cua_mcp import driver_executable

from phone_agent.common.errors import AgentError
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.device.cua_mcp import CuaMcpTransport


@pytest.fixture(params=["cli", "mcp"])
def transport_driver(request, tmp_path):
    calls = tmp_path / "calls.jsonl"
    executable = driver_executable(
        tmp_path,
        f"""\
        import json
        import os
        import sys
        import time
        from pathlib import Path

        tools = ["click", "drag", "hotkey", "press_key", "type_text", "list_windows", "get_config"]

        def execute(tool, arguments):
            with Path({str(calls)!r}).open("a") as log:
                log.write(json.dumps({{"transport": sys.argv[1], "tool": tool}}) + "\\n")
            outcome = arguments.get("outcome", "success")
            if outcome == "disconnect":
                os._exit(1)
            if outcome == "timeout":
                time.sleep(60)
            if outcome == "tool_error":
                return {{"isError": True, "content": [{{"type": "text", "text": arguments["message"]}}]}}
            if outcome == "invalid_reply":
                return []
            value = {{"ok": True, "tool": tool}}
            if tool == "list_windows":
                value = {{"windows": [{{"pid": 1, "window_id": 2,
                                       "bounds": {{"width": 320, "height": 720}}}}]}}
            return {{"content": [{{"type": "text", "text": json.dumps(value)}}], "structuredContent": value}}

        if sys.argv[1] == "call":
            print(json.dumps(execute(sys.argv[2], json.loads(sys.argv[3]))))
        else:
            assert sys.argv[1:] == ["mcp"]
            for line in sys.stdin:
                message = json.loads(line)
                if "id" not in message:
                    continue
                method = message["method"]
                if method == "initialize":
                    result = {{"protocolVersion": message["params"]["protocolVersion"],
                              "capabilities": {{"tools": {{}}}},
                              "serverInfo": {{"name": "offline-driver", "version": "1"}}}}
                elif method == "tools/list":
                    result = {{"tools": [{{"name": name, "inputSchema": {{"type": "object"}}}}
                                         for name in tools]}}
                else:
                    assert method == "tools/call"
                    result = execute(message["params"]["name"], message["params"].get("arguments", {{}}))
                print(json.dumps({{"jsonrpc": "2.0", "id": message["id"], "result": result}}), flush=True)
        """,
    )
    transport = CuaMcpTransport() if request.param == "mcp" else None
    driver = CuaDriver(1, 2, executable, 5, transport=transport)

    def requests():
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    try:
        yield driver, requests, request.param
    finally:
        if transport:
            transport.close()


@pytest.mark.parametrize("tool", ["click", "drag", "hotkey", "press_key", "type_text"])
def test_input_is_error_keeps_delivery_unknown_and_sends_once(transport_driver, tool):
    driver, requests, transport = transport_driver
    with pytest.raises(AgentError) as caught:
        driver.call(tool, {"outcome": "tool_error", "message": "Execution failed"})
    assert caught.value.details["possibly_delivered"] is True
    assert caught.value.code == "E_DRIVER_UNKNOWN"
    assert caught.value.details["diagnostics"]["isError"] is True
    assert requests() == [{"transport": "mcp" if transport == "mcp" else "call", "tool": tool}]


@pytest.mark.parametrize("message", ["invalid argument", "window not found", "connection refused"])
def test_error_words_do_not_prove_an_input_was_unsent(transport_driver, message):
    driver, requests, _ = transport_driver
    with pytest.raises(AgentError) as caught:
        driver.call("click", {"outcome": "tool_error", "message": message})
    assert caught.value.details["possibly_delivered"] is True
    assert caught.value.code == "E_DRIVER_UNKNOWN"
    assert len(requests()) == 1


@pytest.mark.parametrize("outcome", ["tool_error", "disconnect", "timeout", "invalid_reply"])
@pytest.mark.parametrize("tool", ["click", "get_config"])
def test_lost_or_failed_reply_keeps_only_input_delivery_unknown(transport_driver, outcome, tool):
    driver, requests, _ = transport_driver
    driver.call("get_config", {})
    driver.timeout = 0.3
    with pytest.raises(AgentError) as caught:
        driver.call(tool, {"outcome": outcome, "message": "Execution failed"})
    assert caught.value.details["possibly_delivered"] is (tool == "click")
    assert caught.value.code == (
        "E_DRIVER_REFUSED" if tool == "get_config" and outcome == "tool_error" else "E_DRIVER_UNKNOWN"
    )
    assert [item["tool"] for item in requests()] == ["get_config", tool]


def test_failed_start_is_unsent_on_both_transports(transport_driver, tmp_path):
    driver, requests, _ = transport_driver
    driver.executable = str(tmp_path / "missing-driver")
    with pytest.raises(AgentError) as caught:
        driver.call("click", {})
    assert caught.value.code == "E_DRIVER_UNAVAILABLE"
    assert caught.value.details["possibly_delivered"] is False
    assert requests() == []


def test_local_window_rejection_never_sends_input(transport_driver):
    driver, requests, _ = transport_driver
    with pytest.raises(AgentError) as caught:
        driver.deliver("tap", (50, 100), expected_window_bounds={"width": 640, "height": 720})
    assert caught.value.code == "E_STALE_WINDOW"
    assert caught.value.details["possibly_delivered"] is False
    assert [item["tool"] for item in requests()] == ["list_windows"]


def test_local_argument_serialization_failure_is_unsent_after_a_previous_input(transport_driver):
    driver, requests, _ = transport_driver
    driver.call("click", {})
    with pytest.raises(AgentError) as caught:
        driver.call("click", {"value": object()})
    assert caught.value.details["possibly_delivered"] is False
    assert [item["tool"] for item in requests()] == ["click"]


@pytest.mark.parametrize("failed_tool", ["click", "hotkey"])
def test_unknown_input_stops_remaining_text_substeps(transport_driver, monkeypatch, failed_tool):
    driver, requests, _ = transport_driver
    driver._prepared_text = "fixture"
    call = driver.call

    def fail_input(tool, arguments):
        if tool == failed_tool:
            arguments = {**arguments, "outcome": "tool_error", "message": "Execution failed"}
        return call(tool, arguments)

    monkeypatch.setattr(driver, "call", fail_input)
    with pytest.raises(AgentError) as caught:
        driver.deliver("type_text", (50, 100), text="fixture", clear_first=True)
    assert caught.value.code == "E_DRIVER_UNKNOWN"
    assert caught.value.details["possibly_delivered"] is True
    expected = ["list_windows", "click"] + (["hotkey"] if failed_tool == "hotkey" else [])
    assert [item["tool"] for item in requests()] == expected


def test_successful_reply_and_delivery_remain_compatible(transport_driver):
    driver, requests, _ = transport_driver
    result = driver.deliver("tap", (50, 100))
    assert result["status"] == "delivered"
    assert result["diagnostics"] == {"ok": True, "tool": "click"}
    assert [item["tool"] for item in requests()] == ["list_windows", "click"]


@pytest.mark.parametrize("stage", ["spawn", "reply"])
@pytest.mark.parametrize("tool", ["click", "get_config"])
def test_cli_os_error_uses_child_start_stage_not_exception_type(monkeypatch, stage, tool):
    error = OSError("offline failure")
    child = MagicMock()
    child.communicate.side_effect = error
    popen = Mock(side_effect=error) if stage == "spawn" else Mock(return_value=child)
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(AgentError) as caught:
        CuaDriver(1, 2).call(tool, {})
    assert caught.value.code == ("E_DRIVER_UNAVAILABLE" if stage == "spawn" else "E_DRIVER_UNKNOWN")
    assert caught.value.details["possibly_delivered"] is (stage == "reply" and tool == "click")
    assert caught.value.__cause__ is error
    popen.assert_called_once()
    if stage == "reply":
        child.communicate.assert_called_once()
        child.kill.assert_called_once()
    else:
        child.communicate.assert_not_called()
