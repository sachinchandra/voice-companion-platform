"""
Stripe service — checkout sessions, subscriptions, webhook verification.
"""

import logging
from typing import Optional

import stripe

from app.config import settings

logger = logging.getLogger(__name__)

stripe.api_key = settings.stripe_secret_key


async def create_or_get_customer(phone_number: str, user_id: str) -> str:
    """
    Find existing Stripe customer by phone metadata or create a new one.
    Returns stripe customer ID.
    """
    # Search for existing customer by phone metadata
    customers = stripe.Customer.search(
        query=f'metadata["phone_number"]:"{phone_number}"',
        limit=1,
    )

    if customers.data:
        return customers.data[0].id

    # Create new customer
    customer = stripe.Customer.create(
        metadata={
            "phone_number": phone_number,
            "user_id": user_id,
        },
        description=f"Voice Companion subscriber {phone_number}",
    )
    return customer.id


async def create_checkout_session(
    customer_id: str,
    plan: str,
    phone_number: str,
    success_url: str,
    cancel_url: str,
) -> str:
    """
    Create a Stripe Checkout session for subscription upgrade.
    Returns the checkout URL.
    """
    from app.config import PLAN_CONFIG

    price_id = PLAN_CONFIG[plan]["stripe_price_id"]
    if not price_id:
        raise ValueError(f"No Stripe price ID configured for plan '{plan}'")

    session = stripe.checkout.Session.create(
        customer=customer_id,
        mode="subscription",
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=success_url,
        cancel_url=cancel_url,
        metadata={
            "phone_number": phone_number,
            "plan": plan,
        },
        subscription_data={
            "metadata": {
                "phone_number": phone_number,
                "plan": plan,
            }
        },
        allow_promotion_codes=True,
    )

    return session.url


async def cancel_subscription(stripe_subscription_id: str) -> bool:
    """Cancel a subscription at period end."""
    try:
        stripe.Subscription.modify(
            stripe_subscription_id,
            cancel_at_period_end=True,
        )
        return True
    except stripe.error.StripeError as exc:
        logger.error(f"Failed to cancel subscription {stripe_subscription_id}: {exc}")
        return False


async def get_subscription(stripe_subscription_id: str) -> Optional[dict]:
    """Retrieve subscription details from Stripe."""
    try:
        sub = stripe.Subscription.retrieve(stripe_subscription_id)
        return {
            "id": sub.id,
            "status": sub.status,
            "current_period_start": sub.current_period_start,
            "current_period_end": sub.current_period_end,
            "cancel_at_period_end": sub.cancel_at_period_end,
        }
    except stripe.error.StripeError as exc:
        logger.error(f"Failed to retrieve subscription {stripe_subscription_id}: {exc}")
        return None


def verify_webhook(payload: bytes, sig_header: str) -> Optional[stripe.Event]:
    """
    Verify Stripe webhook signature and return the event.
    Must receive the raw request body (not parsed JSON).
    Returns None if signature is invalid.
    """
    try:
        event = stripe.Webhook.construct_event(
            payload,
            sig_header,
            settings.stripe_webhook_secret,
        )
        return event
    except stripe.error.SignatureVerificationError as exc:
        logger.warning(f"Invalid Stripe webhook signature: {exc}")
        return None
    except Exception as exc:
        logger.error(f"Stripe webhook verification error: {exc}")
        return None
