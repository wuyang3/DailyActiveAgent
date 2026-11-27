"""Application wires one device timeout into offline ADB and HTTP hierarchy reads."""

import asyncio
import io
import json
import socket
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from phone_agent.app import Application
from phone_agent.common import read_deadline
from phone_agent.common.errors import AgentError
from phone_agent.config import AppConfig, load_config, save_config
from phone_agent.device import uiautomator

XML = '<hierarchy><node text="Offline fixture" bounds="[0,0][40,40]"/></hierarchy>'


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Timeout tests attempted real process or network access")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(uiautomator, "urlopen", forbidden)
    monkeypatch.setattr(
        "phone_agent.device.input_monitor.start_input_monitor",
        lambda *args, **kwargs: SimpleNamespace(
            startup_diagnostics={}, snapshot=lambda: None, stop=lambda: None
        ),
    )
    apps = []

    def make(transport, timeout):
        config = AppConfig.model_validate(
            {
                "device": {
                    "serial": "offline_timeout_fixture",
                    "uiautomator_endpoint": "http://127.0.0.1:7912" if transport == "http" else None,
                    **({"read_timeout_seconds": timeout} if timeout is not None else {}),
                },
                "perception": {"ocr_enabled": False},
            }
        )
        path = tmp_path / "config.yaml"
        save_config(path, config)
        assert load_config(path) == config
        saved = path.read_bytes()
        save_config(path, load_config(path))
        assert path.read_bytes() == saved
        application = Application(path)
        apps.append(application)
        return application

    yield make
    for application in apps:
        application.close()


@pytest.fixture
def read_clock(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(read_deadline, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


def install_transport(monkeypatch, transport, mode):
    if transport == "http":

        def respond(request, *, timeout):
            assert request.full_url == "http://127.0.0.1:7912/jsonrpc/0"
            assert request.get_method() == "POST"
            assert json.loads(request.data) == {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "dumpWindowHierarchy",
                "params": [mode == "compressed", 50],
            }
            return io.BytesIO(json.dumps({"result": XML}).encode())

        reader = Mock(side_effect=respond)
        monkeypatch.setattr(uiautomator, "urlopen", reader)
    else:

        def respond(command, *, stdin, capture_output, timeout):
            assert command == [
                "adb",
                "-s",
                "offline_timeout_fixture",
                "exec-out",
                "uiautomator",
                "dump",
                *(["--compressed"] if mode == "compressed" else []),
                "/proc/self/fd/1",
            ]
            assert stdin == subprocess.DEVNULL and capture_output is True
            return subprocess.CompletedProcess(command, 0, XML.encode(), b"")

        reader = Mock(side_effect=respond)
        monkeypatch.setattr(subprocess, "run", reader)
    return reader


@pytest.mark.parametrize("transport", ["http", "adb"])
@pytest.mark.parametrize("configured", [None, 9])
@pytest.mark.parametrize("budget", [None, 2.5, 30])
@pytest.mark.parametrize("mode", ["normal", "compressed"])
async def test_reads_use_configured_timeout_capped_by_remaining_budget(
    make_app, read_clock, monkeypatch, transport, configured, budget, mode
):
    app = make_app(transport, configured)
    hierarchy = app.runtime().observer.hierarchy
    reader = install_transport(monkeypatch, transport, mode)
    default = app.config.device.read_timeout_seconds
    assert default == (5 if configured is None else configured)

    async with read_deadline.limit_reads(budget):
        read_clock.now += 0.5
        assert await asyncio.to_thread(hierarchy.dump_hierarchy, mode=mode) == XML

    reader.assert_called_once()
    assert reader.call_args.kwargs["timeout"] == (default if budget is None else min(default, budget - 0.5))
    # The same adapter returns to the configured timeout when the shared budget ends.
    assert await asyncio.to_thread(hierarchy.dump_hierarchy, mode=mode) == XML
    assert reader.call_count == 2
    assert reader.call_args.kwargs["timeout"] == default


@pytest.mark.parametrize("transport,error", [("http", "E_T0_UNAVAILABLE"), ("adb", "E_DEVICE_READ")])
async def test_expired_read_budget_prevents_transport_call(
    make_app, read_clock, monkeypatch, transport, error
):
    app = make_app(transport, 9)
    hierarchy = app.runtime().observer.hierarchy
    reader = install_transport(monkeypatch, transport, "normal")

    async with read_deadline.limit_reads(2):
        read_clock.now += 3
        with pytest.raises(AgentError) as caught:
            await asyncio.to_thread(hierarchy.dump_hierarchy)

    assert caught.value.code == error
    assert isinstance(caught.value.__cause__, read_deadline.ReadDeadlineError)
    reader.assert_not_called()
