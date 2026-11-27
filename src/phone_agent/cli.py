import argparse
import asyncio
import json
import re
import sys
from copy import deepcopy
from pathlib import Path
from typing import get_args

from pydantic import ValidationError

from phone_agent.app import Application
from phone_agent.common.errors import AgentError
from phone_agent.common.models import Rect
from phone_agent.common.timing import TimingRecorder
from phone_agent.config import InputMode, WindowConfig, save_config
from phone_agent.inspect_report import render_report
from phone_agent.tool_output import KNOWLEDGE_OUTPUT_TOOLS, is_ui_trial_result, present_tool_result


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str), flush=True)


def _result_summary(tool, result) -> str:
    """Bounded metadata only; free-form messages and business payloads stay in JSON."""
    result = result if isinstance(result, dict) else {}
    business = result.get("result")
    business = business if isinstance(business, dict) else {}
    last_action = result.get("last_action")
    last_action = last_action if isinstance(last_action, dict) else {}
    replayed = result.get("replayed") is True or business.get("replayed") is True
    action_id = result.get("action_id") or business.get("action_id") or business.get("submit_action_id")
    if not replayed:
        action_id = (
            result.get("action_id") or business.get("action_id") or last_action.get("action_id") or action_id
        )
    fields = {
        "tool": tool if isinstance(tool, str) and tool else "unknown",
        "status": result.get("status")
        or ("error" if result.get("error") else None if result.get("control_state") else "unreported"),
        "business_status": business.get("status"),
        "control_state": result.get("control_state"),
        "error": result.get("error"),
        "replayed": "true" if replayed else None,
        "receipt_action_id" if replayed else "action_id": action_id,
        "result_ref": result.get("result_ref"),
        "reason": result.get("reason"),
        "business_reason": business.get("reason"),
    }
    parts = ["RESULT"]
    for key, value in fields.items():
        if not isinstance(value, str) or not value:
            continue
        text = " ".join(value.split())
        if key != "result_ref":
            # Machine-code prefixes are useful; trailing prose may contain private data.
            match = re.match(r"[A-Za-z_][A-Za-z0-9_.:-]*", text)
            text = (match[0] + ("..." if match.end() < len(text) else "")) if match else "details_in_json"
        if key not in {"action_id", "receipt_action_id", "result_ref"}:
            text = re.sub(r"(?<![0-9])1[0-9]{10}(?![0-9])", "[redacted]", text)
        display = text if re.fullmatch(r"[A-Za-z0-9_./:-]+", text) else json.dumps(text, ensure_ascii=True)
        limit = {
            "result_ref": 256,
            "action_id": 64,
            "receipt_action_id": 64,
            "reason": 80,
            "business_reason": 80,
        }.get(key, 32)
        if len(display) > limit:
            display = display[: limit - 3] + "..."
        parts.append(f"{key}={display}")
    summary = " ".join(parts)
    return summary if len(summary) <= 768 else summary[:765] + "..."


def _emit_debug_result(tool, result):
    emit(result)
    print(_result_summary(tool, result), file=sys.stderr, flush=True)


