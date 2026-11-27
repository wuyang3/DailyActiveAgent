"""Persistent MCP stdio client for Cua Driver's synchronous callers."""

import asyncio
import logging
import os
from contextlib import AsyncExitStack, ExitStack
from datetime import timedelta
from threading import Lock

from anyio.abc import ObjectSendStream
from anyio.from_thread import start_blocking_portal
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.message import SessionMessage

from phone_agent.common.timing import timed
from phone_agent.device.cua_errors import DriverCall

logger = logging.getLogger(__name__)


class _RequestStream(ObjectSendStream[SessionMessage]):
    """Track the request handoff without depending on SDK exception messages."""

    def __init__(self, stream):
        self.stream = stream
        self.call: DriverCall | None = None

    async def send(self, item):
        if self.call is not None and getattr(item.message.root, "method", None) == "tools/call":
            # A failed/cancelled send can race the stdio writer. Only errors
            # before this boundary prove that the request was never handed off.
            self.call.request_started = True
        await self.stream.send(item)

    async def aclose(self):
        await self.stream.aclose()


async def _hold_session(executable, timeout, *, task_status):
    params = StdioServerParameters(command=executable, args=["mcp"], env=dict(os.environ))
    async with AsyncExitStack() as stack:
        async with asyncio.timeout(timeout):
            streams = await stack.enter_async_context(stdio_client(params))
            requests = _RequestStream(streams[1])
            client = await stack.enter_async_context(
                ClientSession(streams[0], requests, read_timeout_seconds=timedelta(seconds=timeout))
            )
            await client.initialize()
            await client.list_tools()
        stop = asyncio.Event()
        task_status.started((client, stop, requests))
        await stop.wait()


async def _call_tool(client, tool, arguments, timeout):
    async with asyncio.timeout(timeout):
        return await client.call_tool(tool, arguments, read_timeout_seconds=timedelta(seconds=timeout))


class CuaMcpTransport:
    """Own one child and one MCP session until close or connection failure."""

    def __init__(self):
        self._lock = Lock()
        self._resources = ExitStack()
        self._executable = None
        self._portal = self._session = None
        self._requests = None

    def _open(self, executable, timeout):
        with timed("driver.mcp.initialize"), ExitStack() as pending:
            portal = pending.enter_context(start_blocking_portal(name="cua-driver-mcp"))
            lifetime, (session, stop, requests) = portal.start_task(_hold_session, executable, timeout)
            pending.callback(lifetime.result)
            pending.callback(portal.call, stop.set)
            self._resources = pending.pop_all()
            self._executable = executable
            self._portal, self._session = portal, session
            self._requests = requests

    def _disconnect(self):
        resources, self._resources = self._resources, ExitStack()
        self._executable = None
        self._portal = self._session = None
        self._requests = None
        try:
            resources.close()
        except Exception as error:
            logger.warning("Cua Driver MCP shutdown reported %s", type(error).__name__)

    def close(self):
        with self._lock:
            self._disconnect()

    def call(self, executable, tool, arguments, *, timeout):
        call = DriverCall(tool)
        with self._lock:
            if self._executable != executable:
                self._disconnect()
                try:
                    self._open(executable, timeout)
                except Exception as error:
                    raise call.error(
                        "E_DRIVER_UNAVAILABLE",
                        "Could not initialize the Cua Driver MCP connection",
                        reason=type(error).__name__,
                    ) from error
            requests = self._requests
            requests.call = call
            try:
                response = self._portal.call(_call_tool, self._session, tool, arguments, timeout)
                result = response.model_dump(mode="json", by_alias=True, exclude_none=True)
            except Exception as error:
                self._disconnect()
                raise call.error(
                    "E_DRIVER_UNKNOWN",
                    "Cua Driver MCP returned no valid tool reply",
                    reason=type(error).__name__,
                ) from error
            finally:
                requests.call = None
            call.check_result(result)
            return result
