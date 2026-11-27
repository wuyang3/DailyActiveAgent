"""Read-only hierarchy acquisition through Android's utility or an existing RPC.

uiautomator2's ordinary constructor starts a server and may push a jar. This
adapter uses the built-in ``uiautomator dump`` via the injected read-only ADB
client by default. A configured existing HTTP endpoint receives only
dumpWindowHierarchy RPC calls. No Device object, action methods or implicit
service initialization is exposed.
"""

import json
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from phone_agent.common.errors import AgentError
from phone_agent.common.read_deadline import read_timeout
from phone_agent.device.adb import validate_hierarchy_mode


class ReadOnlyUiautomator:
    def __init__(self, endpoint: str | None, timeout: float = 1, adb=None):
        self.endpoint = endpoint
        self.timeout = timeout
        self._adb = adb
        if endpoint:
            parsed = urlparse(endpoint)
            if parsed.scheme != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
                raise AgentError("E_CONFIG", "UIAutomator endpoint must be a loopback HTTP URL")

    def dump_hierarchy(self, mode: str = "normal") -> str:
        validate_hierarchy_mode(mode)
        if not self.endpoint:
            if self._adb is not None:
                return self._adb.hierarchy(mode=mode)
            raise AgentError("E_T0_UNAVAILABLE", "No existing UIAutomator endpoint configured")
        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "dumpWindowHierarchy", "params": [mode == "compressed", 50]}
        )
        request = Request(
            self.endpoint.rstrip("/") + "/jsonrpc/0",
            body.encode(),
            {"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=read_timeout(self.timeout)) as response:
                value = json.load(response)
        except (OSError, ValueError) as exc:
            raise AgentError("E_T0_UNAVAILABLE", str(exc)) from exc
        if not isinstance(value.get("result"), str):
            raise AgentError("E_T0_UNAVAILABLE", "No hierarchy returned", response=value)
        return value["result"]
