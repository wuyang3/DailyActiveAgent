"""Pure parsers for the two read-only input journals; no probes or device I/O."""

import re


def parse_input_capabilities(raw: str) -> list[dict]:
    devices = []
    for match in re.finditer(
        r"^add device \d+: (/dev/input/event\d+)\s*\n(.*?)(?=^add device \d+:|\Z)",
        raw,
        re.MULTILINE | re.DOTALL,
    ):
        body = match[2]
        name = re.search(r'^\s*name:\s*"([^"\n]*)"', body, re.MULTILINE)
        devices.append(
            {
                "path": match[1],
                "name": name[1] if name else None,
                "touchscreen": all(field in body for field in ("ABS_MT_POSITION_X", "ABS_MT_POSITION_Y")),
                "multitouch_slots": "ABS_MT_SLOT" in body,
                "tracking_ids": "ABS_MT_TRACKING_ID" in body,
            }
        )
    return devices


def parse_touch_state(raw: str, device_path: str) -> dict:
    """Resolve path -> EventHub id -> InputReader mapper, checking every copy.

    Android/vendor dumps can repeat their entire reader section. All matching
    Last Raw Touch and Last Cooked Touch counts must agree, including copies.
    A nonzero count proves held input, but cannot initialize Type-B slot ids.
    """
    unknown = {"known": False, "input_active": False, "active_contacts": None, "path": device_path}
    hubs = set()
    headers = list(re.finditer(r"(?m)^( +)(-?\d+):[^\n]*$", raw))
    for index, header in enumerate(headers):
        end = next(
            (other.start() for other in headers[index + 1 :] if len(other[1]) <= len(header[1])), len(raw)
        )
        paths = re.findall(r"(?m)^\s*Path:\s*(\S+)\s*$", raw[header.end() : end])
        if device_path in paths:
            if paths != [device_path]:
                return unknown | {"reason": "ambiguous_eventhub_path"}
            hubs.add(int(header[2]))
    if len(hubs) != 1:
        return unknown | {"reason": "eventhub_path_missing_or_ambiguous"}
    counts = []
    readers = list(re.finditer(r"(?m)^  Device -?\d+:[^\n]*$", raw))
    for index, header in enumerate(readers):
        end = readers[index + 1].start() if index + 1 < len(readers) else len(raw)
        body = raw[header.end() : end]
        ids = re.findall(r"EventHub Devices:\s*\[([^\]]*)\]", body)
        if len(ids) != 1:
            continue
        linked = [int(value) for value in re.findall(r"\d+", ids[0])]
        if not hubs.intersection(linked):
            continue
        if len(linked) != 1:
            return unknown | {"reason": "merged_inputreader_devices"}
        raw_touch = re.search(r"Last Raw Touch:(.*?)(?=Last Cooked|\Z)", body, re.DOTALL)
        raw_counts = re.findall(r"(?m)^\s*(\d+) pointers:", raw_touch[1] if raw_touch else "")
        cooked_counts = re.findall(r"Last Cooked Touch:\s*pointerCount=(\d+)", body)
        if len(raw_counts) != 1 or len(cooked_counts) != 1 or raw_counts != cooked_counts:
            return unknown | {"reason": "raw_cooked_missing_or_disagree"}
        counts.append(int(raw_counts[0]))
    if not counts or len(set(counts)) != 1:
        return unknown | {"reason": "inputreader_copies_missing_or_disagree"}
    return {
        "known": True,
        "input_active": counts[0] != 0,
        "active_contacts": counts[0],
        "path": device_path,
        "copies": len(counts),
    }


