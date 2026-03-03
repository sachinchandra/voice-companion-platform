"""
Subscription and access control service.

Handles:
- User creation / lookup
- Subscription status checks
- Minute enforcement
- Stripe event processing (subscription lifecycle)
"""

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import PLAN_CONFIG
from app.models import Subscription, SubscriptionEvent, User

logger = logging.getLogger(__name__)


# ─── Data classes ─────────────────────────────────────────────────────────────


@dataclass
class CallAccessResult:
    allowed: bool
    reason: Optional[str] = None          # 'ok' | 'blocked' | 'minutes_exhausted' | 'subscription_inactive'
    minutes_remaining: Optional[int] = None  # None = unlimited; 0 = exhausted
    plan_type: str = "free"
    deny_message: Optional[str] = None    # spoken message if denied


# ─── User management ──────────────────────────────────────────────────────────


async def get_or_create_user(phone_number: str, db: AsyncSession) -> User:
    """Find user by phone number or create a new free-tier user."""
    result = await db.execute(select(User).where(User.phone_number == phone_number))
    user = result.scalar_one_or_none()

    if user is None:
        user = User(phone_number=phone_number)
        db.add(user)
        await db.flush()  # get the ID

        # Create free subscription
        now = datetime.now(timezone.utc)
        sub = Subscription(
            user_id=user.id,
            plan_type="free",
            status="active",
            minutes_used_this_period=0,
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
        )
        db.add(sub)
        await db.commit()
        await db.refresh(user)
        logger.info(f"Created new user: {phone_number}")

    return user


async def get_subscription(user_id: UUID, db: AsyncSession) -> Optional[Subscription]:
    result = await db.execute(
        select(Subscription).where(Subscription.user_id == user_id)
    )
    return result.scalar_one_or_none()


# ─── Access control ───────────────────────────────────────────────────────────


async def check_call_access(user: User, db: AsyncSession) -> CallAccessResult:
    """
    Determine whether a user is allowed to place a call right now.
    Checks: blocked status, subscription status, minute balance.
    """
    if user.is_blocked:
        return CallAccessResult(
            allowed=False,
            reason="blocked",
            deny_message="This number has been restricted. Please contact support.",
        )

    sub = await get_subscription(user.id, db)
    if sub is None:
        # Shouldn't happen — create a free subscription on the fly
        logger.warning(f"No subscription found for user {user.id} — creating free tier")
        sub = Subscription(
            user_id=user.id,
            plan_type="free",
            status="active",
            minutes_used_this_period=0,
            current_period_start=datetime.now(timezone.utc),
            current_period_end=datetime.now(timezone.utc) + timedelta(days=30),
        )
        db.add(sub)
        await db.commit()

    # Check subscription is active (past_due gets a grace period)
    if sub.status in ("canceled", "incomplete"):
        return CallAccessResult(
            allowed=False,
            reason="subscription_inactive",
            deny_message=(
                "Your subscription is no longer active. "
                "Please visit our website to resubscribe. Goodbye!"
            ),
        )

    plan = PLAN_CONFIG[sub.plan_type]
    minutes_limit = plan["minutes_per_month"]

    # Unlimited plan
    if minutes_limit is None:
        return CallAccessResult(
            allowed=True,
            reason="ok",
            minutes_remaining=None,
            plan_type=sub.plan_type,
        )

    # Check if period has reset (for free tier — no Stripe webhook)
    if sub.current_period_end and datetime.now(timezone.utc) > sub.current_period_end:
        await _reset_period(sub, db)

    remaining = minutes_limit - sub.minutes_used_this_period
    if remaining <= 0:
        return CallAccessResult(
            allowed=False,
            reason="minutes_exhausted",
            minutes_remaining=0,
            plan_type=sub.plan_type,
            deny_message=(
                f"You've used all {minutes_limit} free minutes for this month. "
                "Visit our website to upgrade your plan. Goodbye!"
                if sub.plan_type == "free"
                else (
                    f"You've used all {minutes_limit} minutes for this billing period. "
                    "Please call back next month or upgrade to Unlimited. Goodbye!"
                )
            ),
        )

    return CallAccessResult(
        allowed=True,
        reason="ok",
        minutes_remaining=remaining,
        plan_type=sub.plan_type,
    )


async def _reset_period(sub: Subscription, db: AsyncSession) -> None:
    """Reset minute counter for a new period (used for free tier)."""
    now = datetime.now(timezone.utc)
    sub.minutes_used_this_period = 0
    sub.current_period_start = now
    sub.current_period_end = now + timedelta(days=30)
    await db.commit()
    logger.info(f"Reset minute counter for subscription {sub.id}")


# ─── Minute deduction ─────────────────────────────────────────────────────────


async def deduct_minutes(user_id: UUID, minutes: int, db: AsyncSession) -> None:
    """Atomically increment minutes_used_this_period."""
    if minutes <= 0:
        return

    await db.execute(
        update(Subscription)
        .where(Subscription.user_id == user_id)
        .values(minutes_used_this_period=Subscription.minutes_used_this_period + minutes)
    )
    await db.commit()
    logger.info(f"Deducted {minutes} minutes from user {user_id}")


def compute_minutes_billed(duration_seconds: int) -> int:
    """Round up to nearest minute (1 second = 1 minute billed minimum)."""
    return max(1, math.ceil(duration_seconds / 60))


# ─── Stripe event handlers ────────────────────────────────────────────────────