async def dispatch(app: Application, tool: str, arguments: dict):
    """The JSON-lines debugger and CLI use the same Application as MCP."""
    methods = {
        "observe": app.get_page_state,
        "get_page_state": app.get_page_state,
        "get_session_metrics": app.get_session_metrics,
        "get_observation": app.get_observation,
        "get_tool_result": app.get_tool_result,
        "get_observation_image": app.get_observation_image,
        "continue_observation": app.continue_observation,
        "record_task_progress": app.record_task_progress,
        "read_task_progress": app.read_task_progress,
        "screenshot": app.screenshot,
        "act": app.act,
        "act_batch": app.act_batch,
        "start_session": app.start_session,
        "new_session": app.new_session,
        "start_mirror": app.start_mirror,
        "stop_mirror": app.stop_mirror,
        "open_app": app.open_app,
        "find_element": app.find_element,
        "read_screen_text": app.read_screen_text,
        "run_skill": app.run_skill,
        "record_demo": app.record_demo,
        "query_knowledge": app.query_knowledge,
        "write_knowledge": app.write_knowledge,
        "prepare_knowledge_update": app.prepare_knowledge_update,
        "get_trial_state": app.get_trial_state,
        "record_verification_witness": app.record_verification_witness,
        "init_device": app.init_device,
        "get_desktop_state": app.get_desktop_state,
    }
    if tool == "get_task_state":
        return app.get_task_state()
    if tool == "stop":
        return await app.stop()
    if tool not in methods:
        raise AgentError("E_TOOL", "Unknown debugger tool", tool=tool)
    result = methods[tool](**arguments)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _session_result_context(app: Application, result: dict, arguments: dict) -> dict:
    """Explain only referenced session observations, using cached configuration."""
    runtime = app._runtime
    if runtime is None:
        return {}
    session = runtime.session
    business = result.get("result")
    if result.get("replayed") is True or isinstance(business, dict) and business.get("replayed") is True:
        return {"session_id": session.session_id, "control_state": session.control_state}
    observation_ids, action_ids, payloads = [], [], []

    def references(value):
        if not isinstance(value, dict):
            return
        payloads.append(value)
        view = value.get("observation_view")
        if isinstance(view, dict):
            observation_ids.append(view.get("observation_id"))
        observations = value.get("observations", {})
        if isinstance(observations, dict):
            observation_ids.extend(observations.get(key) for key in ("current", "after", "before"))
        if value.get("action_id"):
            action_ids.append(value["action_id"])
        references(value.get("result"))
        for step in value.get("steps", []):
            if isinstance(step, dict) and step.get("action_id"):
                action_ids.append(step["action_id"])
        for step in value.get("results", []):
            references(step)
        origin = value.get("origin", {})
        if isinstance(origin, dict):
            observation_ids.append(origin.get("observation_id"))

    references(result)
    context = {"session_id": session.session_id, "control_state": session.control_state}
    record = next((session.actions[aid] for aid in reversed(action_ids) if aid in session.actions), None)
    request = arguments.get("request", {})
    if record is not None:
        request = record["request"]
        outcome = record["result"]
        context["last_action"] = {
            key: deepcopy(outcome[key])
            for key in ("action_id", "status", "verification", "reason", "error", "verification_scope")
            if key in outcome
        }
        delivery = outcome.get("delivery_diagnostics")
        if isinstance(delivery, dict):
            context["last_action"]["delivery_status"] = delivery.get("status")
        observations = outcome.get("observations", {})
        observation_ids.extend(observations.get(key) for key in ("after", "before"))
    observation = next(
        (session.observations[oid] for oid in observation_ids if oid in session.observations), None
    )
    if observation is None or observation.page_id is not None:
        return context
    if observation.diagnostics.get("capture_kind") == "state" or not any(
        node.source in {"T0", "T1"} and node.visible and (node.text or node.content_desc or node.resource_id)
        for node in observation.elements
    ):
        return context
    target = request.get("target", {})
    app_id = target.get("app_id")
    uis = {**session.ui_cache, **session.verification_ui_adjustments}
    for item in session.trial_overlays.get(request.get("trial_id"), []):
        if item["target_type"] == "ui":
            from phone_agent.common.models import UIFile

            ui = UIFile.model_validate(item["payload"])
            uis[ui.app_id] = ui
    ui = uis.get(app_id)
    if ui is None:
        ui = next((ui for ui in uis.values() if ui.app_package == observation.app_package), None)
    if ui is not None and ui.app_package and ui.app_package != observation.app_package:
        return context
    if ui is not None:
        from phone_agent.perception.fingerprints import explain_page_detection

        explanation = explain_page_detection(observation, ui)
        locating = [(record or {}).get("result", {}), *payloads]
        layers, complete = [], False
        for value in locating:
            resolved = value.get("resolved", {})
            for candidate in (value.get("tiers_tried"), resolved.get("tiers_tried")):
                if isinstance(candidate, list) and candidate:
                    layers, complete = deepcopy(candidate), True
                    break
            if layers:
                break
        if not layers:
            layers = next(
                (
                    [value["resolved"]["layer"]]
                    for value in locating
                    if value.get("resolved", {}).get("layer")
                ),
                [],
            )
        explanation.update(
            requested_page_id=target.get("page_id"),
            recognized_page_id=observation.page_id,
            attempted_layers=layers,
            attempted_layers_complete=complete,
            observation_ref={"tool": "get_observation", "observation_id": observation.observation_id},
        )
        context["unknown_page"] = explanation
    return context


