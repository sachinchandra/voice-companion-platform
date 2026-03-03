"""
Pipecat voice pipeline for the companion platform.

Architecture:
    Telnyx WebSocket (mu-law 8kHz)
        ↓
    FastAPIWebsocketTransport / TwilioFrameSerializer
        ↓
    DeepgramSTTService (nova-2, streaming)
        ↓
    MinuteTrackingProcessor (custom — enforces plan limits)
        ↓
    LLMUserResponseAggregator
        ↓
    AnthropicLLMService (claude-sonnet-4-6)
        ↓
    LLMAssistantResponseAggregator + ConversationSaver
        ↓
    ElevenLabsTTSService (eleven_turbo_v2, ulaw_8000)
        ↓
    Telnyx WebSocket (audio out)
"""

import asyncio
import logging
import math
from datetime import datetime
from typing import Optional
from uuid import UUID

from fastapi import WebSocket
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.voice.personas import PersonaConfig

logger = logging.getLogger(__name__)

# ─── Pipecat imports ──────────────────────────────────────────────────────────
# These will fail at import if pipecat-ai is not installed — that's intentional.
try:
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.frames.frames import (
        EndFrame,
        Frame,
        LLMMessagesFrame,
        TextFrame,
        UserTranscriptionFrame,
    )
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineParams, PipelineTask
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
    from pipecat.processors.aggregators.llm_response import (
        LLMAssistantResponseAggregator,
        LLMUserResponseAggregator,
    )
    from pipecat.services.anthropic import AnthropicLLMService
    from pipecat.services.deepgram import DeepgramSTTService
    from pipecat.services.elevenlabs import ElevenLabsTTSService
    from pipecat.transports.network.fastapi_websocket import (
        FastAPIWebsocketParams,
        FastAPIWebsocketTransport,
    )
    from pipecat.audio.vad.vad_analyzer import VADParams
    from deepgram import LiveOptions

    # LLM context helpers
    from pipecat.processors.aggregators.openai_llm_context import OpenAILLMContext

    PIPECAT_AVAILABLE = True
except ImportError as e:
    logger.warning(f"Pipecat not fully available: {e}. Voice pipeline will not function.")
    PIPECAT_AVAILABLE = False


# ─── Minute Tracking Processor ───────────────────────────────────────────────


class MinuteTrackingProcessor(FrameProcessor):
    """
    Custom Pipecat processor that:
    1. Tracks wall-clock elapsed time since the call answered.
    2. On each user transcription, checks whether the caller has exhausted their plan.
    3. At `warn_at_remaining_seconds`: injects a system message telling the LLM
       to gently start wrapping up the conversation.
    4. At limit: injects a farewell TextFrame directly to TTS, then sends EndFrame.
    """

    FAREWELL_MESSAGE = (
        "I've so loved our chat today, but I'm afraid our time together is up for now. "
        "Please do call again — I'll be right here. Take good care of yourself. Goodbye!"
    )

    def __init__(
        self,
        *,
        minutes_remaining: Optional[int],  # None = unlimited
        warn_at_remaining_seconds: int = 120,
        db_session_factory,
        call_session_id: str,
        user_id: str,
    ):
        super().__init__()
        self._minutes_remaining = minutes_remaining
        self._warn_at = warn_at_remaining_seconds
        self._db_session_factory = db_session_factory
        self._call_session_id = call_session_id
        self._user_id = user_id

        self._call_start: datetime = datetime.utcnow()
        self._warned = False
        self._limit_reached = False

    def _elapsed_seconds(self) -> float:
        return (datetime.utcnow() - self._call_start).total_seconds()

    def _remaining_seconds(self) -> Optional[float]:
        if self._minutes_remaining is None:
            return None  # unlimited
        total_allowed = self._minutes_remaining * 60
        return max(0.0, total_allowed - self._elapsed_seconds())

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if not isinstance(frame, UserTranscriptionFrame):
            await self.push_frame(frame, direction)
            return

        remaining = self._remaining_seconds()

        if remaining is not None and remaining <= 0 and not self._limit_reached:
            self._limit_reached = True
            logger.info(f"Minute limit reached for call {self._call_session_id}")
            # Push farewell text directly to TTS pipeline
            await self.push_frame(TextFrame(self.FAREWELL_MESSAGE))
            await asyncio.sleep(0.1)  # let TTS start processing
            await self.push_frame(EndFrame())
            return  # swallow the transcription frame

        if (
            remaining is not None
            and remaining <= self._warn_at
            and not self._warned
        ):
            self._warned = True
            logger.info(f"Approaching minute limit for call {self._call_session_id} ({remaining:.0f}s left)")
            # Inject system guidance into the conversation to wind down
            await self.push_frame(
                LLMMessagesFrame(
                    [
                        {
                            "role": "system",
                            "content": (
                                f"[INTERNAL NOTE — do not mention this directly] "
                                f"You have about {int(remaining // 60)} minutes left "
                                f"in this call. Begin naturally steering the conversation "
                                f"toward a warm closing over the next few exchanges."
                            ),
                        }
                    ]
                )
            )

        await self.push_frame(frame, direction)


