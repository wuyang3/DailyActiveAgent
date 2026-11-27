import asyncio
import hashlib
import time
from pathlib import Path
from uuid import uuid4

from phone_agent.app_lifecycle import ApplicationLifecycleMixin
from phone_agent.common.action_validation import (
    compact_candidate_errors,
    summarize_ambiguous_candidates,
    validate_action_batch,
    validate_action_request,
)
from phone_agent.common.errors import AgentError
from phone_agent.common.models import ActionRequest, DeviceFile, Target
from phone_agent.common.read_deadline import validate_observation_timeout_ms
from phone_agent.config import AppConfig, DriverConfig, load_config
from phone_agent.device.adb import AdbClient
from phone_agent.device.cua_driver import CuaDriver
from phone_agent.device.cua_mcp import CuaMcpTransport
from phone_agent.device.observer import AndroidObserver
from phone_agent.device.uiautomator import ReadOnlyUiautomator
from phone_agent.doctor import doctor
from phone_agent.knowledge import KnowledgeStore
from phone_agent.output_archive import archive_tool_result
from phone_agent.perception import Cascade
from phone_agent.perception.matching import on_screen
from phone_agent.perception.ocr import OCRBackend, create_ocr_backend
from phone_agent.recording import DumpSnapshot, RecordingManager
from phone_agent.runtime.pipeline import Runtime
from phone_agent.runtime.skill_context import SkillCallContext, SkillTrialContext
from phone_agent.tool_output import KNOWLEDGE_OUTPUT_TOOLS, is_ui_trial_result


