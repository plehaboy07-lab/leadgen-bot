import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ["BOT_TOKEN"] = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
os.environ["DATABASE_URL"] = "postgresql://test:test@localhost/test"
os.environ["ADMIN_CHAT_ID"] = "12345"
os.environ["ADMIN_USER_IDS"]="501,502,100,301,302,12345,555"
os.environ["AUTO_PUBLISH"]="false"
os.environ["FEED_CHANNEL_ID"] = "0"
os.environ["PAYMENTS_TEST_MODE"] = "true"
# Только локальные тесты без сетевых вызовов: не используем прокси рабочей среды.
for name in list(os.environ):
    if name.lower().endswith("_proxy"):
        os.environ.pop(name)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database import crud, db
from sqlalchemy import text
from sqlalchemy.engine import URL
import uuid
from database.models import Base, PaymentType, User, UserRole


@pytest_asyncio.fixture
async def database(monkeypatch):
    # PostgreSQL только на отдельном локальном экземпляре со случайной схемой.
    port = os.getenv("APPLEHUB_TEST_PG_PORT")
    if port:
        url = URL.create(
            "postgresql+asyncpg",
            username="audit",
            password=os.environ["PGPASSWORD"],
            host="127.0.0.1",
            port=int(port),
            database="postgres",
        )
        schema = "test_" + uuid.uuid4().hex
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        async with engine.begin() as conn:
            await conn.execute(text("CREATE SCHEMA " + schema))
    else:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", factory)
    await db.init_db()
    async with factory() as session:
        user = User(
            telegram_id=100,
            role=UserRole.SCOUT,
            username="test_scout",
            full_name="Test Scout",
            city="Москва",
            payment_type=PaymentType.BIWEEKLY,
            balance_available=500,
            offer_accepted=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
    yield user, factory
    if port:
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA " + schema + " CASCADE"))
    await engine.dispose()


# Общая имитация Telegram для всех сценариев.
from tests.test_subscription_statistics import app_harness as app_harness