# ─── Conversation Saver ───────────────────────────────────────────────────────


class ConversationSaver(FrameProcessor):
    """
    Observes the pipeline and saves user + assistant turns to the DB.
    Runs fire-and-forget to avoid blocking the audio pipeline.
    """

    def __init__(self, db_session_factory, call_session_id: str):
        super().__init__()
        self._db_session_factory = db_session_factory
        self._call_session_id = call_session_id
        self._pending: list[dict] = []
        self._flush_task: Optional[asyncio.Task] = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        if isinstance(frame, UserTranscriptionFrame) and frame.text.strip():
            self._pending.append({"role": "user", "content": frame.text.strip()})
            self._schedule_flush()
        elif isinstance(frame, TextFrame) and direction == FrameDirection.DOWNSTREAM:
            # This captures TTS text from the LLM
            if frame.text.strip():
                self._pending.append({"role": "assistant", "content": frame.text.strip()})
                self._schedule_flush()

        await self.push_frame(frame, direction)

    def _schedule_flush(self) -> None:
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = asyncio.create_task(self._flush())

    async def _flush(self) -> None:
        await asyncio.sleep(0.5)  # small batch window
        if not self._pending:
            return

        messages = self._pending[:]
        self._pending.clear()

        try:
            from app.models import ConversationMessage

            async with self._db_session_factory() as db:
                for msg in messages:
                    db.add(
                        ConversationMessage(
                            call_session_id=self._call_session_id,
                            role=msg["role"],
                            content=msg["content"],
                        )
                    )
                await db.commit()
        except Exception as exc:
            logger.error(f"ConversationSaver flush error: {exc}")


# ─── Pipeline Builder ─────────────────────────────────────────────────────────


