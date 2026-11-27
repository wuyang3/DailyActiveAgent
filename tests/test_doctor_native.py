"""Doctor separates installation from live readiness without preparing resources."""

import importlib
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from phone_agent import native_resources
from phone_agent.common.errors import AgentError
from phone_agent.config import AppConfig

diagnostics = importlib.import_module("phone_agent.doctor")


@pytest.fixture
def host(tmp_path, monkeypatch):
    calls = []

    def read_only(command, **options):
        assert command[1:] in (["version"], ["--version"], ["permissions", "status", "--json"])
        assert options["stdin"] == subprocess.DEVNULL
        calls.append(command)
        payload = json.dumps({"accessibility": True, "screen_recording": True})
        return SimpleNamespace(
            returncode=0, stdout=payload if "permissions" in command else "fake version", stderr=""
        )

    monkeypatch.setattr(diagnostics.platform, "platform", lambda: "offline Darwin")
    monkeypatch.setattr(diagnostics.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(diagnostics.shutil, "which", lambda name: "/offline/" + name)
    monkeypatch.setattr(diagnostics.subprocess, "run", read_only)
    monkeypatch.setattr(native_resources, "prepare_resource", Mock(side_effect=AssertionError("no build")))
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=AssertionError("no native/clipboard process")))
    adb = Mock()
    adb.devices.return_value = []
    driver = Mock()
    driver.list_windows.return_value = []
    monkeypatch.setattr(diagnostics, "AdbClient", Mock(return_value=adb))
    monkeypatch.setattr(diagnostics, "CuaDriver", Mock(return_value=driver))
    monkeypatch.setattr(diagnostics, "check_rapid_ocr_installation", Mock())
    return SimpleNamespace(cache=tmp_path / "cache", adb=adb, driver=driver, calls=calls)


def test_doctor_reads_all_resource_statuses_and_never_compiles_or_opens_clipboard(host):
    report = diagnostics.doctor(AppConfig(), native_cache_dir=host.cache)
    assert len(host.calls) == 4
    assert set(report["native_resources"]) == {"clipboard", "vision_ocr", "sdl_ingress"}
    for name, resource in report["native_resources"].items():
        assert not resource["ready"] and resource["status"] == "missing"
        assert resource["repair_command"].startswith("phone-agent native-prepare " + name)
    assert not report["installation_ready"] and not report["device_ready"] and not report["mirror_ready"]
    assert report["native_resources"]["clipboard"]["required"]
    assert not report["native_resources"]["vision_ocr"]["required"]
    assert not report["diagnostic_resources"]["window_event_probe"]["runtime_required"]
    assert not host.cache.exists()
    native_resources.prepare_resource.assert_not_called()
    subprocess.Popen.assert_not_called()


def test_installation_can_be_ready_while_device_and_mirror_are_absent(host, monkeypatch):
    monkeypatch.setattr(
        diagnostics, "inspect_resource", lambda name, **kw: {"ready": True, "component": name}
    )
    report = diagnostics.doctor(AppConfig(), native_cache_dir=host.cache)
    assert report["installation_ready"] and not report["device_ready"] and not report["mirror_ready"]
    assert not report["ready"] and not report["live_input_verified"]
    assert report["checks"]["ocr"]["ok"]


def test_missing_rapid_ocr_dependency_blocks_installation_readiness(host, monkeypatch):
    monkeypatch.setattr(diagnostics, "inspect_resource", lambda name, **kw: {"ready": True})
    diagnostics.check_rapid_ocr_installation.side_effect = AgentError(
        "E_OCR_DEPENDENCY_UNAVAILABLE", "Missing OCR dependency"
    )
    report = diagnostics.doctor(AppConfig(), native_cache_dir=host.cache)
    assert not report["installation_ready"]
    assert report["checks"]["ocr"]["backend"] == "rapidocr"
    assert report["checks"]["ocr"]["error"] == "E_OCR_DEPENDENCY_UNAVAILABLE"
    assert report["checks"]["ocr"]["repair_command"] in report["next_steps"]


def test_live_device_does_not_hide_missing_required_native_components(host):
    host.adb.devices.return_value = [{"state": "device", "serial": "offline"}]
    config = AppConfig.model_validate(
        {
            "window": {"pid": 42, "window_id": 7, "borderless": True},
            "mirror": {"macos_input_compat": True},
            "perception": {"ocr_enabled": True, "ocr_backend": "macos_vision"},
        }
    )
    report = diagnostics.doctor(config, native_cache_dir=host.cache)
    assert report["device_ready"] and report["mirror_ready"]
    assert not report["installation_ready"] and not report["ready"]
    assert all(r["required"] for r in report["native_resources"].values())
    assert len([step for step in report["next_steps"] if "native-prepare" in step]) == 3