def _present_result(app: Application, tool: str, arguments: dict, result: dict, detail: str) -> dict:
    """Archive the untouched return before adding any CLI-only presentation data."""
    if tool == "prepare_knowledge_update":
        return app.present_result(tool, result, detail=detail, context={"updates": arguments.get("updates")})
    if tool in {"open_app", "get_trial_state", "record_verification_witness"} or (
        tool == "run_skill" and is_ui_trial_result(result)
    ):
        return app.present_result(tool, result, detail=detail)
    if tool not in {"act", "act_batch", "run_skill", "observe", "get_page_state", "continue_observation"}:
        return present_tool_result(tool, result, detail=detail)
    return app.present_result(
        tool, result, detail=detail, context=_session_result_context(app, result, arguments)
    )


async def _run(args) -> int:
    if args.command == "native-prepare":
        from phone_agent.native_resources import cache_root, components, prepare_resource

        selected = list(dict.fromkeys(args.components or components()))
        resources = []
        for component in selected:
            resources.append(
                await asyncio.to_thread(
                    prepare_resource, component, cache_dir=args.cache_dir, timeout=args.timeout
                )
            )
        emit({"status": "ready", "cache_dir": str(cache_root(args.cache_dir)), "resources": resources})
        return 0
    if args.command in {"agent-setup", "agent-check"}:
        from phone_agent.agent_onboarding import check_agent, resolve_paths, setup_agent

        paths = resolve_paths(
            args.agent,
            args.config,
            args.project_root,
            args.client_config,
            args.skills_dir,
            getattr(args, "profile", None),
        )
        if args.command == "agent-setup":
            result = setup_agent(paths, replace=args.replace)
            emit(result)
            return 0 if result["configuration_ready"] else 2
        result = await check_agent(paths, connect=args.connect)
        emit(result)
        return 0 if result["status"] in {"configuration_ready", "mcp_connected"} else 2
    app = Application(args.config)
    try:
        return await _run_application(args, app)
    finally:
        app.close()


