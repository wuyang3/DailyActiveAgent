"""Resolve observation App policy before Scene creation, without perception reads."""

from __future__ import annotations

import asyncio
import re

from phone_agent.common.errors import AgentError
from phone_agent.common.models import UIFile

_PACKAGE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_PACKAGE_SOURCES = {"xml", "dumpsys_window_mCurrentFocus"}


def snapshot_app_identities(store) -> tuple[dict[str, str], list[dict]]:
    """Read the internal identity directory once when Runtime creates a session.

    The caller stores both values on Session. Routing never calls this function
    and never loads a UI file; existing _ui lazy snapshot semantics stay intact.
    """
    reader = getattr(store, "_read_app_identities", None)
    if not callable(reader):
        return {}, [{"reason": "identity_reader_unavailable"}]
    identities, diagnostics = reader()
    return dict(identities), list(diagnostics)


def _package(value):
    return (
        value
        if isinstance(value, str) and value not in {"null", "None"} and _PACKAGE.fullmatch(value)
        else None
    )


def _effective_identities(runtime, trial_id, diagnostics):
    session = runtime.session
    identities = dict(session.app_identities)
    for profiles in (session.ui_cache, session.verification_ui_adjustments):
        for app_id, ui in profiles.items():
            if ui.app_id == app_id:
                # Loaded UI wins even when its package was explicitly removed.
                identities[app_id] = ui.app_package
    if trial_id is not None:
        overlays = session.trial_overlays.get(trial_id)
        trials = getattr(runtime, "trials", None)
        try:
            if overlays is None or trials is None or trials.session_id != session.session_id:
                raise AgentError("E_TRIAL_NOT_FOUND", "Trial does not belong to this session")
            if trials.snapshot(trial_id)["result"] is not None:
                raise AgentError("E_TRIAL_CLOSED", "Trial is finalized")
        except AgentError as exc:
            diagnostics["trial_error"] = exc.as_dict()
            return identities
        for item in overlays:
            if item.get("target_type") != "ui":
                continue
            app_id = item.get("app_id", item.get("identifier"))
            ui = UIFile.model_validate(item["payload"])
            if ui.app_id == app_id and ui.app_package:
                identities[app_id] = ui.app_package
    return identities


def _trusted_observation(runtime, observation, trial_id):
    return (
        observation is not None
        and observation.diagnostics.get("app_package_source") in _PACKAGE_SOURCES
        and _package(observation.app_package) is not None
        and runtime.input_observation_valid(observation, trial_id=trial_id)
    )


async def resolve_foreground_package(runtime, initial=None, trial_id=None):
    """Return the package, its registered source if reusable, and provenance."""
    diagnostics = {"source": None, "state_reads": 0}
    source = initial if _trusted_observation(runtime, initial, trial_id) else None
    if source is not None:
        diagnostics["source"] = "initial"
    else:
        for observation in reversed(runtime.session.observations.values()):
            if _trusted_observation(runtime, observation, trial_id):
                source = observation
                diagnostics["source"] = "observation"
                break
    if source is not None:
        package = source.app_package
        diagnostics.update(
            observation_id=source.observation_id,
            package_source=source.diagnostics["app_package_source"],
        )
    else:
        reader = getattr(getattr(runtime, "observer", None), "read_state", None)
        if not callable(reader):
            return None, None, {**diagnostics, "source": "unavailable", "reason": "state_reader_unavailable"}
        diagnostics.update(source="read_state", state_reads=1)
        try:
            state = await asyncio.to_thread(reader, "app_package")
            package = state.app_package
            diagnostics["state_diagnostics"] = dict(state.diagnostics)
            diagnostics["package_source"] = state.diagnostics.get("app_package_source", "read_state")
        except Exception as exc:
            return (
                None,
                None,
                {
                    **diagnostics,
                    "reason": "state_read_failed",
                    "error": exc.as_dict()
                    if isinstance(exc, AgentError)
                    else {"type": type(exc).__name__, "message": str(exc)},
                },
            )
    diagnostics["app_package"] = package
    if _package(package) is None:
        return None, None, {**diagnostics, "reason": "null_package" if package is None else "invalid_package"}
    return package, source, diagnostics


async def resolve_observation_app(runtime, app_id, trial_id=None, initial=None) -> tuple[str | None, dict]:
    """Resolve an implicit policy identity through a unique known package match."""
    diagnostics = {"requested_app_id": app_id, "effective_app_id": app_id, "state_reads": 0}
    if app_id is not None:
        return app_id, {**diagnostics, "source": "explicit", "reason": "explicit_app_id"}

    package, _, foreground = await resolve_foreground_package(runtime, initial, trial_id)
    diagnostics.update(foreground)
    if package is None:
        return None, diagnostics
    identities = _effective_identities(runtime, trial_id, diagnostics)
    matches = sorted(app for app, value in identities.items() if value == package)
    diagnostics["matching_app_ids"] = matches
    if len(matches) != 1:
        return None, {**diagnostics, "reason": "ambiguous_package" if matches else "unknown_package"}
    return matches[0], {**diagnostics, "effective_app_id": matches[0], "reason": "unique_package_match"}