class TouchEventParser:
    """Type-B contact boundaries. An initially held contact stays uninitialized.

    BTN_TOUCH UP followed by SYN_REPORT provides a grounded all-contact release
    when initial slot ids are unknown. SYN_DROPPED is terminal to the provider.
    The default preserves the U0 parser's already-idle construction contract.
    """

    def __init__(self, *, initial_idle: bool = True):
        self.slot = 0
        self.slots = set()
        self.known = initial_idle
        self._all_up = False
        self._last_time = -1.0

    def feed(self, line: str) -> dict | None:
        match = re.search(r"\[\s*(\d+(?:\.\d+)?)\]\s+(\w+)\s+(\w+)\s+(\w+)", line)
        if not match:
            return {"event": "stream_gap"} if "EV_" in line else None
        clock, kind, code, value = match.groups()
        clock = float(clock)
        if clock < self._last_time or code == "SYN_DROPPED":
            self.known = False
            return {"event": "stream_gap", "device_time": clock}
        self._last_time = clock
        if kind == "EV_KEY" and code == "BTN_TOUCH":
            self._all_up = value in ("UP", "00000000")
            return None
        if kind == "EV_SYN" and code == "SYN_REPORT" and self._all_up:
            self._all_up = False
            if not self.known:
                self.known = True
                self.slots.clear()
                return {"event": "idle", "input_active": False, "active_contacts": 0, "device_time": clock}
            if self.slots:
                return {"event": "stream_gap", "device_time": clock}
            return None
        if kind != "EV_ABS" or code not in ("ABS_MT_SLOT", "ABS_MT_TRACKING_ID"):
            return None
        try:
            number = int(value, 16)
        except ValueError:
            return {"event": "stream_gap", "device_time": clock}
        if code == "ABS_MT_SLOT":
            self.slot = number
            return None
        released = number == 0xFFFFFFFF
        if released:
            self.slots.discard(self.slot)
        else:
            self.slots.add(self.slot)
        return {
            "event": "end" if released else "start",
            "slot": self.slot,
            "input_active": bool(self.slots) if self.known else True,
            "active_contacts": len(self.slots) if self.known else None,
            "device_time": clock,
        }


class MirrorEventParser:
    """Replay the exact owned process journal; installation alone grants no idle."""

    def __init__(self, pid: int, window_id: int, title: str):
        self.pid, self.window_id, self.title = pid, window_id, title
        self.installed = False
        self.initial_idle = False
        self.bootstrap_active = False
        self.tokens = set()
        self.last_time = -1

    @property
    def ready(self) -> bool:
        return self.installed and self.initial_idle

    @property
    def active(self) -> bool:
        return self.bootstrap_active or bool(self.tokens)

    def feed(self, record: dict) -> dict | None:
        if not isinstance(record, dict):
            return {"event": "stream_gap", "reason": "invalid_mirror_record"}
        action = record.get("action")
        if action == "loaded":
            if self.installed or record.get("pid") != self.pid:
                return {"event": "stream_gap", "reason": "mirror_restarted"}
            return None
        if action not in ("input_observer_ready", "input_observer_state", "input", "input_observer_gap"):
            return None  # preserve existing Cua compatibility diagnostics
        timestamp = record.get("monotonic_ns")
        if (
            record.get("source") != "mirror_manual"
            or type(timestamp) is not int
            or timestamp < self.last_time
        ):
            return {"event": "stream_gap", "reason": "mirror_source_or_clock"}
        self.last_time = timestamp
        if action == "input_observer_ready":
            if (
                self.installed
                or record.get("pid") != self.pid
                or not record.get("keyboard_receiver_available")
            ):
                return {"event": "stream_gap", "reason": "mirror_handshake"}
            self.installed = True
            return {"event": "state"}
        if not self.installed:
            return {"event": "stream_gap", "reason": "mirror_missing_handshake"}
        if action == "input_observer_gap":
            return {"event": "stream_gap", "reason": "native_gap"}
        if action == "input_observer_state":
            keys, buttons = record.get("held_keys"), record.get("held_buttons")
            if (
                record.get("pid") != self.pid
                or record.get("window_title") != self.title
                or type(keys) is not int
                or type(buttons) is not int
                or min(keys, buttons) < 0
            ):
                return {"event": "stream_gap", "reason": "mirror_native_state"}
            self.bootstrap_active = self.bootstrap_active or bool(keys or buttons)
            if record.get("stable") is True and record.get("initial_idle") is True and keys == buttons == 0:
                self.initial_idle = True
                self.bootstrap_active = False
            return {"event": "state"}
        if record.get("window_id") != self.window_id:
            return {"event": "stream_gap", "reason": "mirror_window_changed"}
        kind, phase = record.get("kind"), record.get("phase")
        field = {"mouse": "button", "keyboard": "key_code", "wheel": "momentum"}.get(kind)
        value = record.get(field) if field else None
        if field is None or type(value) not in (int, bool) or phase not in ("start", "update", "end"):
            return {"event": "stream_gap", "reason": "mirror_input_shape"}
        token = (kind, value)
        if phase == "start":
            self.tokens.add(token)
        elif token not in self.tokens:
            return {"event": "stream_gap", "reason": "mirror_unmatched_edge"}
        elif phase == "end":
            self.tokens.remove(token)
        active = record.get("active")
        if type(active) not in (bool, int) or active not in (0, 1) or bool(active) != bool(self.tokens):
            return {"event": "stream_gap", "reason": "mirror_active_disagrees"}
        return {"event": phase, "input_active": self.active}
