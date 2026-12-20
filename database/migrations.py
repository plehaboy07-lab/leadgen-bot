"""Аддитивное обновление существующей PostgreSQL; данные не удаляются."""

import logging

from sqlalchemy import inspect, text

logger = logging.getLogger(__name__)


async def upgrade_schema(conn) -> None:
    if conn.dialect.name != "postgresql":
        return
    await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
    columns = await conn.run_sync(
        lambda c: {
            name: {col["name"]: col for col in inspect(c).get_columns(name)} for name in ("users", "deals")
        }
    )
    if "scout_nickname" not in columns["users"]:
        await conn.execute(text("ALTER TABLE users ADD COLUMN scout_nickname VARCHAR(128)"))
    if "submitted_at" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN submitted_at TIMESTAMP WITH TIME ZONE"))
    for name in ("meeting_time", "district"):
        if str(columns["deals"][name]["type"]).upper() != "TEXT":
            await conn.execute(text(f"ALTER TABLE deals ALTER COLUMN {name} TYPE TEXT"))
    if "rejection_reason" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN rejection_reason TEXT"))
    elif str(columns["deals"]["rejection_reason"]["type"]).upper() != "TEXT":
        await conn.execute(text("ALTER TABLE deals ALTER COLUMN rejection_reason TYPE TEXT"))
    # Восстанавливаем уже заполненные заявки предыдущей версии, включая те,
    # которые не дошли до модератора после сообщения об успешной отправке.
    await conn.execute(
        text(
            "UPDATE deals SET submitted_at = created_at "
            "WHERE submitted_at IS NULL AND seller_contact IS NOT NULL "
            "AND btrim(seller_contact) <> ''"
        )
    )
    # При обновлении v4.2 сохраняем все прежние сделки и историю начислений.
    for name, sql_type in {
        "approved_at": "TIMESTAMPTZ",
        "review_requested_at": "TIMESTAMPTZ",
        "spent_credit": "BOOLEAN",
        "contact_pending": "BOOLEAN NOT NULL DEFAULT FALSE",
        "proof_kind": "VARCHAR(12)",
        "dispute_pending": "BOOLEAN NOT NULL DEFAULT FALSE",
        "meeting_feedback": "TEXT",
        "meeting_pending": "BOOLEAN NOT NULL DEFAULT FALSE",
    }.items():
        if name not in columns["deals"]:
            await conn.execute(text(f"ALTER TABLE deals ADD COLUMN {name} {sql_type}"))
    logger.info("Схема базы AppleHub v4.3 готова.")
