"""
One-time script to create the first admin user.

Usage:
    docker-compose exec app python scripts/create_admin.py
    -- or --
    python scripts/create_admin.py
"""

import asyncio
import sys

sys.path.insert(0, ".")

from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


async def main():
    username = input("Admin username: ").strip()
    password = input("Admin password: ").strip()

    if not username or len(password) < 8:
        print("Username required and password must be at least 8 characters.")
        sys.exit(1)

    from app.database import AsyncSessionLocal, init_db
    from app.models import AdminUser
    from sqlalchemy import select

    await init_db()

    async with AsyncSessionLocal() as db:
        existing = await db.execute(select(AdminUser).where(AdminUser.username == username))
        if existing.scalar_one_or_none():
            print(f"Admin user '{username}' already exists.")
            sys.exit(0)

        admin = AdminUser(
            username=username,
            hashed_password=pwd_context.hash(password),
            is_active=True,
        )
        db.add(admin)
        await db.commit()
        print(f"Admin user '{username}' created successfully.")


if __name__ == "__main__":
    asyncio.run(main())