async def is_stripe_event_processed(stripe_event_id: str, db: AsyncSession) -> bool:
    """Idempotency check — prevent double-processing Stripe events."""
    result = await db.execute(
        select(SubscriptionEvent).where(SubscriptionEvent.stripe_event_id == stripe_event_id)
    )
    return result.scalar_one_or_none() is not None


async def record_stripe_event(
    stripe_event_id: str,
    event_type: str,
    payload: dict,
    user_id: Optional[UUID],
    db: AsyncSession,
) -> None:
    event = SubscriptionEvent(
        stripe_event_id=stripe_event_id,
        event_type=event_type,
        payload=payload,
        user_id=user_id,
    )
    db.add(event)
    await db.commit()


async def handle_checkout_completed(event_data: dict, db: AsyncSession) -> None:
    """
    checkout.session.completed — user completed a Stripe checkout.
    Upgrade their subscription plan.
    """
    session = event_data["object"]
    phone_number = session.get("metadata", {}).get("phone_number")
    plan = session.get("metadata", {}).get("plan")
    stripe_subscription_id = session.get("subscription")
    stripe_customer_id = session.get("customer")

    if not phone_number or not plan:
        logger.error("checkout.session.completed missing phone_number or plan in metadata")
        return

    result = await db.execute(select(User).where(User.phone_number == phone_number))
    user = result.scalar_one_or_none()
    if user is None:
        logger.error(f"No user found for phone {phone_number} in checkout.session.completed")
        return

    sub = await get_subscription(user.id, db)
    if sub is None:
        logger.error(f"No subscription found for user {user.id}")
        return

    sub.plan_type = plan
    sub.status = "active"
    sub.stripe_customer_id = stripe_customer_id
    sub.stripe_subscription_id = stripe_subscription_id
    sub.minutes_used_this_period = 0  # reset on upgrade

    await db.commit()
    logger.info(f"Upgraded user {phone_number} to plan '{plan}'")


async def handle_subscription_updated(event_data: dict, db: AsyncSession) -> None:
    """customer.subscription.updated — handle plan changes, renewals, cancellations."""
    stripe_sub = event_data["object"]
    stripe_sub_id = stripe_sub["id"]
    new_status = stripe_sub["status"]
    period_start = datetime.fromtimestamp(stripe_sub["current_period_start"], tz=timezone.utc)
    period_end = datetime.fromtimestamp(stripe_sub["current_period_end"], tz=timezone.utc)

    result = await db.execute(
        select(Subscription).where(Subscription.stripe_subscription_id == stripe_sub_id)
    )
    sub = result.scalar_one_or_none()
    if sub is None:
        logger.warning(f"No subscription found for stripe_subscription_id={stripe_sub_id}")
        return

    # Determine plan from price ID
    price_id = stripe_sub["items"]["data"][0]["price"]["id"] if stripe_sub["items"]["data"] else None
    new_plan = sub.plan_type  # keep existing if price not recognized
    from app.config import PLAN_CONFIG
    for plan_key, plan_cfg in PLAN_CONFIG.items():
        if plan_cfg.get("stripe_price_id") and plan_cfg["stripe_price_id"] == price_id:
            new_plan = plan_key
            break

    sub.status = new_status
    sub.plan_type = new_plan
    sub.current_period_start = period_start
    sub.current_period_end = period_end

    await db.commit()
    logger.info(f"Updated subscription {stripe_sub_id}: status={new_status}, plan={new_plan}")


async def handle_subscription_deleted(event_data: dict, db: AsyncSession) -> None:
    """customer.subscription.deleted — downgrade to free tier."""
    stripe_sub = event_data["object"]
    stripe_sub_id = stripe_sub["id"]

    result = await db.execute(
        select(Subscription).where(Subscription.stripe_subscription_id == stripe_sub_id)
    )
    sub = result.scalar_one_or_none()
    if sub is None:
        return

    sub.plan_type = "free"
    sub.status = "active"
    sub.stripe_subscription_id = None
    sub.minutes_used_this_period = 0
    now = datetime.now(timezone.utc)
    sub.current_period_start = now
    sub.current_period_end = now + timedelta(days=30)

    await db.commit()
    logger.info(f"Subscription {stripe_sub_id} deleted — downgraded to free tier")


async def handle_invoice_paid(event_data: dict, db: AsyncSession) -> None:
    """invoice.paid — reset minute counter for new billing period."""
    invoice = event_data["object"]
    stripe_sub_id = invoice.get("subscription")
    if not stripe_sub_id:
        return

    result = await db.execute(
        select(Subscription).where(Subscription.stripe_subscription_id == stripe_sub_id)
    )
    sub = result.scalar_one_or_none()
    if sub is None:
        return

    sub.minutes_used_this_period = 0
    period_end_ts = invoice.get("period_end")
    if period_end_ts:
        sub.current_period_end = datetime.fromtimestamp(period_end_ts, tz=timezone.utc)

    await db.commit()
    logger.info(f"Reset minutes for subscription {stripe_sub_id} on invoice.paid")


async def handle_payment_failed(event_data: dict, db: AsyncSession) -> None:
    """invoice.payment_failed — mark subscription as past_due."""
    invoice = event_data["object"]
    stripe_sub_id = invoice.get("subscription")
    if not stripe_sub_id:
        return

    result = await db.execute(
        select(Subscription).where(Subscription.stripe_subscription_id == stripe_sub_id)
    )
    sub = result.scalar_one_or_none()
    if sub is None:
        return

    sub.status = "past_due"
    await db.commit()
    logger.warning(f"Payment failed for subscription {stripe_sub_id} — marked past_due")
