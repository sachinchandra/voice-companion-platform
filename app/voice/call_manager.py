import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class ActiveCall:
    call_control_id: str
    call_session_id: str
    user_id: str
    persona_slug: str
    started_at: datetime = field(default_factory=datetime.utcnow)
    pipeline_task: Optional[object] = None  # PipelineTask — typed as object to avoid circular import
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)


class CallManager:
    """
    Thread-safe (asyncio-safe) registry of active in-progress calls.

    Stores a reference to each call's Pipecat PipelineTask so we can:
    - Stop a call gracefully from the hangup webhook
    - Count active calls for admin stats
    - Clean up on server shutdown
    """

    def __init__(self) -> None:
        self._calls: dict[str, ActiveCall] = {}
        self._lock = asyncio.Lock()

    async def register(
        self,
        call_control_id: str,
        call_session_id: str,
        user_id: str,
        persona_slug: str,
        pipeline_task=None,
    ) -> ActiveCall:
        async with self._lock:
            call = ActiveCall(
                call_control_id=call_control_id,
                call_session_id=call_session_id,
                user_id=user_id,
                persona_slug=persona_slug,
                pipeline_task=pipeline_task,
            )
            self._calls[call_control_id] = call
            logger.info(
                f"Registered call {call_control_id} | persona={persona_slug} | active={len(self._calls)}"
            )
            return call

    async def set_pipeline_task(self, call_control_id: str, task) -> None:
        async with self._lock:
            if call_control_id in self._calls:
                self._calls[call_control_id].pipeline_task = task

    async def stop_call(self, call_control_id: str) -> bool:
        """
        Gracefully stop a call's pipeline.
        Returns True if the call was found and stop was requested.
        """
        async with self._lock:
            call = self._calls.get(call_control_id)

        if call is None:
            logger.debug(f"stop_call: {call_control_id} not found (may have already ended)")
            return False

        call.stop_event.set()

        if call.pipeline_task is not None:
            try:
                await call.pipeline_task.cancel()
            except Exception as exc:
                logger.warning(f"Error cancelling pipeline for {call_control_id}: {exc}")

        return True

    async def unregister(self, call_control_id: str) -> Optional[ActiveCall]:
        async with self._lock:
            call = self._calls.pop(call_control_id, None)

        if call:
            logger.info(
                f"Unregistered call {call_control_id} | active={len(self._calls)}"
            )
        return call

    def get(self, call_control_id: str) -> Optional[ActiveCall]:
        return self._calls.get(call_control_id)

    def active_count(self) -> int:
        return len(self._calls)

    def active_calls(self) -> list[ActiveCall]:
        return list(self._calls.values())

    async def shutdown_all(self) -> None:
        """Called on server shutdown — gracefully stop all active pipelines."""
        logger.info(f"Shutting down {len(self._calls)} active calls")
        async with self._lock:
            call_ids = list(self._calls.keys())

        for call_id in call_ids:
            await self.stop_call(call_id)

        # Give pipelines a moment to wind down
        await asyncio.sleep(1.0)

        async with self._lock:
            self._calls.clear()


# Singleton
call_manager = CallManager()
