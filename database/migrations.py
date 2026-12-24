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
            name: {col["name"]: col for col in inspect(c).get_columns(name)}
            for name in ("users", "deals", "moderation_rejection_prompts")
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
    if "pro_left" not in columns["users"]:
        await conn.execute(text("ALTER TABLE users ADD COLUMN pro_left INTEGER"))
    if "vip_left" not in columns["users"]:
        await conn.execute(text("ALTER TABLE users ADD COLUMN vip_left INTEGER"))
    if "buyer_strikes" not in columns["users"]:
        await conn.execute(text("ALTER TABLE users ADD COLUMN buyer_strikes INTEGER"))
    if "pro_until" not in columns["users"]:
        await conn.execute(text("ALTER TABLE users ADD COLUMN pro_until TIMESTAMPTZ"))
    if "legacy_until" not in columns["users"]:
        await conn.execute(text("ALTER TABLE users ADD COLUMN legacy_until TIMESTAMPTZ"))
    if "suspended_until" not in columns["users"]:
        await conn.execute(text("ALTER TABLE users ADD COLUMN suspended_until TIMESTAMPTZ"))
    if "buyer_blocked" not in columns["users"]:
        await conn.execute(text("ALTER TABLE users ADD COLUMN buyer_blocked BOOLEAN"))
    if "credit_source" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN credit_source TEXT"))
    if "first_file" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN first_file TEXT"))
    if "first_kind" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN first_kind TEXT"))
    if "first_exception" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN first_exception TEXT"))
    if "scout_result" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN scout_result TEXT"))
    if "scout_statement" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN scout_statement TEXT"))
    if "verdict" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN verdict TEXT"))
    if "channel_state" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN channel_state TEXT"))
    if "decided_by" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN decided_by BIGINT"))
    if "needs_proof" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN needs_proof BOOLEAN"))
    if "contact_reminded" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN contact_reminded BOOLEAN"))
    if "scout_reminded" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN scout_reminded BOOLEAN"))
    if "ask_buyer" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN ask_buyer BOOLEAN"))
    if "ask_scout" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN ask_scout BOOLEAN"))
    if "spot_check" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN spot_check BOOLEAN"))
    if "first_sent_at" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN first_sent_at TIMESTAMPTZ"))
    if "scout_due" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN scout_due TIMESTAMPTZ"))
    if "channel_attempt" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN channel_attempt TIMESTAMPTZ"))
    if "dispute_started" not in columns["deals"]:
        await conn.execute(text("ALTER TABLE deals ADD COLUMN dispute_started TIMESTAMPTZ"))
    # Существующий безлимитный VIP действует до прежней даты.
    if "vip_left" not in columns["users"]:
        await conn.execute(
            text("UPDATE users SET legacy_until=subscription_until WHERE subscription_until IS NOT NULL")
        )
    if "published" not in columns.get("moderation_rejection_prompts", {}):
        await conn.execute(
            text("ALTER TABLE moderation_rejection_prompts ADD COLUMN IF NOT EXISTS published BOOLEAN")
        )
    for value in ("PRO", "VIP_EXTRA"):
        await conn.execute(text(f"ALTER TYPE buyerplancode ADD VALUE IF NOT EXISTS '{value}'"))
    logger.info("Схема базы AppleHub v4.4 готова.")
