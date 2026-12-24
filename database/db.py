"""
Подключение к PostgreSQL через asyncpg + SQLAlchemy 2.0 (async).
Работает как с Railway Postgres, так и с Neon.tech (бесплатный вариант).
"""

from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy import text

from config import DATABASE_NEEDS_SSL, DATABASE_URL
from database.models import Base
from database.migrations import upgrade_schema

# Neon требует SSL — передаём это через connect_args (а не через ?sslmode= в самом
# URL, потому что asyncpg использует параметр ssl, а не sslmode из psycopg2).
_connect_args = {"ssl": True} if DATABASE_NEEDS_SSL else {}

engine = create_async_engine(DATABASE_URL, pool_pre_ping=True, connect_args=_connect_args)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> None:
    """Создаёт таблицы, если их ещё нет. Для продакшена лучше использовать Alembic-миграции."""
    async with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            # Сериализуем обновление схемы, если одновременно стартует webhook-сервис.
            await conn.execute(text("SELECT pg_advisory_xact_lock(2026120901)"))
        await conn.run_sync(Base.metadata.create_all)
        await upgrade_schema(conn)


@asynccontextmanager
async def get_session():
    async with SessionLocal() as session:
        yield session
