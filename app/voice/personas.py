import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models import Persona, PhoneNumberMapping

logger = logging.getLogger(__name__)

PERSONAS_DIR = Path(__file__).parent.parent.parent / "personas"


@dataclass
class PersonaConfig:
    """In-memory representation of a persona — loaded from DB, seeded from JSON."""

    id: str
    slug: str
    display_name: str
    age_group: str
    phone_number: Optional[str]
    system_prompt: str
    voice_id: str
    voice_settings: dict
    greeting_message: str
    is_active: bool

    @classmethod
    def from_db(cls, persona: Persona) -> "PersonaConfig":
        return cls(
            id=str(persona.id),
            slug=persona.slug,
            display_name=persona.display_name,
            age_group=persona.age_group,
            phone_number=persona.phone_number,
            system_prompt=persona.system_prompt,
            voice_id=persona.voice_id,
            voice_settings=persona.voice_settings or {},
            greeting_message=persona.greeting_message,
            is_active=persona.is_active,
        )

    @property
    def vad_config(self) -> dict:
        return self.voice_settings.get("vad_config", {})

    @property
    def endpointing_ms(self) -> int:
        return self.vad_config.get("endpointing", 400)

    @property
    def utterance_end_ms(self) -> int:
        return self.vad_config.get("utterance_end_ms", 1000)


class PersonaCache:
    """
    In-memory cache of active personas.

    Loaded at startup from the database (which was seeded from JSON).
    Supports hot-reload of individual personas via the admin API.
    """

    def __init__(self) -> None:
        self._by_slug: dict[str, PersonaConfig] = {}
        self._by_phone: dict[str, PersonaConfig] = {}

    async def load_all(self) -> None:
        """Load all active personas from DB into memory."""
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Persona).where(Persona.is_active == True)  # noqa: E712
            )
            personas = result.scalars().all()

        self._by_slug = {}
        self._by_phone = {}

        for persona in personas:
            config = PersonaConfig.from_db(persona)
            self._by_slug[persona.slug] = config
            if persona.phone_number:
                self._by_phone[persona.phone_number] = config

        logger.info(f"Loaded {len(self._by_slug)} personas into cache: {list(self._by_slug.keys())}")

    async def reload(self, slug: str) -> Optional[PersonaConfig]:
        """Hot-reload a single persona from DB (called after admin update)."""
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Persona).where(Persona.slug == slug))
            persona = result.scalar_one_or_none()

        if persona is None:
            logger.warning(f"Persona '{slug}' not found for reload")
            return None

        config = PersonaConfig.from_db(persona)

        # Remove old phone mapping if it changed
        old = self._by_slug.get(slug)
        if old and old.phone_number and old.phone_number != config.phone_number:
            self._by_phone.pop(old.phone_number, None)

        if config.is_active:
            self._by_slug[slug] = config
            if config.phone_number:
                self._by_phone[config.phone_number] = config
        else:
            # Deactivated — remove from cache
            self._by_slug.pop(slug, None)
            if config.phone_number:
                self._by_phone.pop(config.phone_number, None)

        logger.info(f"Reloaded persona '{slug}' into cache")
        return config

    def get(self, slug: str) -> Optional[PersonaConfig]:
        return self._by_slug.get(slug)

    def get_by_phone(self, phone_number: str) -> Optional[PersonaConfig]:
        return self._by_phone.get(phone_number)

    def all_active(self) -> list[PersonaConfig]:
        return list(self._by_slug.values())


# Singleton
persona_cache = PersonaCache()


# ─── Seeding ──────────────────────────────────────────────────────────────────


async def seed_personas(db: AsyncSession) -> None:
    """
    Read all JSON files from personas/ and upsert into DB.
    Also creates PhoneNumberMapping records.
    Safe to run on every startup — uses upsert semantics.
    """
    json_files = sorted(PERSONAS_DIR.glob("*.json"))
    if not json_files:
        logger.warning(f"No persona JSON files found in {PERSONAS_DIR}")
        return

    for json_path in json_files:
        try:
            data = json.loads(json_path.read_text())
            await _upsert_persona(db, data)
        except Exception as exc:
            logger.error(f"Failed to seed persona from {json_path.name}: {exc}")

    await db.commit()
    logger.info(f"Seeded {len(json_files)} personas from JSON files")


async def _upsert_persona(db: AsyncSession, data: dict) -> None:
    slug = data["slug"]
    result = await db.execute(select(Persona).where(Persona.slug == slug))
    persona = result.scalar_one_or_none()

    if persona is None:
        persona = Persona(
            slug=slug,
            display_name=data["display_name"],
            age_group=data["age_group"],
            phone_number=data.get("phone_number"),
            system_prompt=data["system_prompt"],
            voice_id=data["voice_id"],
            voice_settings=data.get("voice_settings", {}),
            greeting_message=data["greeting_message"],
            is_active=True,
        )
        db.add(persona)
        logger.info(f"Created persona: {slug}")
    else:
        # Only update fields that aren't overridden by admin changes
        # We preserve system_prompt/voice_id if already customized in DB
        # — i.e., only update from JSON on first seed
        logger.info(f"Persona '{slug}' already exists — skipping JSON override")

    # Ensure PhoneNumberMapping exists if phone_number is set
    phone = data.get("phone_number")
    if phone and persona.id:
        existing = await db.execute(
            select(PhoneNumberMapping).where(PhoneNumberMapping.phone_number == phone)
        )
        if existing.scalar_one_or_none() is None:
            mapping = PhoneNumberMapping(
                phone_number=phone,
                persona_id=persona.id,
                description=f"Auto-mapped to {data['display_name']}",
                is_menu_number=False,
                is_active=True,
            )
            db.add(mapping)
