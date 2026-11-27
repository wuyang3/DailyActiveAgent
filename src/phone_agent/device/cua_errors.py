"""Delivery facts shared by Cua Driver's CLI and MCP transports."""

from dataclasses import dataclass

from phone_agent.common.errors import AgentError

INPUT_TOOLS = frozenset({"click", "drag", "hotkey", "press_key", "type_text"})


@dataclass
class DriverCall:
    tool: str
    request_started: bool = False

    def error(self, code: str, message: str, **details) -> AgentError:
        """Once input can reach the driver, an ambiguous error cannot prove refusal."""
        possibly_delivered = self.request_started and self.tool in INPUT_TOOLS
        return AgentError(
            "E_DRIVER_UNKNOWN" if possibly_delivered else code,
            message,
            possibly_delivered=possibly_delivered,
            **details,
        )

    def check_result(self, result: dict) -> None:
        # isError carries no execution phase. Keep the full reply as evidence;
        # error text (including validation/connection words) proves no delivery fact.
        if result.get("isError"):
            raise self.error("E_DRIVER_REFUSED", "Cua Driver reported a tool error", diagnostics=result)
