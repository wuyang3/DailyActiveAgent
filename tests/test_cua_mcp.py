import os
import shlex
import sys
from textwrap import dedent

import pytest

from phone_agent.common.errors import AgentError
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.device.cua_mcp import CuaMcpTransport


def driver_executable(tmp_path, script):
    source = tmp_path / "driver.py"
    source.write_text(dedent(script))
    executable = tmp_path / "cua-driver"
    executable.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(source))} "$@"\n')
    executable.chmod(0o755)
    return str(executable)


@pytest.fixture
def driver_server(tmp_path):
    deliveries = tmp_path / "deliveries"
    executable = driver_executable(
        tmp_path,
        f"""\
            import os
            import sys
            from pathlib import Path
            from mcp.server.fastmcp import FastMCP

            assert sys.argv[1:] == ["mcp"]
            server = FastMCP("test-driver")

            @server.tool()
            def get_config() -> dict:
                return {{"pid": os.getpid(), "max_image_dimension": 2048}}

            @server.tool()
            def click() -> str:
                with Path({str(deliveries)!r}).open("a") as log:
                    log.write("click\\n")
                os._exit(0)

            @server.tool()
            def drag() -> str:
                raise RuntimeError("input failed")

            server.run(transport="stdio")
            """,
    )
    return executable, deliveries


def test_reuse_connection_and_close_owned_child(driver_server):
    executable, _ = driver_server
    link = CuaMcpTransport()
    first = CuaDriver(1, 2, executable, 10, transport=link)
    second = CuaDriver(3, 4, executable, 10, transport=link)
    try:
        config = first.structured(first.call("get_config", {}))
        assert config == second.structured(second.call("get_config", {}))
        assert config["max_image_dimension"] == 2048
    finally:
        link.close()
    with pytest.raises(ProcessLookupError):
        os.kill(config["pid"], 0)


def test_failed_start_has_no_possible_delivery(tmp_path):
    link = CuaMcpTransport()
    driver = CuaDriver(1, 2, str(tmp_path / "missing"), 1, transport=link)
    try:
        with pytest.raises(AgentError) as caught:
            driver.call("click", {})
        assert caught.value.code == "E_DRIVER_UNAVAILABLE"
        assert caught.value.details["possibly_delivered"] is False
    finally:
        link.close()


def test_handshake_timeout_reaps_child_and_never_submits_action(tmp_path):
    pid_file = tmp_path / "pid"
    executable = driver_executable(
        tmp_path,
        f"""\
        import os
        import time
        from pathlib import Path
        Path({str(pid_file)!r}).write_text(str(os.getpid()))
        time.sleep(60)
        """,
    )
    link = CuaMcpTransport()
    driver = CuaDriver(1, 2, executable, 0.75, transport=link)
    try:
        with pytest.raises(AgentError) as caught:
            driver.call("click", {})
        assert caught.value.code == "E_DRIVER_UNAVAILABLE"
        assert caught.value.details["possibly_delivered"] is False
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
    finally:
        link.close()


def test_transport_failure_never_reissues_action(driver_server):
    executable, deliveries = driver_server
    link = CuaMcpTransport()
    driver = CuaDriver(1, 2, executable, 10, transport=link)
    try:
        original = driver.structured(driver.call("get_config", {}))["pid"]
        driver.timeout = 0.25
        with pytest.raises(AgentError) as caught:
            driver.call("click", {})
        assert caught.value.code == "E_DRIVER_UNKNOWN"
        assert caught.value.details["possibly_delivered"] is True
        assert deliveries.read_text().splitlines() == ["click"]
        driver.timeout = 10
        assert driver.structured(driver.call("get_config", {}))["pid"] != original
        assert deliveries.read_text().splitlines() == ["click"]
    finally:
        link.close()


def test_input_tool_error_keeps_delivery_unknown(driver_server):
    executable, _ = driver_server
    link = CuaMcpTransport()
    driver = CuaDriver(1, 2, executable, 10, transport=link)
    try:
        with pytest.raises(AgentError) as caught:
            driver.call("drag", {})
        assert caught.value.code == "E_DRIVER_UNKNOWN"
        assert caught.value.details["possibly_delivered"] is True
        assert caught.value.details["diagnostics"]["isError"] is True
    finally:
        link.close()
