"""Состояние отправки карточки: фиксируется ДО вызова Telegram.

После сетевой ошибки исход отправки может быть неизвестен. Такая попытка
не повторяется автоматически: восстановление доступно модератору вручную.
Таблица создаётся существующим Base.metadata.create_all при запуске бота.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Table,
    insert,
    select,
    update,
)

from database import crud
from database.models import Base, Deal, DealStatus

delivery_state = Table(
    "moderation_delivery_state",
    Base.metadata,
    Column("deal_id", ForeignKey("deals.id"), primary_key=True),
    Column("chat_id", BigInteger, nullable=False),
    Column("phase", String(16), nullable=False),
    Column("attempts", Integer, nullable=False, default=0),
    Column("message_id", BigInteger, nullable=True),
    Column("last_error", String(512), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)


async def claim_delivery(deal_id: int, chat_id: int, force: bool = False, *, live=False) -> bool:
    async with crud.get_session() as session:
        # Блокировка заявки сериализует создание состояния и попытки между процессами.
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if (
            not deal
            or not deal.submitted_at
            or deal.status != (DealStatus.IN_FEED if live else DealStatus.PENDING_MODERATION)
        ):
            return False
        row = (
            (await session.execute(select(delivery_state).where(delivery_state.c.deal_id == deal_id)))
            .mappings()
            .first()
        )
        if not force and (deal.admin_message_id is not None or row is not None):
            return False
        if row and row["phase"] == "sending":
            updated = row["updated_at"]
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - updated < timedelta(minutes=2):
                return False
        values = {
            "chat_id": chat_id,
            "phase": "sending",
            "attempts": (row["attempts"] if row else 0) + 1,
            "message_id": None,
            "last_error": None,
            "updated_at": crud.utcnow(),
        }
        if row:
            await session.execute(
                update(delivery_state).where(delivery_state.c.deal_id == deal_id).values(**values)
            )
        else:
            await session.execute(insert(delivery_state).values(deal_id=deal_id, **values))
        await session.commit()
        return True


async def complete_delivery(deal_id: int, message_id: int) -> None:
    async with crud.get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        deal.admin_message_id = message_id
        await session.execute(
            update(delivery_state)
            .where(delivery_state.c.deal_id == deal_id)
            .values(phase="sent", message_id=message_id, last_error=None)
        )
        await session.commit()


async def pause_delivery(deal_id: int, error: str) -> None:
    async with crud.get_session() as session:
        await session.execute(
            update(delivery_state)
            .where(delivery_state.c.deal_id == deal_id)
            .values(phase="paused", last_error=error[:512])
        )
        await session.commit()


async def record_details_error(deal_id: int) -> None:
    async with crud.get_session() as session:
        await session.execute(
            update(delivery_state)
            .where(delivery_state.c.deal_id == deal_id)
            .values(
                last_error="Не все дополнительные тексты/фото доставлены. Карточка с кнопками уже отправлена."
            )
        )
        await session.commit()


async def get_delivery_state(deal_id: int):
    async with crud.get_session() as session:
        return (
            (await session.execute(select(delivery_state).where(delivery_state.c.deal_id == deal_id)))
            .mappings()
            .first()
        )


async def list_pending_moderation(limit: int = 10):
    async with crud.get_session() as session:
        return list(
            (
                await session.execute(
                    select(Deal)
                    .where(
                        Deal.status == DealStatus.PENDING_MODERATION,
                        Deal.submitted_at.is_not(None),
                    )
                    .order_by(Deal.created_at)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
