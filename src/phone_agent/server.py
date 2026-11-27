"""Thin MCP mappings. Business logic lives in Application/Runtime/KnowledgeStore."""

import base64
import inspect
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import ValidationError

from phone_agent.app import Application
from phone_agent.common.action_validation import action_validation_error
from phone_agent.common.errors import AgentError
from phone_agent.common.models import ActionRequest, ExpectedChange, Origin, Target
from phone_agent.common.read_deadline import ObservationTimeoutMs


def _compact_json_content(content):
    """Reformat object/array JSON while preserving text, content metadata and images."""
    compact = []
    for block in content:
        if isinstance(block, TextContent) and block.text.lstrip().startswith(("{", "[")):
            try:
                value = json.loads(block.text)
            except (ValueError, RecursionError):
                pass
            else:
                if isinstance(value, (dict, list)):
                    block = block.model_copy(
                        update={"text": json.dumps(value, ensure_ascii=False, separators=(",", ":"))}
                    )
        compact.append(block)
    return compact


def _compact_mcp_result(result):
    """Preserve FastMCP's unstructured, structured and explicit result envelopes."""
    if isinstance(result, CallToolResult):
        return result.model_copy(update={"content": _compact_json_content(result.content)})
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        content, structured = result
        return _compact_json_content(content), structured
    if isinstance(result, list):
        return _compact_json_content(result)
    return result


class AgentMCP(FastMCP):
    def __init__(self, *args, response_recorder=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.response_recorder = response_recorder

    def add_tool(self, fn, name=None, **kwargs):
        super().add_tool(fn, name=name, **kwargs)
        # The public schema and execution check share the registered definition.
        tool = self._tool_manager.get_tool(name or fn.__name__)
        tool.parameters["additionalProperties"] = False

    async def call_tool(self, name, arguments):
        started_at, started = time.time(), time.perf_counter()
        metadata = {
            "call_id": "mcp_" + uuid4().hex,
            "tool_name": name,
            "started_at": started_at,
            "measurement_status": "unavailable",
            "text_utf8_bytes": None,
        }
        try:
            result = await self._call_tool(name, arguments)
        except BaseException:
            self._record_response(metadata, started)
            raise
        if isinstance(result, CallToolResult):
            content, structured = result.content, result.structuredContent is not None
        elif isinstance(result, tuple) and len(result) == 2:
            content, structured = result[0], result[1] is not None
        else:
            content, structured = result, False
        if isinstance(content, list):
            texts = [block.text for block in content if isinstance(block, TextContent)]
            metadata.update(
                measurement_status="measured",
                text_utf8_bytes=sum(len(value.encode("utf-8")) for value in texts),
                text_blocks=len(texts),
                image_blocks=sum(isinstance(block, ImageContent) for block in content),
                structured_content_present=structured,
            )
        self._record_response(metadata, started)
        return result

    def _record_response(self, metadata, started):
        if self.response_recorder is None:
            return
        metadata["server_elapsed_ms"] = (time.perf_counter() - started) * 1000
        try:
            self.response_recorder(metadata)
        except Exception as exc:
            # Reporting must preserve the actual action result, including after delivery.
            logging.getLogger(__name__).warning("MCP response measurement could not be recorded: %s", exc)

    async def _call_tool(self, name, arguments):
        """Compact protocol JSON and preserve domain errors and action validation."""
        tool = self._tool_manager.get_tool(name)
        if tool is not None and isinstance(arguments, dict):
            allowed = sorted(tool.parameters.get("properties", {}))
            unknown = sorted(set(arguments) - set(allowed))
            if unknown:
                return _domain_error(
                    AgentError(
                        "E_INVALID_PARAMS",
                        "Unknown tool parameters",
                        tool=name,
                        unknown_parameters=unknown,
                        allowed_parameters=allowed,
                    )
                )
        try:
            result = await super().call_tool(name, arguments)
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, AgentError):
                error = cause
            elif isinstance(cause, ValidationError) and name == "open_app":
                error = AgentError(
                    "E_INVALID_PARAMS",
                    "Invalid open_app arguments",
                    validation_errors=cause.errors(include_url=False, include_context=False),
                )
            elif isinstance(cause, ValidationError) and name in {
                "act",
                "act_batch",
                "tap",
                "tap_coordinates",
                "type_text",
                "swipe",
                "long_press",
            }:
                error = action_validation_error(cause)
            else:
                # Other parameter and programming errors retain FastMCP's error path.
                raise
            result = _domain_error(error)
        else:
            tool = self._tool_manager.get_tool(name)
            # A declared string result is literal text, even when it resembles JSON.
            if tool is not None and inspect.signature(tool.fn).return_annotation in (str, "str"):
                return result
        return _compact_mcp_result(result)