async def _run_application(args, app) -> int:
    if args.command == "mcp-config":
        from phone_agent.mcp_config import render_mcp_config

        print(render_mcp_config(app.config_path, args.format), end="")
        return 0
    if args.command == "input-probe":
        from phone_agent.device.input_probe import (
            probe_input_capabilities,
            probe_input_state,
            probe_touch_stream,
        )

        if args.state:
            result = await asyncio.to_thread(probe_input_state, app.config, args.output_dir)
        elif args.node:
            result = await asyncio.to_thread(
                probe_touch_stream, app.config, args.output_dir, args.node, args.seconds
            )
        else:
            result = await asyncio.to_thread(probe_input_capabilities, app.config, args.output_dir)
        emit(result)
        return (
            0
            if result.get("status", "") in {"touch_device_found", "touch_stream_observed"} or args.state
            else 2
        )
    if args.command == "probe-driver":
        from phone_agent.driver_probe import run_probe

        emit(
            await asyncio.to_thread(
                run_probe,
                app.config,
                args.output_dir,
                args.backend,
                args.sdl_prefix,
                args.compatibility_library,
                args.text,
                args.keys,
                args.hold_ms,
                transport=app.driver_transport(app.config.driver),
            )
        )
        return 0
    if args.command == "schema":
        from phone_agent.common.models import ActionBatchRequest, ActionRequest, DeviceFile, UIFile
        from phone_agent.config import AppConfig

        emit(
            {
                "ui": UIFile,
                "device": DeviceFile,
                "action": ActionRequest,
                "batch": ActionBatchRequest,
                "config": AppConfig,
            }[args.kind].model_json_schema()
        )
        return 0
    if args.command == "doctor":
        result = await asyncio.to_thread(app.doctor, args.output)
        emit(result)
        return 0 if result["ready"] else 2
    if args.command == "ocr":
        from phone_agent.perception.ocr import create_ocr_backend

        backend = create_ocr_backend(app.config.perception.ocr_backend)
        timings = TimingRecorder()
        with timings.activate():
            elements = await asyncio.to_thread(backend.recognize, args.image)
        result = {
            "backend": app.config.perception.ocr_backend,
            "elements": [element.model_dump(mode="json") for element in elements],
            "timings": timings.snapshot(),
        }
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        emit(result)
        return 0
    if args.command == "mirror":
        emit(await app.start_mirror(mouse=args.mouse, keyboard=args.keyboard))
        return 0
    if args.command == "mirror-stop":
        emit(await app.stop_mirror())
        return 0
    if args.command == "bind":
        driver_config = app.config.driver
        from phone_agent.device.cua_driver import CuaDriver

        driver = CuaDriver(
            args.pid,
            args.window_id,
            driver_config.executable,
            driver_config.timeout_seconds,
            transport=app.driver_transport(driver_config),
        )
        window = await asyncio.to_thread(driver.ensure_target)
        rect = (
            Rect(
                left=args.content_rect[0],
                top=args.content_rect[1],
                right=args.content_rect[2],
                bottom=args.content_rect[3],
            )
            if args.content_rect
            else None
        )
        config = app.config.model_copy(
            update={
                "window": WindowConfig(
                    pid=args.pid, window_id=args.window_id, content_rect=rect, borderless=args.borderless
                )
            }
        )
        save_config(app.config_path, config)
        emit({"status": "bound", "window": window, "config": str(app.config_path)})
        return 0
    if args.command == "inspect":
        state = await app.get_page_state(args.app_id)
        if args.html:
            state["report"] = str(render_report(state, args.html))
        emit(state)
        return 0
    if args.command == "init-device":
        emit(await app.init_device())
        return 0
    if args.command == "desktop-state":
        emit(await app.get_desktop_state())
        return 0
    if args.command == "import-demo":
        from phone_agent.recording import RecordingManager

        # Imports are offline Evidence work and do not require a connected phone.
        recorder = RecordingManager(app.store, "import_" + __import__("uuid").uuid4().hex)
        emit(recorder.import_evidence(args.trajectory))
        return 0
    if args.command == "debug":
        print('JSON-lines debugger: {"tool":"observe","arguments":{}}; exit with EOF.', file=sys.stderr)
        while line := await asyncio.to_thread(sys.stdin.readline):
            tool = None
            try:
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise ValueError("Debugger request must be a JSON object")
                tool = value.get("tool")
                arguments = value.get("arguments", {})
                if not isinstance(arguments, dict):
                    raise ValueError("Debugger arguments must be a JSON object")
                arguments = dict(arguments)
                argument_detail = (
                    arguments.pop("detail", args.detail)
                    if tool in KNOWLEDGE_OUTPUT_TOOLS | {"run_skill"}
                    else args.detail
                )
                detail = value.get("detail", argument_detail)
                if detail not in ("summary", "full"):
                    raise ValueError("detail must be 'summary' or 'full'")
                result = await dispatch(app, value["tool"], arguments)
                _emit_debug_result(tool, _present_result(app, tool, arguments, result, detail))
            except (AgentError, ValidationError, OSError, ValueError, KeyError, TypeError) as exc:
                _emit_debug_result(
                    tool,
                    exc.as_dict()
                    if isinstance(exc, AgentError)
                    else {"error": "E_REQUEST", "message": str(exc)},
                )
        return 0
    raise AgentError("E_COMMAND", "Unknown command")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Single-device phone automation through a real mirror window"
    )
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    commands = parser.add_subparsers(dest="command", required=True)
    from phone_agent.native_resources import components

    native = commands.add_parser("native-prepare", help="Explicitly prepare cached host native components")
    native.add_argument(
        "components", nargs="*", metavar="COMPONENT", help="clipboard, vision_ocr, sdl_ingress; default: all"
    )
    native.add_argument("--cache-dir", type=Path, help="Persistent cache (or PHONE_AGENT_NATIVE_CACHE)")
    native.add_argument(
        "--timeout", type=float, default=180, help="Lock/build budget per component, at most 300s"
    )
    doctor = commands.add_parser("doctor", help="Read-only environment/device diagnostic")
    doctor.add_argument("--output", type=Path)
    doctor.add_argument("--json", action="store_true", help="Output is JSON by default")
    input_probe = commands.add_parser("input-probe", help="Inspect read-only phone input capabilities")
    input_probe.add_argument("--output-dir", type=Path, default=Path("artifacts/input-observation-reuse"))
    input_probe.add_argument("--node", help="A discovered /dev/input/eventN touchscreen to observe")
    input_probe.add_argument("--state", action="store_true", help="Archive read-only InputReader state")
    input_probe.add_argument(
        "--seconds", type=float, default=45, help="Bounded background listening duration, at most 900s"
    )
    ocr = commands.add_parser("ocr", help="Run the configured OCR against an existing screenshot")
    ocr.add_argument("image", type=Path)
    ocr.add_argument("--output", type=Path)
    mirror = commands.add_parser(
        "mirror", help="Start one configured scrcpy mirror and calibrate its exact window"
    )
    mirror.add_argument("--mouse", choices=get_args(InputMode), help="Override mirror.mouse_mode")
    mirror.add_argument("--keyboard", choices=get_args(InputMode), help="Override mirror.keyboard_mode")
    commands.add_parser("mirror-stop", help="Stop the exact software-owned mirror window")
    bind = commands.add_parser("bind", help="Bind an existing exact mirror window")
    bind.add_argument("--pid", type=int, required=True)
    bind.add_argument("--window-id", type=int, required=True)
    bind.add_argument("--content-rect", type=float, nargs=4, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"))
    bind.add_argument("--borderless", action="store_true")
    inspect_parser = commands.add_parser(
        "inspect", help="Capture phone tree/screenshot and optional HTML overlay"
    )
    inspect_parser.add_argument("--app-id")
    inspect_parser.add_argument("--html", type=Path)
    commands.add_parser("init-device", help="Write actual connected-device metadata to YAML")
    commands.add_parser(
        "desktop-state", help="Read cursor, foreground app and bound mirror through the project driver"
    )
    probe = commands.add_parser("probe-driver", help="Diagnose driver events in an isolated native window")
    probe.add_argument("--output-dir", type=Path, default=Path("artifacts/driver-probe"))
    probe.add_argument("--backend", choices=("native", "sdl"), default="native")
    probe.add_argument("--sdl-prefix", type=Path, default=Path("/usr/local"))
    probe.add_argument("--compatibility-library", type=Path)
    probe.add_argument("--text", default=None, help="After click/drag, type only into the isolated probe PID")
    probe.add_argument("--keys", nargs="+", help="Test one hotkey only in the isolated probe PID")
    probe.add_argument("--hold-ms", type=int, help="Measure one stationary hold in the isolated probe window")
    debug = commands.add_parser("debug", help="Persistent JSON-lines observation/action session")
    debug.add_argument("--detail", choices=("summary", "full"), default="summary")
    commands.add_parser("serve", help="Run the stdio MCP server")
    mcp_config = commands.add_parser(
        "mcp-config", help="Render local MCP client configuration; no device startup"
    )
    mcp_config.add_argument("--format", choices=("json", "codex", "hermes"), default="json")
    for name in ("agent-setup", "agent-check"):
        command = commands.add_parser(
            name,
            help="Install local Agent integration"
            if name == "agent-setup"
            else "Check local Agent integration without phone I/O",
        )
        command.add_argument("--agent", choices=("codex", "hermes"), required=True)
        command.add_argument("--project-root", type=Path)
        command.add_argument("--profile", help="Hermes profile; defaults to its active profile")
        command.add_argument("--client-config", type=Path)
        command.add_argument("--skills-dir", type=Path, help="Agent skills parent directory")
        if name == "agent-setup":
            command.add_argument(
                "--replace", action="store_true", help="Back up and replace a conflicting project entry"
            )
        else:
            command.add_argument(
                "--connect",
                action="store_true",
                help="Probe the registered stdio server using read-only idle tools",
            )
    schema = commands.add_parser(
        "schema", help="Export the implemented JSON Schema for real YAML/request validation"
    )
    schema.add_argument("kind", choices=("ui", "device", "action", "batch", "config"))
    import_demo = commands.add_parser("import-demo", help="Import an observed trajectory and XML as Evidence")
    import_demo.add_argument("trajectory", type=Path)
    args = parser.parse_args(argv)
    if args.command == "native-prepare":
        unknown = set(args.components) - components().keys()
        if unknown:
            parser.error("unknown native component: " + ", ".join(sorted(unknown)))
    if args.command == "serve":
        from phone_agent.server import create_server

        create_server(args.config).run(transport="stdio")
        return
    try:
        status = asyncio.run(_run(args))
    except (AgentError, ValidationError, OSError, ValueError) as exc:
        result = exc.as_dict() if isinstance(exc, AgentError) else {"error": "E_REQUEST", "message": str(exc)}
        if args.command == "debug":
            _emit_debug_result(None, result)
        else:
            emit(result)
        status = 1
    raise SystemExit(status)


if __name__ == "__main__":
    main()
