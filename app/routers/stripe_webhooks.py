"""
Stripe webhook router.

POST /webhooks/stripe — All Stripe subscription lifecycle events.
IMPORTANT: Must read raw request body for signature verification.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.services import stripe_service, subscription_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["stripe"])


@router.post("/stripe")
async def stripe_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Handle Stripe webhook events.
    Raw body must be read before parsing — required for signature verification.
    """
    payload = await request.body()  # raw bytes — do NOT parse as JSON first
    sig_header = request.headers.get("stripe-signature", "")

    event = stripe_service.verify_webhook(payload, sig_header)
    if event is None:
        raise HTTPException(status_code=400, detail="Invalid Stripe signature")

    event_id = event["id"]
    event_type = event["type"]
    event_data = event["data"]

    # Idempotency: skip if already processed
    if await subscription_service.is_stripe_event_processed(event_id, db):
        logger.debug(f"Stripe event {event_id} already processed — skipping")
        return {"status": "already_processed"}

    # Route to handler
    try:
        if event_type == "checkout.session.completed":
            await subscription_service.handle_checkout_completed(event_data, db)

        elif event_type == "customer.subscription.updated":
            await subscription_service.handle_subscription_updated(event_data, db)

        elif event_type == "customer.subscription.deleted":
            await subscription_service.handle_subscription_deleted(event_data, db)

        elif event_type == "invoice.paid":
            await subscription_service.handle_invoice_paid(event_data, db)

        elif event_type == "invoice.payment_failed":
            await subscription_service.handle_payment_failed(event_data, db)

        else:
            logger.debug(f"Unhandled Stripe event type: {event_type}")

    except Exception as exc:
        logger.error(f"Error processing Stripe event {event_id} ({event_type}): {exc}", exc_info=True)
        # Don't return error to Stripe — record the event and investigate manually
        # Returning 500 causes Stripe to retry, which we don't want for bugs

    # Record event for audit trail
    await subscription_service.record_stripe_event(
        stripe_event_id=event_id,
        event_type=event_type,
        payload=dict(event_data),
        user_id=None,  # looked up per event type
        db=db,
    )

    return {"status": "ok"}