def _domain_error(error):
    result = error.as_dict()
    return CallToolResult(
        isError=True,
        structuredContent=result,
        content=[
            TextContent(type="text", text=json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        ],
    )


def _image_content(result: dict) -> list:
    return [
        TextContent(type="text", text=json.dumps(result, ensure_ascii=False)),
        ImageContent(
            type="image",
            mimeType="image/png",
            data=base64.b64encode(Path(result["screenshot_ref"]).read_bytes()).decode(),
        ),
    ]


def create_server(config_path: Path) -> FastMCP:
    app = Application(config_path)

    async def _act(detail: str, **request) -> dict:
        return app.present_result("act", await app.act(request), detail=detail)

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield {}
        finally:
            try:
                await app.stop()
            finally:
                app.close()

    server = AgentMCP(
        "computer-phone-agent",
        instructions="Observe before acting; verify phone postconditions.",
        lifespan=lifespan,
        response_recorder=getattr(app, "record_mcp_response", None),
    )

    @server.tool()
    async def open_app(
        app_id: str,
        detail: Literal["summary", "full"] = "summary",
        observation_timeout_ms: ObservationTimeoutMs = 0,
    ) -> dict:
        """Resume the foreground App or open from the current desktop; optionally wait for a page.

        observation_timeout_ms=0 adds no arrival reads. A positive budget reads
        fresh scenes within that budget when arrival lacks a recognized page.
        On timeout, inspect arrival.observation_wait and the last completed observation.
        """
        return app.present_result(
            "open_app", await app.open_app(app_id, observation_timeout_ms), detail=detail
        )

    @server.tool()
    async def get_page_state(
        app_id: str | None = None,
        action_type: str = "tap",
        trial_id: str | None = None,
        page_id: str | None = None,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        return app.present_result(
            "get_page_state", await app.get_page_state(app_id, action_type, trial_id, page_id), detail=detail
        )

    @server.tool()
    def get_session_metrics(session_id: str | None = None) -> dict:
        """Read archived action/timing and recorded MCP text metrics; zero device I/O.

        Omit session_id for the current session, or supply a stopped/archived session.
        Missing historical protocol measurements stay unavailable; YAML sizes are separate.
        """
        return app.get_session_metrics(session_id)

    @server.tool()
    def get_observation(observation_id: str) -> dict:
        """Return an existing session Observation with its original capture metadata."""
        return app.get_observation(observation_id)

    @server.tool()
    def get_tool_result(result_ref: str) -> dict:
        """Read result_ref, diagnostic_ref or timing_ref without repeating actions.

        Reads archived tools/timings or their JSON Pointers, also after session stop; zero device I/O.
        Append /verification_plan, /observation_reuse or /resolved to an action diagnostic_ref
        (use #/field at the root); legacy plan_ref/reuse_ref/payload_ref remain readable.
        """
        return app.get_tool_result(result_ref)

    @server.tool()
    def get_observation_image(observation_id: str) -> list:
        """Return the registered original image for vision, with zero new phone acquisition."""
        return _image_content(app.get_observation_image(observation_id))

    @server.tool()
    async def continue_observation(
        observation_id: str,
        app_id: str,
        page_id: str | None = None,
        trial_id: str | None = None,
        detail: Literal["summary", "full"] = "summary",
        region: dict | None = None,
    ) -> dict:
        """Continue in policy order or reidentify a current ordinary observation in an explicit trial.

        Use the returned origin for the trial action. Region reads the next or
        previously attempted T1 on a valid original image within the same scope.
        """
        return app.present_result(
            "continue_observation",
            await app.continue_observation(observation_id, app_id, page_id, trial_id, region),
            detail=detail,
        )

    @server.tool()
    def record_task_progress(
        task_id: str,
        state: dict,
        observation_ids: list[str] | None = None,
        action_ids: list[str] | None = None,
        previous_ref: str | None = None,
    ) -> dict:
        """Archive Agent state alongside references to actual Runtime records."""
        return app.record_task_progress(task_id, state, observation_ids, action_ids, previous_ref)

    @server.tool()
    def read_task_progress(evidence_ref: str) -> dict:
        """Read an archived task checkpoint without starting a device session."""
        return app.read_task_progress(evidence_ref)

    @server.tool()
    async def screenshot(app_id: str | None = None) -> list:
        return _image_content(await app.screenshot(app_id))

    @server.tool()
    async def find_element(target: dict, trial_id: str | None = None) -> dict:
        return await app.find_element(target, trial_id)

    @server.tool()
    async def read_screen_text(app_id: str | None = None, page_id: str | None = None) -> dict:
        return await app.read_screen_text(app_id, page_id)

    @server.tool()
    async def act(request: ActionRequest, detail: Literal["summary", "full"] = "summary") -> dict:
        """Run a Runtime action; target.coordinates and explicit end require origin."""
        return await _act(detail, **request.model_dump(mode="json"))

    @server.tool()
    async def act_batch(actions: list[ActionRequest], detail: Literal["summary", "full"] = "summary") -> dict:
        """Run an already decided action segment; verify each step and return on interruption."""
        return app.present_result(
            "act_batch",
            await app.act_batch([action.model_dump(mode="json") for action in actions]),
            detail=detail,
        )

    @server.tool()
    async def start_session() -> dict:
        return await app.start_session()

    @server.tool()
    async def new_session() -> dict:
        """End the old task, drain actions and load a fresh session and configuration."""
        return await app.new_session()

    @server.tool()
    async def stop() -> dict:
        """Stop the current task and input listeners; safe before a session is started."""
        return await app.stop()

    @server.tool()
    async def start_mirror(mouse: str | None = None, keyboard: str | None = None) -> dict:
        """Start the configured mirror with optional overrides for each input mode."""
        return await app.start_mirror(mouse=mouse, keyboard=keyboard)

    @server.tool()
    async def stop_mirror() -> dict:
        return await app.stop_mirror()

    @server.tool()
    async def tap(
        target: Target,
        expected_change: ExpectedChange | None = None,
        origin: Origin | None = None,
        trial_id: str | None = None,
        step_id: str | None = None,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        return await _act(
            detail,
            action_type="tap",
            target=target,
            expected_change=expected_change,
            origin=origin,
            trial_id=trial_id,
            step_id=step_id,
        )

    @server.tool()
    async def tap_coordinates(
        x: float,
        y: float,
        app_id: str,
        origin: Origin,
        page_id: str | None = None,
        expected_change: ExpectedChange | None = None,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        return await _act(
            detail,
            action_type="tap",
            target={"app_id": app_id, "page_id": page_id, "coordinates": [x, y]},
            origin=origin,
            expected_change=expected_change,
        )

    @server.tool()
    async def type_text(
        target: Target,
        text: str,
        clear_first: bool = False,
        expected_change: ExpectedChange | None = None,
        origin: Origin | None = None,
        focus_first: bool = True,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        return await _act(
            detail,
            action_type="type_text",
            target=target,
            text=text,
            clear_first=clear_first,
            focus_first=focus_first,
            expected_change=expected_change,
            origin=origin,
        )

    @server.tool()
    async def swipe(
        target: Target,
        direction: str = "down",
        expected_change: ExpectedChange | None = None,
        origin: Origin | None = None,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        """Scroll in direction via Runtime's scroll action (origin.action_type=scroll).

        Direction names content navigation: down uses an upward finger gesture.
        This tool uses a proportional gesture. For exact device-pixel points,
        use act with action_type=swipe, target.coordinates, end and a swipe origin.
        """
        return await _act(
            detail,
            action_type="scroll",
            target=target,
            direction=direction,
            expected_change=expected_change,
            origin=origin,
        )

    @server.tool()
    async def long_press(
        target: Target,
        expected_change: ExpectedChange | None = None,
        origin: Origin | None = None,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        return await _act(
            detail,
            action_type="long_press",
            target=target,
            expected_change=expected_change,
            origin=origin,
        )

    @server.tool()
    def query_knowledge(target_type: str, identifier: str) -> dict:
        return app.query_knowledge(target_type, identifier)

    @server.tool()
    def write_knowledge(
        target_type: str, identifier: str, payload: dict | str, expected_hash: str | None = None
    ) -> dict:
        return app.write_knowledge(target_type, identifier, payload, expected_hash)

    @server.tool()
    def prepare_knowledge_update(
        skill_id: str,
        app_id: str,
        base_hashes: dict,
        updates: list[dict],
        source_observation_id: str | None = None,
        source_refs: list[dict] | None = None,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        return app.present_result(
            "prepare_knowledge_update",
            app.prepare_knowledge_update(
                skill_id, app_id, base_hashes, updates, source_observation_id, source_refs
            ),
            detail=detail,
            context={"updates": updates},
        )

    @server.tool()
    def get_trial_state(trial_id: str, detail: Literal["summary", "full"] = "summary") -> dict:
        return app.present_result("get_trial_state", app.get_trial_state(trial_id), detail=detail)

    @server.tool()
    async def record_verification_witness(
        action_id: str, method: str, detail: Literal["summary", "full"] = "summary"
    ) -> dict:
        return app.present_result(
            "record_verification_witness",
            await app.record_verification_witness(action_id, method),
            detail=detail,
        )

    @server.tool()
    async def run_skill(
        skill_id: str,
        params: dict | None = None,
        pending_id: str | None = None,
        trial_id: str | None = None,
        finalize: bool = False,
        detail: Literal["summary", "full"] = "summary",
    ) -> dict:
        return app.present_result(
            "run_skill", await app.run_skill(skill_id, params, pending_id, trial_id, finalize), detail=detail
        )

    @server.tool()
    async def record_demo(
        operation: str, skill_id: str | None = None, step: dict | None = None, dump: dict | None = None
    ) -> dict:
        return await app.record_demo(operation, skill_id, step, dump)

    @server.tool()
    def get_task_state() -> dict:
        return app.get_task_state()

    @server.tool()
    def doctor() -> dict:
        return app.doctor()

    @server.tool()
    async def get_desktop_state() -> dict:
        return await app.get_desktop_state()

    return server
