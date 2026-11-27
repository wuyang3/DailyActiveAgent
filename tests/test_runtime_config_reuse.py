"""Configured lookups must not construct unused default models."""

from types import SimpleNamespace

import pytest

from phone_agent.common.models import AppOverride
from phone_agent.runtime import pipeline


@pytest.mark.parametrize("source", ["session", "device", "missing"])
def test_effective_override_constructs_default_only_for_missing_app(monkeypatch, source):
    adjusted = AppOverride(default_t0_dump_mode="compressed")
    device = AppOverride(default_t0_dump_mode="normal")
    session = SimpleNamespace(
        effective_adjustments={"app": adjusted} if source == "session" else {},
        device_config=SimpleNamespace(overrides={"app": device} if source != "missing" else {}),
    )
    defaults = []

    def make_default():
        result = AppOverride()
        defaults.append(result)
        return result

    monkeypatch.setattr(pipeline, "AppOverride", make_default)
    result = pipeline.Runtime._override(SimpleNamespace(session=session), "app")
    assert len(defaults) == (source == "missing")
    if source == "missing":
        assert result is defaults[0]
        assert result == AppOverride()
    else:
        assert result is (adjusted if source == "session" else device)