async def build_and_run_pipeline(
    websocket: WebSocket,
    persona: PersonaConfig,
    user_id: str,
    call_session_id: str,
    minutes_remaining: Optional[int],
    db_session_factory,
) -> str:
    """
    Build the Pipecat pipeline and run it until the call ends.

    Returns an end_reason string: 'completed' | 'minute_limit' | 'inactivity' | 'error'
    """
    if not PIPECAT_AVAILABLE:
        raise RuntimeError("Pipecat is not installed. Run: pip install pipecat-ai[...]")

    end_reason = "completed"

    try:
        # ── Transport ──────────────────────────────────────────────────────
        # FastAPIWebsocketTransport accepts the already-upgraded WebSocket.
        # Telnyx uses the same mu-law 8kHz WebSocket format as Twilio.
        transport = FastAPIWebsocketTransport(
            websocket=websocket,
            params=FastAPIWebsocketParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                add_wav_header=False,
                vad_enabled=True,
                vad_analyzer=SileroVADAnalyzer(
                    params=VADParams(
                        stop_secs=persona.vad_config.get("stop_secs", 0.6),
                    )
                ),
                vad_audio_passthrough=True,
                serializer="twilio",  # Telnyx uses same wire format
            ),
        )

        # ── STT ────────────────────────────────────────────────────────────
        stt = DeepgramSTTService(
            api_key=settings.deepgram_api_key,
            live_options=LiveOptions(
                model="nova-2",
                language="en-US",
                smart_format=True,
                interim_results=True,
                utterance_end_ms=str(persona.utterance_end_ms),
                vad_events=True,
                endpointing=persona.endpointing_ms,
            ),
        )

        # ── LLM ────────────────────────────────────────────────────────────
        llm = AnthropicLLMService(
            api_key=settings.anthropic_api_key,
            model="claude-sonnet-4-6",
            max_tokens=300,
        )

        # ── TTS ────────────────────────────────────────────────────────────
        voice_cfg = persona.voice_settings
        tts = ElevenLabsTTSService(
            api_key=settings.elevenlabs_api_key,
            voice_id=persona.voice_id,
            model="eleven_turbo_v2",
            stability=voice_cfg.get("stability", 0.6),
            similarity_boost=voice_cfg.get("similarity_boost", 0.8),
            style=voice_cfg.get("style", 0.0),
            use_speaker_boost=voice_cfg.get("use_speaker_boost", True),
            optimize_streaming_latency=voice_cfg.get("optimize_streaming_latency", 4),
            output_format=voice_cfg.get("output_format", "ulaw_8000"),
        )

        # ── Custom processors ──────────────────────────────────────────────
        minute_tracker = MinuteTrackingProcessor(
            minutes_remaining=minutes_remaining,
            warn_at_remaining_seconds=settings.inactivity_timeout_seconds,
            db_session_factory=db_session_factory,
            call_session_id=call_session_id,
            user_id=user_id,
        )

        convo_saver = ConversationSaver(
            db_session_factory=db_session_factory,
            call_session_id=call_session_id,
        )

        # ── LLM Context ────────────────────────────────────────────────────
        context = OpenAILLMContext(
            messages=[
                {"role": "user", "content": "__greeting__"},
            ],
            system=persona.system_prompt,
        )
        context_aggregator = llm.create_context_aggregator(context)

        # ── Pipeline assembly ──────────────────────────────────────────────
        pipeline = Pipeline(
            [
                transport.input(),          # Telnyx WebSocket → audio frames
                stt,                         # audio → transcription frames
                minute_tracker,              # enforce time limits
                convo_saver,                 # save transcriptions to DB
                context_aggregator.user(),   # aggregate user turns for LLM
                llm,                         # generate response
                tts,                         # text → audio
                transport.output(),          # audio → Telnyx WebSocket
                context_aggregator.assistant(),  # save assistant turns to context
            ]
        )

        task = PipelineTask(
            pipeline,
            params=PipelineParams(
                allow_interruptions=True,
                enable_metrics=False,
                report_only_initial_ttfb=True,
            ),
        )

        # ── Register pipeline task with call manager ───────────────────────
        from app.voice.call_manager import call_manager
        await call_manager.set_pipeline_task(call_session_id, task)

        # ── Inject greeting ────────────────────────────────────────────────
        # Queue the greeting as the first assistant message so the persona
        # speaks first without waiting for user input.
        await task.queue_frames(
            [
                LLMMessagesFrame(
                    [{"role": "assistant", "content": persona.greeting_message}]
                )
            ]
        )

        # ── Run ────────────────────────────────────────────────────────────
        runner = PipelineRunner(handle_sigint=False)
        await runner.run(task)

    except asyncio.CancelledError:
        end_reason = "cancelled"
    except Exception as exc:
        logger.error(f"Pipeline error for call {call_session_id}: {exc}", exc_info=True)
        end_reason = "error"

    return end_reason
