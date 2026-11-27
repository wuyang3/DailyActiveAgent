"""Open an app through a structural desktop route from the session snapshot.

Navigation owns no storage or device adapter. Successful results include initial
and final observation references plus per-step action and supplemental evidence.
Action failures are returned unchanged; requests carry step_id for Runtime's log.
"""

import time

from pydantic import ValidationError

from phone_agent.common.errors import AgentError
from phone_agent.common.models import DesktopEntry, Locator, Observation, Target, UIFile
from phone_agent.common.read_deadline import ReadDeadlineError, validate_observation_timeout_ms
from phone_agent.perception.fingerprints import identify_page
from phone_agent.perception.matching import matching_elements, on_screen
from phone_agent.runtime.app_context import resolve_foreground_package

MAX_SWIPES_PER_DIRECTION = 6


def _locators(runtime, ui: UIFile, target: Target) -> list[Locator]:
    if target.element_id is None:
        return []
    page = next((page for page in ui.pages if page.page_id == target.page_id), None)
    element = next((e for e in page.elements if e.element_id == target.element_id), None) if page else None
    override = runtime.session.effective_adjustments.get(
        target.app_id, runtime.session.device_config.overrides.get(target.app_id)
    )
    locators = list(element.locators) if element else []
    if override:
        locators = [
            *override.locator_overrides.get(target.page_id, {}).get(target.element_id, []),
            *locators,
        ]
    if not locators:
        raise AgentError(
            "E_DESKTOP_LOCATOR_MISSING",
            "Desktop target has no structural locators in the session snapshot",
            target=target.model_dump(mode="json", exclude_none=True),
        )
    return locators


def _present(observation: Observation, target: Target, locators: list[Locator], *, anchor=False) -> bool:
    for source in ("T0", "T1"):
        candidates = matching_elements(
            [element for element in observation.elements if element.source == source],
            target,
            locators,
            ocr=source == "T1",
            require_enabled=not anchor,
            observation=observation,
        )
        if not candidates:
            continue
        if anchor:
            return True
        if target.index is None and len(candidates) > 1:
            raise AgentError("E_AMBIGUOUS_TARGET", "Desktop target matches multiple visible elements")
        return (target.index or 0) < len(candidates)
    return False


def _page_signature(observation: Observation) -> tuple | None:
    # Ignore capture IDs, image hashes, XML ordering and the changing system clock.
    records = {
        (e.text, e.resource_id, e.content_desc, e.bounds.left, e.bounds.top, e.bounds.right, e.bounds.bottom)
        for e in observation.elements
        if on_screen(e, observation)
        and not e.resource_id.startswith("com.android.systemui:")
        and (e.text or e.content_desc or e.resource_id)
    }
    return tuple(sorted(records)) if records else None


def _after(runtime, result: dict) -> Observation:
    reference = result.get("observations", {}).get("after")
    observation = runtime.session.observations.get(reference)
    if observation is None:
        raise AgentError(
            "E_NAVIGATION_OBSERVATION_MISSING",
            "Successful action has no after observation in the session",
            action_id=result.get("action_id"),
            observation_id=reference,
        )
    return observation


def _arrival(observation: Observation, app_package: str) -> dict:
    """Describe already registered arrival evidence without collecting more."""
    structure_available = bool(observation.elements or observation.xml_ref)
    kind = observation.diagnostics.get("capture_kind") or (
        "structure" if structure_available else "frame" if observation.screenshot_ref else "unknown"
    )
    return {
        "package_confirmed": observation.app_package == app_package,
        "page_id": observation.page_id,
        "observation_kind": kind,
        "structure_available": structure_available,
        "origin_eligible": observation.diagnostics.get("origin_eligible") is not False
        and not observation.diagnostics.get("back_guard"),
    }


def _arrival_ready(observation: Observation, app_package: str) -> bool:
    arrival = _arrival(observation, app_package)
    return bool(
        arrival["package_confirmed"]
        and observation.page_id
        and arrival["origin_eligible"]
        and any(
            element.source in {"T0", "T1"} and on_screen(element, observation)
            for element in observation.elements
        )
    )


