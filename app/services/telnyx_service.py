"""
Telnyx Call Control API service.

Handles:
- Answering incoming calls
- Starting/stopping media streams
- Hanging up calls
- Webhook signature verification (ed25519)
"""

import base64
import logging
from typing import Optional

import httpx
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from app.config import settings

logger = logging.getLogger(__name__)

TELNYX_API_BASE = "https://api.telnyx.com/v2"

# Shared async client — created lazily
_client: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            base_url=TELNYX_API_BASE,
            headers={
                "Authorization": f"Bearer {settings.telnyx_api_key}",
                "Content-Type": "application/json",
            },
            timeout=10.0,
        )
    return _client


async def close_client() -> None:
    global _client
    if _client and not _client.is_closed:
        await _client.aclose()


# ─── Webhook Signature Verification ──────────────────────────────────────────


def verify_webhook_signature(
    payload: bytes,
    signature: str,
    timestamp: str,
) -> bool:
    """
    Telnyx uses ed25519 signatures.
    The signed message is: {timestamp}|{payload_bytes}
    Public key comes from Telnyx portal → API Keys → Public Key.
    """
    if not settings.telnyx_public_key:
        logger.warning("TELNYX_PUBLIC_KEY not set — skipping signature verification")
        return True  # allow in dev if key not configured

    try:
        message = timestamp.encode() + b"|" + payload
        key_bytes = base64.b64decode(settings.telnyx_public_key)
        verify_key = VerifyKey(key_bytes)
        sig_bytes = base64.b64decode(signature)
        verify_key.verify(message, sig_bytes)
        return True
    except BadSignatureError:
        logger.warning("Invalid Telnyx webhook signature")
        return False
    except Exception as exc:
        logger.error(f"Signature verification error: {exc}")
        return False


# ─── Call Control API ─────────────────────────────────────────────────────────


async def answer_call(call_control_id: str) -> bool:
    """Answer an incoming call."""
    client = _get_client()
    try:
        resp = await client.post(
            f"/calls/{call_control_id}/actions/answer",
            json={},
        )
        resp.raise_for_status()
        logger.info(f"Answered call {call_control_id}")
        return True
    except httpx.HTTPStatusError as exc:
        logger.error(f"Failed to answer call {call_control_id}: {exc.response.text}")
        return False
    except Exception as exc:
        logger.error(f"answer_call error: {exc}")
        return False


async def start_media_stream(call_control_id: str, stream_url: str) -> bool:
    """
    Start streaming audio to/from our WebSocket endpoint.
    Telnyx will connect to stream_url with mu-law 8kHz audio.
    """
    client = _get_client()
    try:
        resp = await client.post(
            f"/calls/{call_control_id}/actions/streaming_start",
            json={
                "stream_url": stream_url,
                "stream_track": "both_tracks",  # send and receive audio
                "codec": "PCMU",  # mu-law 8kHz
                "stream_bidirectional_mode": "mp3",  # playback format (Telnyx requirement)
            },
        )
        resp.raise_for_status()
        logger.info(f"Started media stream for call {call_control_id} → {stream_url}")
        return True
    except httpx.HTTPStatusError as exc:
        logger.error(f"Failed to start stream for {call_control_id}: {exc.response.text}")
        return False
    except Exception as exc:
        logger.error(f"start_media_stream error: {exc}")
        return False


async def stop_media_stream(call_control_id: str) -> bool:
    """Stop the media stream (leaves call active)."""
    client = _get_client()
    try:
        resp = await client.post(
            f"/calls/{call_control_id}/actions/streaming_stop",
            json={},
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.error(f"stop_media_stream error for {call_control_id}: {exc}")
        return False


async def hangup_call(call_control_id: str) -> bool:
    """Hang up a call."""
    client = _get_client()
    try:
        resp = await client.post(
            f"/calls/{call_control_id}/actions/hangup",
            json={},
        )
        resp.raise_for_status()
        logger.info(f"Hung up call {call_control_id}")
        return True
    except httpx.HTTPStatusError as exc:
        # 422 may mean call already ended — not an error
        if exc.response.status_code == 422:
            logger.debug(f"Call {call_control_id} already ended")
            return True
        logger.error(f"Failed to hang up {call_control_id}: {exc.response.text}")
        return False
    except Exception as exc:
        logger.error(f"hangup_call error: {exc}")
        return False


async def play_audio_url(call_control_id: str, audio_url: str) -> bool:
    """Play an audio file to the caller (used for access-denied messages)."""
    client = _get_client()
    try:
        resp = await client.post(
            f"/calls/{call_control_id}/actions/playback_start",
            json={"audio_url": audio_url},
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.error(f"play_audio_url error for {call_control_id}: {exc}")
        return False


async def speak_text(call_control_id: str, text: str, voice: str = "Polly.Joanna") -> bool:
    """
    Use Telnyx's built-in TTS to speak a message (for access-denied / limit-reached).
    This does NOT require a media stream — it works on any answered call.
    """
    client = _get_client()
    try:
        resp = await client.post(
            f"/calls/{call_control_id}/actions/speak",
            json={
                "payload": text,
                "payload_type": "text",
                "voice": voice,
                "language": "en-US",
            },
        )
        resp.raise_for_status()
        logger.info(f"Speaking text on call {call_control_id}: '{text[:60]}...'")
        return True
    except Exception as exc:
        logger.error(f"speak_text error for {call_control_id}: {exc}")
        return False
