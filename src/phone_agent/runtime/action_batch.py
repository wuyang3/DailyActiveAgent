"""Bounded serial actions through the existing Runtime pipeline."""

from __future__ import annotations

import asyncio
from uuid import uuid4

from phone_agent.common.errors import AgentError
from phone_agent.common.models import ActionBatchRequest, ActionRequest
from phone_agent.common.timing import TimingRecorder, timed
from phone_agent.runtime.verification import is_specific_postcondition


class ActionBatchMixin:
    async def act_batch(self, actions: list[dict | ActionRequest]) -> dict:
        """Validate the whole segment, then hold the execution lock until it ends.

        Counts include every attempted pipeline call; stopped_index is zero based.
        External cancellation stops the session, archives progress and propagates.
        """
        batch = ActionBatchRequest.model_validate({"actions": actions})
        for index, request in enumerate(batch.actions):
            try:
                self._precheck_trial_action(request)
                self._precheck_knowledge_target(request)
            except AgentError as exc:
                raise AgentError(exc.code, str(exc), **{**exc.details, "index": index}) from exc
            if index < len(batch.actions) - 1 and not is_specific_postcondition(request.expected_change):
                raise AgentError(
                    "E_INVALID_PARAMS",
                    "Intermediate batch actions require a specific postcondition",
                    index=index,
                )
            if index and (
                request.origin is not None
                or request.target.coordinates is not None
                or request.target.index is not None
            ):
                raise AgentError(
                    "E_INVALID_PARAMS",
                    "Split the batch at this step and let the Agent obtain a new observation before "
                    "using coordinates, origin or index",
                    index=index,
                )

        session, generation = self.session, self.session.generation
        requests = [
            request.model_copy(
                deep=True,
                update={
                    "session_id": request.session_id or session.session_id,
                    "session_generation": generation
                    if request.session_generation is None
                    else request.session_generation,
                },
            )
            for request in batch.actions
        ]
        response = {
            "batch_id": "batch_" + uuid4().hex,
            "status": "success",
            "stopped_index": None,
            "results": [],
        }
        results = response["results"]
        acquired = False
        active = None
        index = 0
        prior_action_count = 0
        timings = TimingRecorder()
        try:
            with timings.activate(), timed("runtime.queue_wait"):
                await self._execution.acquire()
            acquired = True
            for index, request in enumerate(requests):
                if session is not self.session or generation != session.generation:
                    response.update(
                        status="cancelled" if session.control_state != "agent_active" else "stale",
                        stopped_index=index,
                        error="E_STALE_GENERATION",
                    )
                    break
                if index:
                    timings = TimingRecorder()
                prior_action_count = len(session.actions)
                active = asyncio.create_task(self._batch_action(request, timings))
                result = await asyncio.shield(active)
                results.append(result)
                active = None
                if result["status"] != "success":
                    response.update(status=result["status"], stopped_index=index)
                    break
                if (
                    session is not self.session
                    or generation != session.generation
                    or session.control_state != "agent_active"
                ):
                    response.update(
                        status="cancelled" if session.control_state != "agent_active" else "stale",
                        stopped_index=min(index + 1, len(requests) - 1),
                        error="E_STALE_GENERATION",
                    )
                    break
        except asyncio.CancelledError:
            response.update(status="cancelled", stopped_index=index)

            # Shielding the step lets us stop immediately, before its finally
            # block can await cleanup. Cancelling the step releases _dispatch;
            # stop invalidates a worker still awaiting its final input guard.
            async def cancel():
                stopping = asyncio.create_task(self.stop())
                if active is not None:
                    active.cancel()
                await stopping
                if active is not None:
                    await asyncio.gather(active, return_exceptions=True)
                    if not active.cancelled() and active.exception() is None:
                        results.append(active.result())
                    else:
                        results.extend(
                            record["result"] for record in list(session.actions.values())[prior_action_count:]
                        )

            cleanup = asyncio.create_task(cancel())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
            raise
        finally:
            if acquired:
                self._execution.release()
            response["counts"] = {
                "requested": len(requests),
                "executed": len(results),
                "succeeded": sum(result["status"] == "success" for result in results),
            }
            response["observations"] = dict(results[-1].get("observations", {})) if results else {}
            record = session.actions.get(results[-1]["action_id"], {}) if results else {}
            observation = next(
                (
                    session.observations[observation_id]
                    for observation_id in (
                        response["observations"].get("after"),
                        (record.get("preflight") or {}).get("observation_id"),
                        response["observations"].get("before"),
                    )
                    if observation_id in session.observations
                ),
                None,
            )
            if observation is not None and observation.diagnostics.get("origin_eligible") is not False:
                response["origin"] = {
                    "observation_id": observation.observation_id,
                    "device_generation": observation.device_generation,
                    "action_type": "tap",
                }
            response.update(
                {key: value for key, value in self.get_task_state().items() if key not in response}
            )
            try:
                response["evidence_ref"] = self.store.write_evidence(
                    session.session_id,
                    "action_batch",
                    {
                        "batch_id": response["batch_id"],
                        "session_id": session.session_id,
                        "session_generation": generation,
                        "actions": [request.model_dump(mode="json") for request in requests],
                        "action_ids": [result["action_id"] for result in results],
                        "result": response,
                    },
                )
            except Exception as exc:
                response["evidence_error"] = str(exc)
        return response

    async def _batch_action(self, request: ActionRequest, timings: TimingRecorder) -> dict:
        with timings.activate():
            return await self._act_locked(request, timings)