async def open_app(runtime, app_id: str, observation_timeout_ms: int = 0) -> dict:
    """Resume the foreground App or follow the saved route from the current desktop."""
    validate_observation_timeout_ms(observation_timeout_ms, label="observation_timeout_ms")
    steps = []
    initial = current = None
    foreground = {}

    def report(status: str, **details) -> dict:
        return {
            "status": status,
            "app_id": app_id,
            "observations": {
                "before": initial.observation_id if initial else None,
                "after": current.observation_id if current else None,
            },
            "steps": steps,
            "foreground": foreground,
            **details,
        }

    async def arrived() -> dict:
        nonlocal current
        wait = None
        if observation_timeout_ms:
            ready = _arrival_ready(current, entry.app_package)
            wait = {
                "timeout_ms": observation_timeout_ms,
                "elapsed_ms": 0.0,
                "attempt_count": 0,
                "ready": ready,
                "reason": "already_ready" if ready else None,
            }
            if not ready:
                source = current
                started = time.monotonic()
                # Startup may advance without input. The existing observe loop
                # owns fresh Scenes, configured orders and stop/generation checks.
                try:
                    current = await runtime.observe(
                        app_id,
                        initial=None,
                        purpose="navigation",
                        timeout_ms=observation_timeout_ms,
                        accept=lambda observation: _arrival_ready(observation, entry.app_package),
                    )
                except ReadDeadlineError:
                    wait.update(elapsed_ms=(time.monotonic() - started) * 1000, reason="timeout")
                    return report(
                        "success",
                        app_package=entry.app_package,
                        arrival={**_arrival(source, entry.app_package), "observation_wait": wait},
                    )
                elapsed_ms = (time.monotonic() - started) * 1000
                action_step = steps[-1] if steps else {}
                observation_step = {
                    "step": "observe_arrival",
                    "source_observation_id": source.observation_id,
                    "observation_id": current.observation_id,
                    "screenshot_ref": current.screenshot_ref,
                }
                steps.append(observation_step)
                if (
                    action_step.get("action_id")
                    and action_step.get("observations", {}).get("after") == source.observation_id
                ):
                    observation_step.update(
                        source_action_id=action_step["action_id"],
                        supplemental_evidence_ref=runtime.archive_supplemental_observation(
                            action_id=action_step["action_id"],
                            observation=current,
                            source_observation_id=source.observation_id,
                            purpose="navigation",
                        ),
                    )
                else:
                    # Already-open arrival has no action to bind. Preserve the
                    # registered observation through the existing Evidence writer.
                    observation_step["observation_evidence_ref"] = runtime.store.write_evidence(
                        runtime.session.session_id, "observation", current.model_dump(mode="json")
                    )
                ready = _arrival_ready(current, entry.app_package)
                wait.update(
                    elapsed_ms=elapsed_ms,
                    attempt_count=len(
                        current.diagnostics.get("business_readiness", {}).get("attempts", [current])
                    ),
                    ready=ready,
                    reason="ready"
                    if ready
                    else "app_changed"
                    if current.app_package and current.app_package != entry.app_package
                    else "timeout",
                )
        arrival = _arrival(current, entry.app_package)
        if wait is not None:
            arrival["observation_wait"] = wait
        return report("success", app_package=entry.app_package, arrival=arrival)

    async def act(step: str, action_type: str, target: Target, expected_change: dict, **kwargs) -> dict:
        nonlocal current, initial
        result = await runtime.act(
            {
                "action_type": action_type,
                "target": target.model_dump(mode="json", exclude_none=True),
                "expected_change": expected_change,
                "step_id": step,
                **kwargs,
            }
        )
        # Preserve the original failure, including vision origins and takeover diagnostics.
        if result.get("status") != "success":
            return result
        if initial is None:
            initial = runtime.session.observations.get(result.get("observations", {}).get("before"))
        action_step = {
            "step": step,
            "action_id": result.get("action_id"),
            "observations": dict(result.get("observations", {})),
        }
        steps.append(action_step)
        current = _after(runtime, result)
        action_step.update(observation_id=current.observation_id, screenshot_ref=current.screenshot_ref)
        if current.app_package == ui.app_package and not any(
            on_screen(element, current) and (element.text or element.resource_id or element.content_desc)
            for element in current.elements
        ):
            # A package postcondition may provide only state or a frame.
            # Complete launcher labels from this after; Runtime checks whether
            # its input/frame proof permits reuse across logical app scopes.
            source_observation_id = current.observation_id
            page_id = current.page_id if step == "android_home" else target.page_id
            current = await runtime.observe(
                entry.launcher_app_id, page_id=page_id, initial=current, purpose="navigation"
            )
            evidence_ref = runtime.archive_supplemental_observation(
                action_id=result["action_id"],
                observation=current,
                source_observation_id=source_observation_id,
                purpose="navigation",
            )
            action_step.update(
                observation_id=current.observation_id,
                screenshot_ref=current.screenshot_ref,
                navigation_observation=current.observation_id,
                supplemental_evidence_ref=evidence_ref,
            )
            if current.app_package != ui.app_package or not any(
                on_screen(element, current) and (element.text or element.content_desc)
                for element in current.elements
            ):
                raise AgentError(
                    "E_DESKTOP_OBSERVATION_UNAVAILABLE",
                    "Launcher route scanning requires visible labels in a fresh observation",
                    action_id=result.get("action_id"),
                    observation_id=current.observation_id,
                )
        return result

    try:
        raw = runtime.session.device_config.desktop_entries.get(app_id)
        if raw is None:
            raise AgentError(
                "E_DESKTOP_ENTRY_MISSING", "No desktop entry in the session snapshot", app_id=app_id
            )
        try:
            entry = DesktopEntry.model_validate(raw)
        except ValidationError as exc:
            raise AgentError("E_DESKTOP_ENTRY_INVALID", "Invalid desktop entry", reason=str(exc)) from exc
        app_ui = runtime.session.verification_ui_adjustments.get(app_id, runtime.session.ui_cache.get(app_id))
        if app_ui is not None and app_ui.app_package and entry.app_package != app_ui.app_package:
            raise AgentError(
                "E_DESKTOP_ENTRY_INVALID",
                "Desktop entry package does not match the loaded App UI package",
                app_id=app_id,
                route_app_package=entry.app_package,
                ui_app_package=app_ui.app_package,
            )
        ui = runtime.session.ui_cache.get(entry.launcher_app_id)
        launcher_package = ui.app_package if ui is not None else None
        package, source, provenance = await resolve_foreground_package(runtime)
        foreground.update(
            app_package=package, source=provenance["source"], state_reads=provenance["state_reads"]
        )
        if package is None or package in {entry.app_package, launcher_package}:
            observer_app_id = entry.launcher_app_id if package and package == launcher_package else app_id
            scoped_source = (
                source
                if source is not None
                and source.diagnostics.get("input_scope", {}).get("app_id") == observer_app_id
                else None
            )
            if scoped_source is not None and _arrival_ready(scoped_source, package):
                initial = current = scoped_source
                foreground["observation_reused"] = True
            else:
                initial = current = (
                    await runtime.observe(observer_app_id, initial=scoped_source)
                    if scoped_source is not None
                    else await runtime.observe(observer_app_id)
                )
            if current.app_package != package:
                foreground.update(app_package=current.app_package, source="observation")
            package = current.app_package
            steps.append(
                {
                    "step": "observe",
                    "observation_id": current.observation_id,
                    "screenshot_ref": current.screenshot_ref,
                }
            )
        else:
            initial = current = source
            steps.append({"step": "foreground", "app_package": package, "source": provenance["source"]})
        if package == entry.app_package:
            foreground["route"] = "already_open"
            return await arrived()
        if not package:
            raise AgentError("E_APP_PACKAGE_UNKNOWN", "The current observation has no foreground package")
        if ui is None or not launcher_package:
            raise AgentError("E_DESKTOP_UI_MISSING", "Launcher UI and package must be loaded in the session")
        targets = [entry.icon_target]
        if entry.folder_target:
            targets.append(entry.folder_target)
        locators = {target: _locators(runtime, ui, target) for target in targets}

        async def launch_icon() -> dict:
            result = await act(
                "open_icon",
                "tap",
                entry.icon_target,
                {"type": "app_package", "value": entry.app_package, "timeout_ms": 15000},
            )
            if result.get("status") != "success":
                return result
            return await arrived()

        def anchors_present(anchors: list[str]) -> bool:
            return current.app_package == launcher_package and all(
                _present(current, Target(app_id=entry.launcher_app_id, text=anchor), [], anchor=True)
                for anchor in anchors
            )

        def entry_present() -> bool:
            target = entry.folder_target or entry.icon_target
            return anchors_present(entry.page_anchors) and _present(current, target, locators[target])

        def matching_approaches():
            return [approach for approach in entry.approaches if anchors_present(approach.page_anchors)]

        launcher_expected = {"type": "app_package", "value": launcher_package}
        launcher_page = (
            identify_page(current, ui) if current is not None and package == launcher_package else None
        )
        desktop_proven = launcher_page is not None and launcher_page in {
            entry.launcher_page_id,
            entry.folder_page_id,
        }
        if package == launcher_package and (desktop_proven or entry_present() or matching_approaches()):
            foreground["route"] = "current_launcher"
            if desktop_proven and current.page_id != launcher_page:
                current = current.model_copy(update={"page_id": launcher_page})
        else:
            foreground["route"] = (
                "home_from_unknown_launcher" if package == launcher_package else "home_from_other_app"
            )
            result = await act(
                "android_home",
                "press_key",
                Target(app_id=package),
                launcher_expected,
                key="android_home",
            )
            if result.get("status") != "success":
                return result

        if (
            entry.folder_target
            and current.app_package == ui.app_package
            and current.page_id == entry.folder_page_id
        ):
            if _present(current, entry.icon_target, locators[entry.icon_target]):
                return await launch_icon()
            result = await act(
                "close_folder",
                "press_key",
                Target(app_id=entry.launcher_app_id, page_id=entry.folder_page_id),
                {"type": "page_id", "value": entry.launcher_page_id},
                key="android_back",
            )
            if result.get("status") != "success":
                return result

        counts = {"right": 0, "left": 0}
        scanned = {"right": set(), "left": set()}

        async def scan(direction, approach=None):
            previous = _page_signature(current)
            if previous is not None:
                scanned[direction].add(previous)
            counts[direction] += 1
            result = await act(
                f"scan_{direction}_{counts[direction]}",
                "swipe",
                Target(app_id=entry.launcher_app_id, page_id=entry.launcher_page_id),
                launcher_expected,
                direction=direction,
            )
            if result.get("status") == "success":
                signature = _page_signature(current)
                steps[-1]["page_changed"] = signature != previous if signature and previous else None
                if approach is not None:
                    steps[-1]["desktop_approach_ref"] = approach.verified_action
            return result

        found = entry_present()
        used_approaches = set()
        while not found:
            matches = matching_approaches()
            if len(matches) != 1:
                break
            approach = matches[0]
            if tuple(approach.page_anchors) in used_approaches:
                break
            direction = approach.direction
            if counts[direction] == MAX_SWIPES_PER_DIRECTION:
                break
            used_approaches.add(tuple(approach.page_anchors))
            result = await scan(direction, approach)
            if result.get("status") != "success":
                return result
            found = entry_present()
            if steps[-1]["page_changed"] is False:
                break

        # Runtime's "right" drags right-to-left toward subsequent desktop pages;
        # scan those before the opposite direction can enter launcher recommendations.
        for direction in ("right", "left"):
            while not found and counts[direction] < MAX_SWIPES_PER_DIRECTION:
                if _page_signature(current) in scanned[direction]:
                    break
                result = await scan(direction)
                if result.get("status") != "success":
                    return result
                found = entry_present()
            if found:
                break
        if not found:
            raise AgentError(
                "E_DESKTOP_ENTRY_NOT_FOUND",
                "Desktop anchors and entry were not found within the scan budget",
                anchors=entry.page_anchors,
            )
        if entry.folder_target:
            result = await act(
                "open_folder", "tap", entry.folder_target, {"type": "page_id", "value": entry.folder_page_id}
            )
            if result.get("status") != "success":
                return result
        if not _present(current, entry.icon_target, locators[entry.icon_target]):
            raise AgentError("E_DESKTOP_ICON_NOT_FOUND", "App icon is missing from the observed entry page")
        return await launch_icon()
    except AgentError as exc:
        return report("failed", **exc.as_dict())