class Application(ApplicationLifecycleMixin):
    def __init__(self, config_path: Path):
        self.config_path = config_path.expanduser().resolve()
        self.config: AppConfig = load_config(self.config_path)
        self.store = KnowledgeStore(self.config_path.parent / self.config.knowledge_root)
        self._runtime: Runtime | None = None
        self._cua_mcp = CuaMcpTransport()
        self._ocr: OCRBackend | None = None
        self._ocr_name: str | None = None
        self._recorder: RecordingManager | None = None
        self._recording = False
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_transition = False
        self._mcp_recording_failures: dict[str, int] = {}

    def record_mcp_response(self, metadata: dict) -> None:
        """Store protocol sizes for an existing session, without starting Runtime."""
        if self._runtime is None:
            return
        session_id = self._runtime.session.session_id
        try:
            self.store.write_evidence(
                session_id, "mcp_response", {"schema_version": "1.0", "session_id": session_id, **metadata}
            )
        except Exception:
            self._mcp_recording_failures[session_id] = self._mcp_recording_failures.get(session_id, 0) + 1
            raise

    def get_session_metrics(self, session_id: str | None = None) -> dict:
        """Summarize existing Evidence; never initialize a device or Runtime."""
        from phone_agent.session_metrics import collect_session_metrics

        if session_id is None:
            if self._runtime is None:
                raise AgentError("E_SESSION_NOT_STARTED", "Provide an archived session_id or start a session")
            session_id = self._runtime.session.session_id
        result = collect_session_metrics(self.store.root, session_id)
        result["protocol"]["current_service_recording_failures"] = self._mcp_recording_failures.get(
            session_id, 0
        )
        return result

    def driver_transport(self, config: DriverConfig) -> CuaMcpTransport | None:
        return self._cua_mcp if config.transport == "mcp" else None

    def runtime(self) -> Runtime:
        if self._lifecycle_transition:
            raise AgentError("E_SESSION_TRANSITION", "Wait for the current lifecycle operation to finish")
        if self._runtime is None:
            config = self.config
            adb = AdbClient(config.device.serial, config.device.adb, config.device.read_timeout_seconds)
            serial = config.device.serial or adb.select_device()
            adb.serial = serial
            device_id = "android_" + hashlib.sha256(serial.encode()).hexdigest()[:16]
            # Capture storage belongs to the exact session; no synthetic Memory is seeded.
            observer = AndroidObserver(
                adb,
                ReadOnlyUiautomator(
                    config.device.uiautomator_endpoint, timeout=config.device.read_timeout_seconds, adb=adb
                ),
                self.store.root / "Evidence" / "sessions" / "capture",
            )
            driver = CuaDriver(
                config.window.pid,
                config.window.window_id,
                config.driver.executable,
                config.driver.timeout_seconds,
                transport=self.driver_transport(config.driver),
            )
            ocr_name = config.perception.ocr_backend if config.perception.ocr_enabled else None
            if self._ocr_name != ocr_name:
                self._ocr = create_ocr_backend(ocr_name) if ocr_name is not None else None
                self._ocr_name = ocr_name
            cascade = Cascade(self._ocr)
            from phone_agent.device.input_monitor import start_input_monitor

            monitor_started = time.perf_counter_ns()
            input_monitor = start_input_monitor(
                adb,
                mirror_dir=self.config_path.parent / "artifacts" / "mirror",
                pid=config.window.pid,
                window_id=config.window.window_id,
            )
            monitor_startup_ms = (time.perf_counter_ns() - monitor_started) / 1_000_000
            try:
                runtime = Runtime(
                    config, self.store, observer, driver, device_id, cascade, input_monitor=input_monitor
                )
                runtime.session.recording_active = self._recording
                observer.evidence_dir = self.store.root / "Evidence" / "sessions" / runtime.session.session_id
                observer.evidence_dir.mkdir(parents=True, exist_ok=True)
                try:
                    runtime.input_monitor_evidence_ref = self.store.write_evidence(
                        runtime.session.session_id,
                        "input_monitor",
                        {
                            "state": input_monitor.snapshot(),
                            "sources": input_monitor.startup_diagnostics,
                            "startup_ms": monitor_startup_ms,
                        },
                    )
                except (AgentError, OSError, ValueError):
                    input_monitor.stop()
                    runtime.input_monitor = None
            except BaseException:
                input_monitor.stop()
                raise
            self._runtime = runtime
        return self._runtime

    def _close_runtime(self):
        """Release this session's read-only input streams without starting a session."""
        if self._runtime is not None and self._runtime.input_monitor is not None:
            self._runtime.input_monitor.stop()

    def close(self):
        try:
            self._close_runtime()
        finally:
            self._cua_mcp.close()

    async def act(self, request: dict) -> dict:
        if self._recording:
            raise AgentError(
                "E_RECORDING_ACTIVE", "Agent actions are disabled while recording supplied steps"
            )
        if self._lifecycle_transition:
            raise AgentError("E_SESSION_TRANSITION", "Wait for the current lifecycle operation to finish")
        validated = validate_action_request(request)
        if validated.trial_id is not None and self._runtime is None:
            raise AgentError(
                "E_TRIAL_NOT_FOUND",
                "No Runtime session owns this trial",
                trial_id=validated.trial_id,
                field="trial_id",
                possibly_delivered=False,
            )
        runtime = self.runtime()
        execution = asyncio.create_task(runtime.act(request))
        try:
            result = await asyncio.shield(execution)
        except asyncio.CancelledError:

            async def cancel():
                stopping = asyncio.create_task(runtime.stop())
                execution.cancel()
                try:
                    await stopping
                finally:
                    await asyncio.gather(execution, return_exceptions=True)

            await self._finish_before_cancelling(cancel())
            raise
        return self._action_response(runtime, result)

    async def act_batch(self, actions: list[dict]) -> dict:
        batch = validate_action_batch(actions)
        if self._recording:
            raise AgentError(
                "E_RECORDING_ACTIVE", "Agent actions are disabled while recording supplied steps"
            )
        if self._runtime is None:
            for index, request in enumerate(batch.actions):
                if request.trial_id is not None:
                    raise AgentError(
                        "E_TRIAL_NOT_FOUND",
                        "No Runtime session owns this trial",
                        trial_id=request.trial_id,
                        field="trial_id",
                        index=index,
                        possibly_delivered=False,
                    )
        runtime = self.runtime()
        result = await runtime.act_batch(batch.actions)
        return self._action_response(runtime, result)

    def _action_response(self, runtime, result):
        observation_ids = result.get("observations", {})
        last = result.get("results", [])
        action_id = result.get("action_id") or (last[-1].get("action_id") if last else None)
        record = runtime.session.actions.get(action_id, {})
        preflight_id = (record.get("preflight") or {}).get("observation_id")
        current = next(
            (
                runtime.session.observations[oid]
                for oid in (observation_ids.get("after"), preflight_id, observation_ids.get("before"))
                if oid in runtime.session.observations
            ),
            None,
        )
        if current is not None:
            result = {**result, "observation_view": self._observation_view(current)}
        return result

    def present_result(self, tool, result, *, detail="summary", context=None):
        """Archive and present without initializing Runtime, including knowledge receipts."""
        view = archive_tool_result(
            self.store,
            self._runtime.session.session_id if self._runtime is not None else None,
            tool,
            result,
            detail=detail,
            context=context,
        )
        knowledge = tool in KNOWLEDGE_OUTPUT_TOOLS or tool == "run_skill" and is_ui_trial_result(result)
        if detail == "summary" and not knowledge and not view.get("output_archive_error"):
            return compact_candidate_errors(view, view.get("result_ref"))
        return view

    async def open_app(self, app_id: str, observation_timeout_ms: int = 0) -> dict:
        """Follow the saved desktop route through Runtime's ordinary actions."""
        if not isinstance(app_id, str) or not app_id.strip():
            raise AgentError("E_INVALID_PARAMS", "Provide one nonempty app_id")
        validate_observation_timeout_ms(observation_timeout_ms, label="observation_timeout_ms")
        if self._recording:
            raise AgentError(
                "E_RECORDING_ACTIVE", "Agent actions are disabled while recording supplied steps"
            )
        from phone_agent.runtime.navigation import open_app

        runtime = self.runtime()
        app_id = app_id.strip()
        entry = runtime.session.device_config.desktop_entries.get(app_id)
        launcher = entry.get("launcher_app_id") if isinstance(entry, dict) else None
        if isinstance(launcher, str) and launcher and launcher not in runtime.session.ui_cache:
            runtime._ui(launcher)
        result = await open_app(runtime, app_id, observation_timeout_ms=observation_timeout_ms)
        final = runtime.session.observations.get(result.get("observations", {}).get("after"))
        if final is None:
            return result
        view = self._observation_view(final)
        return {
            **result,
            "observation_view": view,
            **({"origin": view["origin"]} if "origin" in view and "origin" not in result else {}),
        }

    async def get_page_state(
        self,
        app_id: str | None = None,
        action_type: str = "tap",
        trial_id: str | None = None,
        page_id: str | None = None,
    ) -> dict:
        runtime = self.runtime()
        obs = await runtime.observe(app_id, trial_id, page_id=page_id)
        return self._page_state_response(runtime, obs, action_type)

    @staticmethod
    def _observation_view(obs, action_type="tap"):
        """Detached next-action data from a registered source; no device reads."""
        from phone_agent.observation_view import perception_summary

        keys = (
            "observation_id",
            "device_generation",
            "captured_at",
            "app_package",
            "page_id",
            "screen_width",
            "screen_height",
            "orientation",
            "keyboard_open",
            "screenshot_ref",
        )
        data = obs.model_dump(mode="json")
        eligible = obs.diagnostics.get("origin_eligible") is not False and not obs.diagnostics.get(
            "back_guard"
        )
        return {
            **{key: data[key] for key in keys},
            **(
                {"interruptions": obs.diagnostics["interruptions"]}
                if obs.diagnostics.get("interruptions")
                else {}
            ),
            "perception": perception_summary(
                obs.diagnostics, [element.source for element in obs.elements if element.visible]
            ),
            "origin_eligible": eligible,
            **(
                {
                    "origin": {
                        "observation_id": obs.observation_id,
                        "device_generation": obs.device_generation,
                        "action_type": action_type,
                    }
                }
                if eligible
                else {}
            ),
            "elements": [
                {key: value for key, value in element.items() if key not in {"confidence", "visible"}}
                for element in data["elements"]
                if element["visible"]
                and (
                    element["text"]
                    or element["content_desc"]
                    or element["resource_id"]
                    or element["clickable"]
                )
            ],
            "observation_ref": {"tool": "get_observation", "observation_id": obs.observation_id},
        }

    async def continue_observation(
        self,
        observation_id: str,
        app_id: str,
        page_id: str | None = None,
        trial_id: str | None = None,
        region: dict | None = None,
    ) -> dict:
        if self._runtime is None:
            raise AgentError("E_SESSION_NOT_STARTED", "No Runtime session exists")
        obs = await self._runtime.continue_observation(
            observation_id, app_id, page_id=page_id, trial_id=trial_id, region=region
        )
        result = self._page_state_response(self._runtime, obs)
        continuation = obs.diagnostics.get("continuation")
        if isinstance(continuation, dict) and continuation.get("reset") is True:
            source = continuation.get("source")
            reason = continuation.get("reset_reason")
            if isinstance(source, str) and source.strip() and isinstance(reason, str) and reason.strip():
                result["continuation_reset"] = {"source_observation_id": source, "reason": reason}
        return result

    def record_task_progress(
        self,
        task_id: str,
        state: dict,
        observation_ids: list[str] | None = None,
        action_ids: list[str] | None = None,
        previous_ref: str | None = None,
    ) -> dict:
        if self._runtime is None:
            raise AgentError("E_SESSION_NOT_STARTED", "No Runtime session exists")
        from phone_agent.runtime.task_progress import record_task_progress

        return record_task_progress(
            self.store,
            self._runtime.session,
            task_id,
            state,
            observation_ids=observation_ids,
            action_ids=action_ids,
            previous_ref=previous_ref,
        )

    def read_task_progress(self, evidence_ref: str) -> dict:
        from phone_agent.runtime.task_progress import read_task_progress

        return read_task_progress(self.store, evidence_ref)

    @staticmethod
    def _page_state_response(runtime, obs, action_type="tap"):
        result = obs.model_dump(mode="json")
        result["origin"] = {
            "observation_id": obs.observation_id,
            "device_generation": obs.device_generation,
            "action_type": action_type,
        }
        result.update(runtime.get_task_state())
        return result

    async def find_element(self, target: dict, trial_id: str | None = None) -> dict:
        request = ActionRequest(action_type="tap", target=Target.model_validate(target), trial_id=trial_id)
        runtime = self.runtime()
        obs, located, actual_target = await runtime.locate_element(request)
        if located.get("error") == "E_AMBIGUOUS_TARGET":
            summary = summarize_ambiguous_candidates(located, obs, request.action_type)
            if summary is not None:
                located = {**located, "candidate_summary": summary}
        if hasattr(located.get("element"), "model_dump"):
            located["element"] = located["element"].model_dump(mode="json")
        return {
            **located,
            "target": actual_target.model_dump(mode="json"),
            "origin": {
                "observation_id": obs.observation_id,
                "device_generation": obs.device_generation,
                "action_type": "tap",
            },
            "screenshot_ref": obs.screenshot_ref,
        }

    def get_observation(self, observation_id: str) -> dict:
        """Read an existing session record without starting Runtime or observing."""
        if self._runtime is None:
            raise AgentError("E_SESSION_NOT_STARTED", "No Runtime session exists")
        observation = self._runtime.session.observations.get(observation_id)
        if observation is None:
            raise AgentError(
                "E_OBSERVATION_NOT_FOUND",
                "Observation is absent from the current session",
                observation_id=observation_id,
                session_id=self._runtime.session.session_id,
            )
        return observation.model_dump(mode="json")

    def get_tool_result(self, result_ref: str) -> dict:
        """Read original tool returns and JSON Pointers without Runtime or observing."""
        return self.store.read_tool_result(result_ref)

    def get_observation_image(self, observation_id: str) -> dict:
        """Reference an existing frame for explicit vision; preserve its source metadata."""
        obs = self.get_observation(observation_id)
        if not obs["screenshot_ref"]:
            raise AgentError("E_IMAGE_MISSING", "This observation has no phone frame")
        view = self._observation_view(self._runtime.session.observations[observation_id])
        return {
            **{
                key: obs[key]
                for key in (
                    "observation_id",
                    "device_generation",
                    "captured_at",
                    "page_id",
                    "screen_width",
                    "screen_height",
                    "screenshot_ref",
                )
            },
            "origin_eligible": view["origin_eligible"],
            **({"origin": view["origin"]} if "origin" in view else {}),
        }

    async def read_screen_text(self, app_id: str | None = None, page_id: str | None = None) -> dict:
        obs = await self.runtime().observe(
            app_id, page_id=page_id, accept=self._screen_text_elements, purpose="read_text"
        )
        elements = self._screen_text_elements(obs)
        sources = {element.source for element in elements}
        source = next(iter(sources)) if len(sources) == 1 else "mixed" if sources else "none"
        return {
            "text": "\n".join(e.text.strip() or e.content_desc.strip() for e in elements),
            "source": source,
            "scope": "visible_screen",
            "observation_id": obs.observation_id,
            "screenshot_ref": obs.screenshot_ref,
        }

    @staticmethod
    def _screen_text_elements(observation):
        return [
            e
            for e in observation.elements
            if e.visible and (e.text.strip() or e.content_desc.strip()) and on_screen(e, observation)
        ]

    async def screenshot(self, app_id: str | None = None) -> dict:
        runtime = self.runtime()
        return self._page_state_response(runtime, await runtime.capture_frame(app_id))

    async def get_desktop_state(self) -> dict:
        config = self.config
        driver = CuaDriver(
            config.window.pid,
            config.window.window_id,
            config.driver.executable,
            config.driver.timeout_seconds,
            transport=self.driver_transport(config.driver),
        )
        return await asyncio.to_thread(driver.desktop_state)

    def query_knowledge(self, target_type: str, identifier: str) -> dict:
        return self.store.query_knowledge(target_type, identifier)

    def write_knowledge(
        self, target_type: str, identifier: str, payload, expected_hash: str | None = None
    ) -> dict:
        return self.store.write_knowledge(target_type, identifier, payload, expected_hash)

    def prepare_knowledge_update(
        self,
        skill_id: str,
        app_id: str,
        base_hashes: dict,
        updates: list[dict],
        source_observation_id: str | None = None,
        source_refs: list[dict] | None = None,
    ) -> dict:
        """Prepare from an existing session, including stopped sessions, without observing."""
        if self._runtime is None:
            raise AgentError("E_SESSION_NOT_STARTED", "No Runtime session exists")
        from phone_agent.knowledge.update_tools import prepare_knowledge_update

        return prepare_knowledge_update(
            self.store,
            self._runtime.session,
            skill_id=skill_id,
            app_id=app_id,
            base_hashes=base_hashes,
            updates=updates,
            source_observation_id=source_observation_id,
            source_refs=source_refs,
        )

    def get_trial_state(self, trial_id: str) -> dict:
        """Forward a read-only trial preview to its existing Runtime session."""
        if self._runtime is None:
            raise AgentError("E_TRIAL_NOT_FOUND", "No Runtime session owns this trial")
        return self._runtime.get_trial_state(trial_id)

    async def record_verification_witness(self, action_id: str, method: str) -> dict:
        """Forward an explicit method to the current Runtime's independent witness API."""
        if self._runtime is None:
            raise AgentError("E_SESSION_NOT_STARTED", "No Runtime session exists")
        return await self._runtime.record_verification_witness(action_id, method)

    async def init_device(self) -> dict:
        runtime = self.runtime()
        info = await asyncio.to_thread(runtime.observer.adb.device_info)
        info["serial"] = runtime.observer.adb.serial
        current = self.store.query_knowledge("device", runtime.session.device_id)
        payload = DeviceFile.model_validate(current["payload"]).model_copy(update={"device_info": info})
        result = self.store.write_knowledge(
            "device", runtime.session.device_id, payload.model_dump(mode="json"), current["content_hash"]
        )
        return {
            "device_id": runtime.session.device_id,
            "storage": result,
            "note": "Restart the session to load the updated device baseline",
        }

    async def run_skill(
        self,
        skill_id: str,
        params: dict | None = None,
        pending_id: str | None = None,
        trial_id: str | None = None,
        finalize: bool = False,
    ) -> dict:
        if trial_id is not None and not pending_id and not finalize and self._runtime is None:
            raise AgentError("E_TRIAL_NOT_FOUND", "No Runtime session owns this trial")
        if finalize:
            if not trial_id:
                raise AgentError("E_TRIAL", "finalize requires trial_id")
            runtime = self._runtime if self._runtime is not None else self.runtime()
            return runtime.finalize_trial(trial_id)
        if pending_id:
            if trial_id is not None:
                raise AgentError(
                    "E_TRIAL_CONFLICT", "Use pending_id to start a trial, or trial_id to execute it"
                )
            runtime = self._runtime if self._runtime is not None else self.runtime()
            result = runtime.start_trial(skill_id, pending_id)
            result["status"] = "needs_agent_execution"
            return result
        if isinstance(params, dict) and params.get("trial_id") is not None and params["trial_id"] != trial_id:
            raise AgentError("E_TRIAL_CONFLICT", "params.trial_id must match the explicit run_skill trial_id")
        from phone_agent.runtime.script_execution import script_snapshot

        runtime = self._runtime
        skill_runtime = SkillTrialContext(runtime, skill_id, trial_id) if trial_id is not None else runtime
        if runtime is not None and skill_id in runtime.session.skill_cache:
            snapshot = runtime.session.skill_cache[skill_id]
        else:
            skill = self.store.load_skill(skill_id)
            snapshot = script_snapshot(skill)
        parameters = {} if params is None else params
        if snapshot.function is not None:
            parameters = snapshot.executable.parse_params(snapshot.definition.get("execution"), parameters)
            if snapshot.executable.requires_session(parameters) and runtime is None:
                raise AgentError("E_SKILL_SESSION_REQUIRED", "Skill invocation requires an existing session")
        # Loading and request validation must finish before the device adapters are created.
        if runtime is None:
            runtime = self.runtime()
            skill_runtime = runtime
        if skill_id not in runtime.session.skill_cache:
            for reference in snapshot.definition.get("references", []):
                runtime._ui(reference.split("/")[1])
            runtime.session.skill_cache[skill_id] = snapshot
        if snapshot.function is None:
            return {
                "status": "needs_agent_execution",
                "skill_id": skill_id,
                "steps": snapshot.definition["body"],
            }
        if snapshot.definition.get("execution") is not None:
            from phone_agent.runtime.script_execution import ScriptScopeContext

            skill_runtime = ScriptScopeContext(skill_runtime, skill_id, snapshot.definition["execution"])
        if (
            snapshot.executable.params_model is not None
            and snapshot.executable.session_requirement is not None
        ):
            skill_runtime = SkillCallContext(skill_runtime, skill_id, snapshot, trial_id)
        result = await snapshot.function(skill_runtime, parameters)
        status = "completed"
        if isinstance(result, dict) and result.get("status") in (
            "failed",
            "needs_takeover",
            "needs_agent_action",
            "needs_agent_vision",
            "needs_agent_execution",
            "cancelled",
            "stale",
        ):
            status = result["status"]
        if runtime.get_task_state()["control_state"] != "agent_active":
            status = "needs_takeover"
        return {"status": status, "result": result}

    async def record_demo(
        self, operation: str, skill_id: str | None = None, step: dict | None = None, dump: dict | None = None
    ) -> dict:
        if self._lifecycle_transition:
            raise AgentError("E_SESSION_TRANSITION", "Wait for the current lifecycle operation to finish")
        if operation not in {"start", "append", "stop"}:
            raise AgentError("E_ACTION", "Recording operation must be start, append or stop")
        runtime = self._runtime

        def start():
            if self._recorder is None:
                session_id = runtime.session.session_id if runtime else "recording_" + uuid4().hex
                self._recorder = RecordingManager(self.store, session_id)
            result = self._recorder.start(skill_id or "")
            self._recording = True
            if runtime is not None:
                runtime.session.recording_active = True
            return result

        if operation == "start":
            if runtime is None:
                return start()
            async with runtime._dispatch:
                if self._lifecycle_transition or runtime is not self._runtime:
                    raise AgentError("E_SESSION_TRANSITION", "The task lifecycle changed before recording")
                if runtime._execution.locked():
                    raise AgentError("E_BUSY", "Finish the current action before recording")
                return start()
        if self._recorder is None:
            raise AgentError("E_RECORDING_INACTIVE", "start a manual recording first")
        if operation == "append":
            return self._recorder.record_step(step or {}, DumpSnapshot(**dump) if dump else None)
        result = self._recorder.stop()
        self._recording = False
        if runtime is not None:
            runtime.session.recording_active = False
        return result

    def doctor(self, output: Path | None = None):
        return doctor(self.config, output, transport=self.driver_transport(self.config.driver))
