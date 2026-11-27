"""Sequential session and owned mirror lifecycle for Application."""

import asyncio
from contextlib import asynccontextmanager

from phone_agent.common.errors import AgentError
from phone_agent.config import load_config
from phone_agent.device import mirror
from phone_agent.knowledge import KnowledgeStore


class ApplicationLifecycleMixin:
    def get_task_state(self) -> dict:
        """Read the current session without initializing device adapters."""
        if self._runtime is not None:
            return self._runtime.get_task_state()
        return {
            "status": "not_started",
            "session_id": None,
            "session_generation": None,
            "control_state": "not_started",
            "queue_length": 0,
            "dirty_updates": [],
            "verification_dirty_updates": [],
            "trials": [],
        }

    def _reload_session_config(self):
        config = load_config(self.config_path)
        if config.driver.transport == "cli" and self.config.driver.transport == "mcp":
            self._cua_mcp.close()
        store = KnowledgeStore(self.config_path.parent / config.knowledge_root)
        self.config, self.store = config, store

    @asynccontextmanager
    async def _lifecycle_operation(self):
        async with self._lifecycle_lock:
            if self._recording:
                raise AgentError("E_RECORDING_ACTIVE", "Finish recording before changing the task lifecycle")
            self._lifecycle_transition = True
            try:
                yield
            finally:
                self._lifecycle_transition = False

    def _start_configured_session(self) -> dict:
        self._reload_session_config()
        # Construction is synchronous and remains inside the lifecycle lock.
        self._lifecycle_transition = False
        try:
            return self.runtime().get_task_state()
        except BaseException:
            self._close_runtime()
            self._runtime = None
            raise

    @staticmethod
    async def _finish_before_cancelling(operation):
        pending = asyncio.create_task(operation)
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(pending)
                break
            except asyncio.CancelledError:
                if pending.cancelled():
                    raise
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def start_session(self) -> dict:
        async with self._lifecycle_operation():
            if self._runtime is not None:
                if self._runtime.session.control_state != "agent_active":
                    raise AgentError(
                        "E_TASK_STOPPED",
                        "Use new_session to replace the stopped session",
                        session_id=self._runtime.session.session_id,
                    )
                return self._runtime.get_task_state()
            return self._start_configured_session()

    async def stop(self) -> dict:
        """Invalidate delivery promptly, independently of the execution lock."""
        async with self._lifecycle_operation():
            if self._runtime is None:
                return self.get_task_state()
            return await self._finish_before_cancelling(self._runtime.stop())

    async def _stop_and_drain_session(self):
        if self._runtime is not None:
            # Cancellation must still invalidate delivery and stop the listener.
            await self._finish_before_cancelling(self._runtime.stop())
            async with self._runtime._execution:
                pass
            self._close_runtime()

    async def new_session(self) -> dict:
        async with self._lifecycle_operation():
            await self._stop_and_drain_session()
            self._runtime = None
            return self._start_configured_session()

    async def _run_mirror_operation(self, function, config, *, clear_runtime=False) -> dict:
        async def complete():
            result = await asyncio.to_thread(
                function,
                config,
                self.config_path,
                self.config_path.parent / "artifacts" / "mirror",
                transport=self.driver_transport(config.driver),
            )
            # The mirror implementation saves the actual window binding itself.
            if clear_runtime:
                self._runtime = None
            self._reload_session_config()
            return result

        # Threads continue after cancellation; finish ownership/config changes
        # before releasing the lifecycle lock, including repeated cancellation.
        return await self._finish_before_cancelling(complete())

    async def start_mirror(self, mouse: str | None = None, keyboard: str | None = None) -> dict:
        async with self._lifecycle_operation():
            if self._runtime is not None:
                if self._runtime.session.control_state == "agent_active":
                    raise AgentError(
                        "E_SESSION_ACTIVE",
                        "Call stop before starting a mirror",
                        session_id=self._runtime.session.session_id,
                    )
                # stop may have returned while the previous action was unwinding.
                await self._stop_and_drain_session()
            config = load_config(self.config_path)
            selected = config.mirror.model_dump()
            if mouse is not None:
                selected["mouse_mode"] = mouse
            if keyboard is not None:
                selected["keyboard_mode"] = keyboard
            config = config.model_copy(update={"mirror": type(config.mirror).model_validate(selected)})
            return await self._run_mirror_operation(mirror.start_mirror, config, clear_runtime=True)

    async def stop_mirror(self) -> dict:
        async with self._lifecycle_operation():
            await self._stop_and_drain_session()
            return await self._run_mirror_operation(mirror.stop_mirror, load_config(self.config_path))
