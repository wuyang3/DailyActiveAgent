"""Read-only, action-deduplicated statistics from session Evidence.

Duration summaries contain count/total_ms/avg_ms/median_ms/max_ms; empty
samples have null durations. Stage and child-command summaries overlap and
must remain separate. Protocol bytes are measured receipts, never YAML size.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from phone_agent.common.errors import AgentError
from phone_agent.knowledge.evidence import evidence_yaml_load
from phone_agent.knowledge.files import identifier, read_bytes, within


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _stats(values):
    return {
        "count": len(values),
        "total_ms": round(sum(values), 3) if values else None,
        "avg_ms": round(sum(values) / len(values), 3) if values else None,
        "median_ms": round(median(values), 3) if values else None,
        "max_ms": round(max(values), 3) if values else None,
    }


def _group_stats(groups):
    return {name: _stats(values) for name, values in sorted(groups.items())}


def _put(records, conflicts, key, value, warn, source, kind):
    if not isinstance(key, str) or not key:
        warn("invalid_identifier", source, kind=kind)
    elif key not in records:
        records[key] = value
    elif records[key] != value:
        conflicts.add(key)
        warn("conflicting_record", source, kind=kind, identifier=key)
    else:
        warn("duplicate_record", source, kind=kind, identifier=key)


def _spans(timing, warn, action_id):
    spans = timing.get("spans")
    if not isinstance(spans, list):
        warn("missing_spans", action_id)
        return []
    index = {}
    for span in spans:
        if (
            not isinstance(span, dict)
            or type(span.get("id")) is not int
            or "parent_id" not in span
            or not (span["parent_id"] is None or type(span["parent_id"]) is int)
            or not isinstance(span.get("name"), str)
            or not _number(span.get("duration_ms"))
        ):
            warn("invalid_span", action_id)
            return []
        if span["id"] in index:
            if index[span["id"]] != span:
                warn("conflicting_span", action_id)
                return []
            warn("duplicate_span", action_id)
        index[span["id"]] = span
    result = []
    for span in index.values():
        ancestors, seen, parent = [], {span["id"]}, span["parent_id"]
        while parent is not None:
            if parent not in index or parent in seen:
                warn("invalid_span_parent", action_id, span_id=span["id"])
                return []
            seen.add(parent)
            ancestors.append(index[parent]["name"])
            parent = index[parent]["parent_id"]
        result.append((span, ancestors))
    return result


def collect_session_metrics(root: Path, session_id: str) -> dict:
    """Read one explicit session; reject path violations and report partial evidence."""
    identifier(session_id)
    root = Path(root).expanduser().absolute()
    if root.is_symlink():
        raise AgentError("E_INVALID_PATH", "Symlinks are forbidden in knowledge paths")
    root = root.resolve()
    directory = within(root, "Evidence", "sessions", session_id)
    if not directory.exists():
        raise AgentError("E_FILE_NOT_FOUND", "Session Evidence does not exist", session_id=session_id)
    if not directory.is_dir():
        raise AgentError("E_INVALID_PATH", "Expected a session Evidence directory")
    warnings, actions, timings, receipts = [], {}, {}, {}
    conflicts = {kind: set() for kind in ("action", "timing", "protocol")}
    file_counts, archive_bytes, archive_reads = Counter(), 0, 0

    def warn(code, source, **details):
        warnings.append({"code": code, "source": source, **details})

    for entry in sorted(directory.iterdir()):
        kind = next(
            (
                k
                for k in ("observation", "timing", "mcp_response", "tool_result")
                if entry.name.startswith(k + "_") and entry.suffix == ".yaml"
            ),
            None,
        )
        if kind is None:
            continue
        path = within(root, "Evidence", "sessions", session_id, entry.name)
        file_counts[kind] += 1
        try:
            content = read_bytes(root, path)
        except OSError:
            warn("unreadable_file", entry.name)
            continue
        if content is None:
            warn("missing_file", entry.name)
            continue
        if kind == "tool_result":
            archive_bytes += len(content)
            archive_reads += 1
            continue
        try:
            record = evidence_yaml_load(content)
        except (AgentError, RecursionError):
            warn("invalid_yaml", entry.name)
            continue
        if not isinstance(record, dict):
            warn("invalid_record", entry.name)
            continue
        if kind == "observation":
            if "request" not in record and "result" not in record:
                continue  # Ordinary read-only observations carry no action.
            request, result = record.get("request"), record.get("result")
            if not isinstance(request, dict) or not isinstance(result, dict):
                warn("invalid_action", entry.name)
                continue
            if request.get("session_id") not in (None, session_id):
                warn("session_mismatch", entry.name)
                continue
            _put(
                actions,
                conflicts["action"],
                result.get("action_id"),
                (request, result),
                warn,
                entry.name,
                "action",
            )
        else:
            if record.get("session_id") != session_id:
                warn("session_mismatch", entry.name)
                continue
            key = record.get("action_id" if kind == "timing" else "call_id")
            _put(
                timings if kind == "timing" else receipts,
                conflicts["timing" if kind == "timing" else "protocol"],
                key,
                record.get("timings") if kind == "timing" else record,
                warn,
                entry.name,
                "timing" if kind == "timing" else "protocol",
            )

    all_ids = set(actions) | set(timings)
    for kind, records in (("action", actions), ("timing", timings), ("protocol", receipts)):
        for key in conflicts[kind]:
            records.pop(key, None)
    action_types, statuses, layers, failures = Counter(), Counter(), Counter(), Counter()
    by_type, stages, delivery, commands, after = (defaultdict(list) for _ in range(5))
    durations = []
    for action_id in sorted(all_ids):
        action = actions.get(action_id)
        action_type = None
        if action is None:
            warn("missing_action", action_id)
        else:
            request, result = action
            action_type, status = request.get("action_type"), result.get("status")
            if isinstance(action_type, str):
                action_types[action_type] += 1
            else:
                warn("missing_action_type", action_id)
                action_type = None
            if isinstance(status, str):
                statuses[status] += 1
            else:
                warn("missing_status", action_id)
            resolved = result.get("resolved")
            if isinstance(resolved, dict):
                if isinstance(resolved.get("layer"), str):
                    layers[resolved["layer"]] += 1
                diagnostics = resolved.get("diagnostics", [])
                if not isinstance(diagnostics, list):
                    warn("invalid_layer_diagnostics", action_id)
                    diagnostics = []
                for diagnostic in diagnostics:
                    if isinstance(diagnostic, dict) and all(
                        isinstance(diagnostic.get(key), str) for key in ("layer", "reason")
                    ):
                        failures[diagnostic["layer"] + ":" + diagnostic["reason"]] += 1
        timing = timings.get(action_id)
        if not isinstance(timing, dict) or timing.get("unit") != "ms" or not _number(timing.get("total_ms")):
            warn("missing_or_invalid_timing", action_id)
            continue
        durations.append(timing["total_ms"])
        if action_type is not None:
            by_type[action_type].append(timing["total_ms"])
        for span, ancestors in _spans(timing, warn, action_id):
            name, duration = span["name"], span["duration_ms"]
            if span["parent_id"] is None:
                stages[name].append(duration)
            if name == "runtime.delivery" and span["parent_id"] is None and action_type is not None:
                delivery[action_type].append(duration)
            if name.startswith("driver.command.") and "runtime.delivery" in ancestors:
                commands[name].append(duration)
            if name in {"runtime.observe." + x for x in ("tree", "context", "capture", "ocr", "state")}:
                if "runtime.observe.after" in ancestors:
                    after[name.rsplit(".", 1)[-1]].append(duration)

    protocol_by_tool, protocol_elapsed = {}, []
    for call_id, receipt in sorted(receipts.items()):
        measured = receipt.get("measurement_status") == "measured"
        size = receipt.get("text_utf8_bytes")
        if (
            receipt.get("schema_version") != "1.0"
            or not isinstance(receipt.get("tool_name"), str)
            or not _number(receipt.get("started_at"))
            or not _number(receipt.get("server_elapsed_ms"))
            or receipt.get("measurement_status") not in ("measured", "unavailable")
            or (measured and (type(size) is not int or size < 0))
            or (not measured and size is not None)
            or any(
                type(receipt.get(k)) is not int or receipt[k] < 0
                for k in ("text_blocks", "image_blocks")
                if measured
            )
            or (measured and type(receipt.get("structured_content_present")) is not bool)
        ):
            warn("invalid_protocol_receipt", call_id)
            continue
        group = protocol_by_tool.setdefault(
            receipt["tool_name"],
            {
                "count": 0,
                "measured_count": 0,
                "unmeasured_count": 0,
                "text_utf8_bytes": None,
                "text_blocks": None,
                "image_blocks": None,
                "structured_content_count": None,
            },
        )
        group["count"] += 1
        group["measured_count" if measured else "unmeasured_count"] += 1
        protocol_elapsed.append(receipt["server_elapsed_ms"])
        if measured:
            for key, value in (
                ("text_utf8_bytes", size),
                ("text_blocks", receipt["text_blocks"]),
                ("image_blocks", receipt["image_blocks"]),
                ("structured_content_count", int(receipt["structured_content_present"])),
            ):
                group[key] = (group[key] or 0) + value
    measured_count = sum(g["measured_count"] for g in protocol_by_tool.values())
    unmeasured_count = sum(g["unmeasured_count"] for g in protocol_by_tool.values())
    return {
        "session_id": session_id,
        "runtime": {
            "action_count": len(all_ids),
            "action_record_count": len(actions),
            "by_action_type": dict(sorted(action_types.items())),
            "by_status": dict(sorted(statuses.items())),
            "by_resolved_layer": dict(sorted(layers.items())),
            "layer_diagnostics": dict(sorted(failures.items())),
            "duration_ms": _stats(durations),
            "duration_by_action_type": _group_stats(by_type),
            "root_spans": _group_stats(stages),
            "delivery_by_action_type": _group_stats(delivery),
            "driver_commands_under_delivery": _group_stats(commands),
            "after_reads": _group_stats(after),
        },
        "protocol": {
            "scope": "session_bound_responses",
            "available": bool(protocol_by_tool),
            "call_count": measured_count + unmeasured_count,
            "measured_count": measured_count,
            "unmeasured_count": unmeasured_count,
            "text_utf8_bytes": sum(g["text_utf8_bytes"] or 0 for g in protocol_by_tool.values())
            if measured_count
            else None,
            "by_tool_name": dict(sorted(protocol_by_tool.items())),
            "server_elapsed_ms": _stats(protocol_elapsed),
        },
        "archives": {
            "tool_result_yaml_files": file_counts["tool_result"],
            "tool_result_yaml_read_files": archive_reads,
            "tool_result_yaml_bytes": archive_bytes if archive_reads else None,
        },
        "evidence": {
            "files": dict(sorted(file_counts.items())),
            "warnings": warnings,
            "complete": not warnings,
        },
    }
