"""
Admin API router — protected by JWT.

POST   /admin/auth/token
GET    /admin/personas
POST   /admin/personas
GET    /admin/personas/{slug}
PUT    /admin/personas/{slug}
GET    /admin/users
GET    /admin/users/{phone_number}
POST   /admin/users/{phone_number}/block
GET    /admin/calls
GET    /admin/calls/{session_id}
GET    /admin/phone-numbers
POST   /admin/phone-numbers
GET    /admin/stats/overview
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from passlib.context import CryptContext
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import (
    AdminUser,
    CallSession,
    Persona,
    PhoneNumberMapping,
    Subscription,
    User,
)
from app.voice.call_manager import call_manager
from app.voice.personas import persona_cache

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/admin/auth/token")


# ─── Auth helpers ─────────────────────────────────────────────────────────────


def create_access_token(data: dict) -> str:
    expire = datetime.now(timezone.utc) + timedelta(hours=settings.admin_jwt_expire_hours)
    return jwt.encode(
        {**data, "exp": expire},
        settings.admin_jwt_secret,
        algorithm="HS256",
    )


async def require_admin(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> AdminUser:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, settings.admin_jwt_secret, algorithms=["HS256"])
        username: str = payload.get("sub")
        if not username:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    result = await db.execute(
        select(AdminUser).where(AdminUser.username == username, AdminUser.is_active == True)  # noqa: E712
    )
    admin = result.scalar_one_or_none()
    if admin is None:
        raise credentials_exception
    return admin


# ─── Auth ─────────────────────────────────────────────────────────────────────


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


@router.post("/auth/token", response_model=TokenResponse)
async def login(
    form: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(AdminUser).where(AdminUser.username == form.username, AdminUser.is_active == True)  # noqa: E712
    )
    admin = result.scalar_one_or_none()

    if not admin or not pwd_context.verify(form.password, admin.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )

    token = create_access_token({"sub": admin.username})
    return TokenResponse(access_token=token)


# ─── Persona management ───────────────────────────────────────────────────────


class PersonaOut(BaseModel):
    id: str
    slug: str
    display_name: str
    age_group: str
    phone_number: Optional[str]
    voice_id: str
    voice_settings: dict
    greeting_message: str
    is_active: bool
    system_prompt: str


class PersonaUpdate(BaseModel):
    display_name: Optional[str] = None
    system_prompt: Optional[str] = None
    voice_id: Optional[str] = None
    voice_settings: Optional[dict] = None
    greeting_message: Optional[str] = None
    is_active: Optional[bool] = None
    phone_number: Optional[str] = None


class PersonaCreate(PersonaUpdate):
    slug: str
    display_name: str
    age_group: str
    system_prompt: str
    voice_id: str
    greeting_message: str


def _persona_to_out(p: Persona) -> PersonaOut:
    return PersonaOut(
        id=str(p.id),
        slug=p.slug,
        display_name=p.display_name,
        age_group=p.age_group,
        phone_number=p.phone_number,
        voice_id=p.voice_id,
        voice_settings=p.voice_settings or {},
        greeting_message=p.greeting_message,
        is_active=p.is_active,
        system_prompt=p.system_prompt,
    )


@router.get("/personas", response_model=list[PersonaOut])
async def list_personas(
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    result = await db.execute(select(Persona).order_by(Persona.display_name))
    return [_persona_to_out(p) for p in result.scalars().all()]


@router.get("/personas/{slug}", response_model=PersonaOut)
async def get_persona(
    slug: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    result = await db.execute(select(Persona).where(Persona.slug == slug))
    persona = result.scalar_one_or_none()
    if not persona:
        raise HTTPException(status_code=404, detail=f"Persona '{slug}' not found")
    return _persona_to_out(persona)


@router.put("/personas/{slug}", response_model=PersonaOut)
async def update_persona(
    slug: str,
    body: PersonaUpdate,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    result = await db.execute(select(Persona).where(Persona.slug == slug))
    persona = result.scalar_one_or_none()
    if not persona:
        raise HTTPException(status_code=404, detail=f"Persona '{slug}' not found")

    for field, value in body.model_dump(exclude_none=True).items():
        setattr(persona, field, value)

    await db.commit()
    await db.refresh(persona)

    # Hot-reload into in-memory cache — affects new calls immediately
    await persona_cache.reload(slug)
    logger.info(f"Admin updated persona '{slug}' and reloaded cache")

    return _persona_to_out(persona)


@router.post("/personas", response_model=PersonaOut, status_code=201)
async def create_persona(
    body: PersonaCreate,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    existing = await db.execute(select(Persona).where(Persona.slug == body.slug))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"Persona '{body.slug}' already exists")

    persona = Persona(**body.model_dump())
    db.add(persona)
    await db.commit()
    await db.refresh(persona)

    await persona_cache.reload(body.slug)
    return _persona_to_out(persona)


# ─── User management ──────────────────────────────────────────────────────────


class UserOut(BaseModel):
    id: str
    phone_number: str
    display_name: Optional[str]
    is_blocked: bool
    plan_type: str
    minutes_used: int
    created_at: str


@router.get("/users", response_model=list[UserOut])
async def list_users(
    limit: int = 50,
    offset: int = 0,
    plan: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    query = (
        select(User, Subscription)
        .join(Subscription, Subscription.user_id == User.id, isouter=True)
        .order_by(User.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    if plan:
        query = query.where(Subscription.plan_type == plan)

    result = await db.execute(query)
    rows = result.all()

    return [
        UserOut(
            id=str(user.id),
            phone_number=user.phone_number,
            display_name=user.display_name,
            is_blocked=user.is_blocked,
            plan_type=sub.plan_type if sub else "free",
            minutes_used=sub.minutes_used_this_period if sub else 0,
            created_at=user.created_at.isoformat(),
        )
        for user, sub in rows
    ]


@router.get("/users/{phone_number}")
async def get_user(
    phone_number: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    result = await db.execute(select(User).where(User.phone_number == phone_number))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    sub = await db.execute(select(Subscription).where(Subscription.user_id == user.id))
    sub = sub.scalar_one_or_none()

    # Recent calls
    calls_result = await db.execute(
        select(CallSession)
        .where(CallSession.user_id == user.id)
        .order_by(CallSession.started_at.desc())
        .limit(10)
    )
    recent_calls = [
        {
            "id": str(c.id),
            "started_at": c.started_at.isoformat(),
            "duration_seconds": c.duration_seconds,
            "persona_id": str(c.persona_id) if c.persona_id else None,
            "end_reason": c.end_reason,
        }
        for c in calls_result.scalars().all()
    ]

    return {
        "id": str(user.id),
        "phone_number": user.phone_number,
        "display_name": user.display_name,
        "is_blocked": user.is_blocked,
        "notes": user.notes,
        "created_at": user.created_at.isoformat(),
        "subscription": {
            "plan_type": sub.plan_type if sub else "free",
            "status": sub.status if sub else "active",
            "minutes_used": sub.minutes_used_this_period if sub else 0,
        },
        "recent_calls": recent_calls,
    }


@router.post("/users/{phone_number}/block")
async def toggle_block_user(
    phone_number: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    result = await db.execute(select(User).where(User.phone_number == phone_number))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.is_blocked = not user.is_blocked
    await db.commit()
    action = "blocked" if user.is_blocked else "unblocked"
    return {"message": f"User {phone_number} has been {action}.", "is_blocked": user.is_blocked}


# ─── Call history ─────────────────────────────────────────────────────────────


@router.get("/calls")
async def list_calls(
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    result = await db.execute(
        select(CallSession)
        .order_by(CallSession.started_at.desc())
        .limit(limit)
        .offset(offset)
    )
    sessions = result.scalars().all()
    return [
        {
            "id": str(s.id),
            "caller_number": s.caller_number,
            "dialed_number": s.dialed_number,
            "persona_id": str(s.persona_id) if s.persona_id else None,
            "started_at": s.started_at.isoformat(),
            "duration_seconds": s.duration_seconds,
            "minutes_billed": s.minutes_billed,
            "end_reason": s.end_reason,
        }
        for s in sessions
    ]


@router.get("/calls/{session_id}")
async def get_call(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    from app.models import ConversationMessage

    result = await db.execute(
        select(CallSession).where(CallSession.id == session_id)
    )
    session = result.scalar_one_or_none()
    if not session:
        raise HTTPException(status_code=404, detail="Call session not found")

    msgs_result = await db.execute(
        select(ConversationMessage)
        .where(ConversationMessage.call_session_id == session.id)
        .order_by(ConversationMessage.timestamp)
    )
    messages = [
        {"role": m.role, "content": m.content, "timestamp": m.timestamp.isoformat()}
        for m in msgs_result.scalars().all()
    ]

    return {
        "id": str(session.id),
        "caller_number": session.caller_number,
        "dialed_number": session.dialed_number,
        "persona_id": str(session.persona_id) if session.persona_id else None,
        "started_at": session.started_at.isoformat(),
        "answered_at": session.answered_at.isoformat() if session.answered_at else None,
        "ended_at": session.ended_at.isoformat() if session.ended_at else None,
        "duration_seconds": session.duration_seconds,
        "minutes_billed": session.minutes_billed,
        "end_reason": session.end_reason,
        "transcript": messages,
    }


# ─── Phone number mappings ────────────────────────────────────────────────────


class PhoneNumberCreate(BaseModel):
    phone_number: str
    persona_slug: Optional[str] = None
    description: Optional[str] = None
    is_menu_number: bool = False


@router.get("/phone-numbers")
async def list_phone_numbers(
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    result = await db.execute(select(PhoneNumberMapping).order_by(PhoneNumberMapping.phone_number))
    mappings = result.scalars().all()
    return [
        {
            "phone_number": m.phone_number,
            "persona_id": str(m.persona_id) if m.persona_id else None,
            "description": m.description,
            "is_menu_number": m.is_menu_number,
            "is_active": m.is_active,
        }
        for m in mappings
    ]


@router.post("/phone-numbers", status_code=201)
async def add_phone_number(
    body: PhoneNumberCreate,
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    existing = await db.execute(
        select(PhoneNumberMapping).where(PhoneNumberMapping.phone_number == body.phone_number)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Phone number already mapped")

    persona_id = None
    if body.persona_slug:
        p_result = await db.execute(select(Persona).where(Persona.slug == body.persona_slug))
        persona = p_result.scalar_one_or_none()
        if not persona:
            raise HTTPException(status_code=404, detail=f"Persona '{body.persona_slug}' not found")
        persona_id = persona.id

    mapping = PhoneNumberMapping(
        phone_number=body.phone_number,
        persona_id=persona_id,
        description=body.description,
        is_menu_number=body.is_menu_number,
    )
    db.add(mapping)
    await db.commit()
    return {"message": "Phone number mapped successfully"}


# ─── Stats ────────────────────────────────────────────────────────────────────


@router.get("/stats/overview")
async def get_stats(
    db: AsyncSession = Depends(get_db),
    _: AdminUser = Depends(require_admin),
):
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    calls_today = await db.scalar(
        select(func.count(CallSession.id)).where(CallSession.started_at >= today_start)
    )
    total_users = await db.scalar(select(func.count(User.id)))
    active_calls = call_manager.active_count()

    # Users by plan
    plan_counts_result = await db.execute(
        select(Subscription.plan_type, func.count(Subscription.id))
        .group_by(Subscription.plan_type)
    )
    users_by_plan = dict(plan_counts_result.all())

    minutes_today_result = await db.scalar(
        select(func.sum(CallSession.minutes_billed)).where(
            CallSession.started_at >= today_start,
            CallSession.minutes_billed.is_not(None),
        )
    )

    return {
        "calls_today": calls_today or 0,
        "total_users": total_users or 0,
        "active_calls_now": active_calls,
        "users_by_plan": users_by_plan,
        "minutes_billed_today": int(minutes_today_result or 0),
    }
