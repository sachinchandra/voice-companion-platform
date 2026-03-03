"""
Subscription management API.

GET  /api/subscriptions/plans
POST /api/subscriptions/checkout
GET  /api/subscriptions/status/{phone_number}
GET  /api/subscriptions/usage/{phone_number}
POST /api/subscriptions/cancel
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import PLAN_CONFIG, settings
from app.database import get_db
from app.models import Subscription, User
from app.services import stripe_service, subscription_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/subscriptions", tags=["subscriptions"])


# ─── Request / Response schemas ───────────────────────────────────────────────


class CheckoutRequest(BaseModel):
    phone_number: str
    plan: str  # 'basic' | 'unlimited'


class CheckoutResponse(BaseModel):
    checkout_url: str


class PlanInfo(BaseModel):
    key: str
    display_name: str
    price_cents: int
    price_display: str
    minutes_per_month: Optional[int]
    description: str


class SubscriptionStatus(BaseModel):
    phone_number: str
    plan_type: str
    status: str
    minutes_used: int
    minutes_limit: Optional[int]
    minutes_remaining: Optional[int]
    current_period_end: Optional[str]
    can_call: bool


class CancelRequest(BaseModel):
    phone_number: str


# ─── Routes ───────────────────────────────────────────────────────────────────


@router.get("/plans", response_model=list[PlanInfo])
async def get_plans():
    """List all available subscription plans."""
    plans = []
    for key, cfg in PLAN_CONFIG.items():
        price_cents = cfg["price_cents"]
        price_display = "Free" if price_cents == 0 else f"${price_cents / 100:.2f}/month"
        plans.append(
            PlanInfo(
                key=key,
                display_name=cfg["display_name"],
                price_cents=price_cents,
                price_display=price_display,
                minutes_per_month=cfg["minutes_per_month"],
                description=cfg["description"],
            )
        )
    return plans


@router.post("/checkout", response_model=CheckoutResponse)
async def create_checkout_session(
    body: CheckoutRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Create a Stripe Checkout session to upgrade subscription.
    Returns a URL the user visits to complete payment.
    """
    if body.plan not in PLAN_CONFIG:
        raise HTTPException(status_code=400, detail=f"Unknown plan: {body.plan}")
    if body.plan == "free":
        raise HTTPException(status_code=400, detail="Cannot check out to the free plan")

    # Get or create user
    user = await subscription_service.get_or_create_user(body.phone_number, db)

    # Get or create Stripe customer
    sub = await subscription_service.get_subscription(user.id, db)
    stripe_customer_id = sub.stripe_customer_id if sub else None

    if not stripe_customer_id:
        stripe_customer_id = await stripe_service.create_or_get_customer(
            phone_number=body.phone_number,
            user_id=str(user.id),
        )
        if sub:
            sub.stripe_customer_id = stripe_customer_id
            await db.commit()

    # Create checkout session
    base_url = f"https://{settings.public_host}"
    checkout_url = await stripe_service.create_checkout_session(
        customer_id=stripe_customer_id,
        plan=body.plan,
        phone_number=body.phone_number,
        success_url=f"{base_url}/subscription/success?phone={body.phone_number}",
        cancel_url=f"{base_url}/subscription/cancel",
    )

    return CheckoutResponse(checkout_url=checkout_url)


@router.get("/status/{phone_number}", response_model=SubscriptionStatus)
async def get_subscription_status(
    phone_number: str,
    db: AsyncSession = Depends(get_db),
):
    """Get current subscription plan, status, and minute usage."""
    result = await db.execute(select(User).where(User.phone_number == phone_number))
    user = result.scalar_one_or_none()

    if user is None:
        # Return default free tier info for unknown number
        return SubscriptionStatus(
            phone_number=phone_number,
            plan_type="free",
            status="active",
            minutes_used=0,
            minutes_limit=PLAN_CONFIG["free"]["minutes_per_month"],
            minutes_remaining=PLAN_CONFIG["free"]["minutes_per_month"],
            current_period_end=None,
            can_call=True,
        )

    sub = await subscription_service.get_subscription(user.id, db)
    if sub is None:
        raise HTTPException(status_code=404, detail="Subscription not found")

    plan_cfg = PLAN_CONFIG[sub.plan_type]
    minutes_limit = plan_cfg["minutes_per_month"]
    minutes_remaining = (
        None if minutes_limit is None
        else max(0, minutes_limit - sub.minutes_used_this_period)
    )

    access = await subscription_service.check_call_access(user, db)

    return SubscriptionStatus(
        phone_number=phone_number,
        plan_type=sub.plan_type,
        status=sub.status,
        minutes_used=sub.minutes_used_this_period,
        minutes_limit=minutes_limit,
        minutes_remaining=minutes_remaining,
        current_period_end=sub.current_period_end.isoformat() if sub.current_period_end else None,
        can_call=access.allowed,
    )


@router.post("/cancel")
async def cancel_subscription(
    body: CancelRequest,
    db: AsyncSession = Depends(get_db),
):
    """Cancel a user's subscription at the end of the current billing period."""
    result = await db.execute(select(User).where(User.phone_number == body.phone_number))
    user = result.scalar_one_or_none()

    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    sub = await subscription_service.get_subscription(user.id, db)
    if sub is None or not sub.stripe_subscription_id:
        raise HTTPException(status_code=400, detail="No active paid subscription to cancel")

    success = await stripe_service.cancel_subscription(sub.stripe_subscription_id)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to cancel subscription")

    return {
        "message": "Subscription will be cancelled at the end of the current billing period.",
        "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
    }
