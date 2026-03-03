"""
Telnyx webhook router.

POST /webhooks/telnyx/call  — All Telnyx Call Control events
WS   /webhooks/telnyx/media/{call_control_id}  — Audio media stream
"""

import asyncio
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal, get_db
from app.models import CallSession, PhoneNumberMapping
from app.services import subscription_service, telnyx_service
from app.voice.call_manager import call_manager
from app.voice.personas import persona_cache
from app.voice.pipeline import build_and_run_pipeline

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# asyncio Events keyed by call_control_id — used to signal when call is answered
# so the WebSocket handler can safely proceed
_call_answered_events: dict[str, asyncio.Event] = {}


# ─── Telnyx Call Control Webhook ──────────────────────────────────────────────


@router.post("/telnyx/call")
async def telnyx_call_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Single endpoint for all Telnyx Call Control events.
    Must return 200 quickly — Telnyx retries on timeout.
    """
    # Verify signature
    if settings.is_production:
        body = await request.body()
        sig = request.headers.get("telnyx-signature-ed25519", "")
        ts = request.headers.get("telnyx-timestamp", "")
        if not telnyx_service.verify_webhook_signature(body, sig, ts):
            raise HTTPException(status_code=403, detail="Invalid signature")

    payload = await request.json()
    data = payload.get("data", {})
    event_type = data.get("event_type", "")
    call_payload = data.get("payload", {})

    logger.debug(f"Telnyx event: {event_type}")

    if event_type == "call.initiated":
        asyncio.create_task(_handle_call_initiated(call_payload, db))
    elif event_type == "call.answered":
        asyncio.create_task(_handle_call_answered(call_payload))
    elif event_type == "call.hangup":
        asyncio.create_task(_handle_call_hangup(call_payload))
    elif event_type in ("call.speak.ended", "streaming.started", "streaming.stopped"):
        pass  # informational — no action needed
    else:
        logger.debug(f"Unhandled Telnyx event type: {event_type}")

    return {"status": "ok"}


async def _handle_call_initiated(payload: dict, db: AsyncSession) -> None:
    """
    Incoming call — decide whether to answer and create call_session record.
    """
    call_control_id = payload.get("call_control_id", "")
    caller_number = payload.get("from", "")
    dialed_number = payload.get("to", "")

    if not call_control_id or not caller_number:
        logger.error("call.initiated missing required fields")
        return

    # Look up which persona owns this dialed number
    async with AsyncSessionLocal() as fresh_db:
        result = await fresh_db.execute(
            select(PhoneNumberMapping).where(
                PhoneNumberMapping.phone_number == dialed_number,
                PhoneNumberMapping.is_active == True,  # noqa: E712
            )
        )
        mapping = result.scalar_one_or_none()

    persona = None
    if mapping and mapping.persona_id:
        # Find persona in cache by matching its DB id
        for p in persona_cache.all_active():
            if p.id == str(mapping.persona_id):
                persona = p
                break

    # Fall back to persona matching the dialed number directly
    if persona is None:
        persona = persona_cache.get_by_phone(dialed_number)

    # Default to Morgan if no mapping found
    if persona is None:
        persona = persona_cache.get("morgan")

    if persona is None:
        logger.error(f"No persona available for call to {dialed_number} — cannot answer")
        return

    # Get or create user
    async with AsyncSessionLocal() as fresh_db:
        user = await subscription_service.get_or_create_user(caller_number, fresh_db)
        access = await subscription_service.check_call_access(user, fresh_db)

    if not access.allowed:
        # Answer, speak denial, then hang up
        logger.info(f"Denying call from {caller_number}: {access.reason}")
        await telnyx_service.answer_call(call_control_id)
        await asyncio.sleep(0.5)
        if access.deny_message:
            await telnyx_service.speak_text(call_control_id, access.deny_message)
            await asyncio.sleep(5)  # let message play
        await telnyx_service.hangup_call(call_control_id)
        return

    # Create call session record
    async with AsyncSessionLocal() as fresh_db:
        session = CallSession(
            telnyx_call_control_id=call_control_id,
            telnyx_call_leg_id=payload.get("call_leg_id"),
            user_id=user.id,
            persona_id=None,  # will be set below
            dialed_number=dialed_number,
            caller_number=caller_number,
        )
        # Look up persona DB ID
        from app.models import Persona
        p_result = await fresh_db.execute(
            select(Persona).where(Persona.slug == persona.slug)
        )
        persona_db = p_result.scalar_one_or_none()
        if persona_db:
            session.persona_id = persona_db.id

        fresh_db.add(session)
        await fresh_db.commit()

    # Answer the call
    await telnyx_service.answer_call(call_control_id)

    # Store access info for use in media WebSocket handler
    _pending_calls[call_control_id] = {
        "user_id": str(user.id),
        "persona_slug": persona.slug,
        "call_session_id": str(session.id),
        "minutes_remaining": access.minutes_remaining,
    }

    # Prepare synchronization event
    _call_answered_events[call_control_id] = asyncio.Event()


# Temporary in-memory store for call metadata between events
_pending_calls: dict[str, dict] = {}


async def _handle_call_answered(payload: dict) -> None:
    """Call has been answered — start the media stream."""
    call_control_id = payload.get("call_control_id", "")
    if not call_control_id:
        return

    # Update answered_at in DB
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(CallSession).where(CallSession.telnyx_call_control_id == call_control_id)
        )
        session = result.scalar_one_or_none()
        if session:
            session.answered_at = datetime.now(timezone.utc)
            await db.commit()

    # Build WebSocket URL and start the media stream
    ws_url = f"{settings.websocket_base_url}/webhooks/telnyx/media/{call_control_id}"
    await telnyx_service.start_media_stream(call_control_id, ws_url)

    # Signal the WebSocket handler (if already waiting)
    event = _call_answered_events.get(call_control_id)
    if event:
        event.set()


async def _handle_call_hangup(payload: dict) -> None:
    """Call ended — stop pipeline, record billing."""
    call_control_id = payload.get("call_control_id", "")
    if not call_control_id:
        return

    # Stop pipeline if still running
    await call_manager.stop_call(call_control_id)

    # Finalize call session
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(CallSession).where(CallSession.telnyx_call_control_id == call_control_id)
        )
        session = result.scalar_one_or_none()

        if session and session.answered_at and not session.ended_at:
            ended_at = datetime.now(timezone.utc)
            session.ended_at = ended_at
            duration_seconds = int((ended_at - session.answered_at).total_seconds())
            session.duration_seconds = duration_seconds
            minutes_billed = subscription_service.compute_minutes_billed(duration_seconds)
            session.minutes_billed = minutes_billed
            session.end_reason = payload.get("hangup_cause", "hangup")
            await db.commit()

            # Deduct minutes
            if session.user_id:
                await subscription_service.deduct_minutes(session.user_id, minutes_billed, db)

            logger.info(
                f"Call {call_control_id} ended: {duration_seconds}s, {minutes_billed} min billed"
            )

    # Clean up pending data
    _pending_calls.pop(call_control_id, None)
    _call_answered_events.pop(call_control_id, None)


# ─── Media WebSocket ──────────────────────────────────────────────────────────


@router.websocket("/telnyx/media/{call_control_id}")
async def telnyx_media_websocket(websocket: WebSocket, call_control_id: str) -> None:
    """
    Telnyx connects here to stream audio.
    We hand the WebSocket to the Pipecat pipeline.
    """
    await websocket.accept()

    # Wait briefly for call metadata to be populated (race with call.initiated handling)
    for _ in range(20):  # up to 2 seconds
        if call_control_id in _pending_calls:
            break
        await asyncio.sleep(0.1)

    call_data = _pending_calls.get(call_control_id)
    if not call_data:
        logger.warning(f"No call data found for {call_control_id} — closing WebSocket")
        await websocket.close()
        return

    persona_slug = call_data["persona_slug"]
    user_id = call_data["user_id"]
    call_session_id = call_data["call_session_id"]
    minutes_remaining = call_data["minutes_remaining"]

    persona = persona_cache.get(persona_slug)
    if not persona:
        logger.error(f"Persona '{persona_slug}' not in cache for call {call_control_id}")
        await websocket.close()
        return

    # Register the call
    await call_manager.register(
        call_control_id=call_control_id,
        call_session_id=call_session_id,
        user_id=user_id,
        persona_slug=persona_slug,
    )

    try:
        end_reason = await build_and_run_pipeline(
            websocket=websocket,
            persona=persona,
            user_id=user_id,
            call_session_id=call_session_id,
            minutes_remaining=minutes_remaining,
            db_session_factory=AsyncSessionLocal,
        )
        logger.info(f"Pipeline ended for {call_control_id}: {end_reason}")

        if end_reason == "minute_limit":
            # Pipeline sent farewell — now hang up
            await asyncio.sleep(1.0)
            await telnyx_service.hangup_call(call_control_id)

    except WebSocketDisconnect:
        logger.info(f"WebSocket disconnected for {call_control_id}")
    except Exception as exc:
        logger.error(f"Pipeline error for {call_control_id}: {exc}", exc_info=True)
    finally:
        await call_manager.unregister(call_control_id)
        try:
            await websocket.close()
        except Exception:
            pass
