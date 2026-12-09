import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ["BOT_TOKEN"] = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
os.environ["DATABASE_URL"] = "postgresql://test:test@localhost/test"
os.environ["ADMIN_CHAT_ID"] = "12345"
os.environ["FEED_CHANNEL_ID"] = "0"
os.environ["PAYMENTS_TEST_MODE"] = "true"
# Только локальные тесты без сетевых вызовов: не используем прокси рабочей среды.
for name in list(os.environ):
    if name.lower().endswith("_proxy"):
        os.environ.pop(name)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import crud
from database.models import Base, PaymentType, User, UserRole


@pytest_asyncio.fixture
async def database(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def get_session():
        async with factory() as session:
            yield session

    monkeypatch.setattr(crud, "get_session", get_session)
    async with factory() as session:
        user = User(telegram_id=100, role=UserRole.SCOUT, username="test_scout", full_name="Test Scout",
                    city="Москва", payment_type=PaymentType.BIWEEKLY, balance_available=500, offer_accepted=True)
        session.add(user)
        await session.commit()
        await session.refresh(user)
    yield user, factory
    await engine.dispose()
