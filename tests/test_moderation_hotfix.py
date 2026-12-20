"""Сбои доставки и просроченные callback не создают бесконечную рассылку."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter
from sqlalchemy import insert

from database import crud
from database.models import DealStatus
from delivery_state import delivery_state, get_delivery_state
from handlers import admin
from jobs import retry_moderation_notifications
import moderation
from tests.test_updates import context, draft, update


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [NetworkError("timeout"), BadRequest("Chat not found"), RetryAfter(30)])
async def test_failed_or_ambiguous_send_is_not_repeated_on_every_job(database, error):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    c = context()
    c.bot.send_message.side_effect = error
    assert not await moderation.deliver_moderation(c.bot, deal.id)
    assert (await get_delivery_state(deal.id))["phase"] == "paused"
    for _ in range(5):
        assert not await moderation.deliver_moderation(c.bot, deal.id)
    assert c.bot.send_message.await_count == 1
    # Новый клиент после перезапуска также видит сохранённое состояние.
    other = context()
    assert not await moderation.deliver_moderation(other.bot, deal.id)
    other.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_card_sent_but_database_ack_failed_does_not_flood(database, monkeypatch):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    monkeypatch.setattr(moderation, "complete_delivery", AsyncMock(side_effect=RuntimeError("database disconnected")))
    c = context()
    assert not await moderation.deliver_moderation(c.bot, deal.id)
    assert not await moderation.deliver_moderation(c.bot, deal.id)
    assert c.bot.send_message.await_count == 1
    # Уже отправленная кнопка работает даже без сохранённого admin_message_id.
    u = update(data=f"mod_approve:{deal.id}", chat_id=12345)
    await admin.mod_approve(u, c)
    assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED


@pytest.mark.asyncio
async def test_manual_retry_recovers_a_paused_request(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    c = context()
    c.bot.send_message.side_effect = Forbidden("temporarily removed")
    assert not await moderation.deliver_moderation(c.bot, deal.id)
    c = context()
    assert await moderation.deliver_moderation(c.bot, deal.id, force=True)
    assert (await get_delivery_state(deal.id))["phase"] == "sent"
    assert (await crud.get_deal(deal.id)).admin_message_id is not None
    sent = c.bot.send_message.await_count
    assert await moderation.deliver_moderation(c.bot, deal.id)
    assert c.bot.send_message.await_count == sent


@pytest.mark.asyncio
async def test_inflight_request_is_not_immediately_duplicated_by_manual_retry(database):
    user, factory = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    async with factory() as session:
        await session.execute(insert(delivery_state).values(
            deal_id=deal.id, chat_id=12345, phase="sending", attempts=1, updated_at=crud.utcnow()))
        await session.commit()
    c = context()
    assert not await moderation.deliver_moderation(c.bot, deal.id, force=True)
    c.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_automatic_and_immediate_delivery_together_send_only_one_card(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    c = context()
    await asyncio.gather(moderation.deliver_moderation(c.bot, deal.id), moderation.deliver_moderation(c.bot, deal.id))
    assert c.bot.send_message.await_count == 1
    assert c.bot.send_photo.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_expired_query_ack_does_not_prevent_saving_a_decision(database, action):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    u, c = update(data=f"mod_approve:{deal.id}", chat_id=12345), context()
    u.callback_query.answer.side_effect = BadRequest("Query is too old and response timeout expired")
    if action == "approve":
        await admin.mod_approve(u, c)
        assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED
    else:
        u.callback_query.data = f"mod_reject:{deal.id}"
        u.callback_query.message.reply_text.return_value = NS(message_id=900)
        await admin.mod_reject_start(u, c)
        assert (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION
        c.bot.edit_message_reply_markup = AsyncMock()
        reason = update(text="Полная причина отказа", chat_id=12345)
        reason.message.reply_to_message = NS(message_id=900)
        await admin.mod_reject_reason_message(reason, c)
        assert (await crud.get_deal(deal.id)).status == DealStatus.REJECTED


@pytest.mark.asyncio
async def test_failed_message_edit_does_not_undo_approval(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    u, c = update(data=f"mod_approve:{deal.id}", chat_id=12345), context()
    u.callback_query.edit_message_text.side_effect = BadRequest("Message not found")
    await admin.mod_approve(u, c)
    assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED
    u.callback_query.message.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_old_already_reviewed_duplicate_cannot_open_new_rejection(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    await crud.approve_deal(deal.id)
    u, c = update(data=f"mod_reject:{deal.id}", chat_id=12345), context()
    await admin.mod_reject_start(u, c)
    u.callback_query.edit_message_reply_markup.assert_not_awaited()
    assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED


@pytest.mark.asyncio
async def test_retry_queue_is_paused_by_default_but_can_be_explicitly_enabled(database, monkeypatch):
    monkeypatch.delenv("MODERATION_AUTORETRY_ENABLED", raising=False)
    mocked = AsyncMock()
    monkeypatch.setattr("jobs.deliver_moderation", mocked)
    monkeypatch.setattr(crud, "get_pending_moderation_notifications", AsyncMock(return_value=[NS(id=12)]))
    c = context()
    await retry_moderation_notifications(c)
    mocked.assert_not_awaited()
    monkeypatch.setenv("MODERATION_AUTORETRY_ENABLED", "true")
    await retry_moderation_notifications(c)
    mocked.assert_awaited_once_with(c.bot, 12)


@pytest.mark.asyncio
async def test_manual_command_only_allowed_in_moderation_group(database):
    u, c = update(chat_id=777), context()
    c.args = []
    await admin.moderation_command(u, c)
    assert "только в группе модерации" in u.effective_message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_moderation_command_resends_one_selected_request(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    u, c = update(chat_id=12345), context()
    c.args = [str(deal.id)]
    await admin.moderation_command(u, c)
    assert (await crud.get_deal(deal.id)).admin_message_id is not None
    assert c.bot.send_message.await_count == 1


@pytest.mark.asyncio
async def test_moderation_command_bypasses_subscription_in_admin_chat(database):
    from telegram import Update
    from telegram.ext import ApplicationHandlerStop
    import subscription
    event = Update.de_json({"update_id": 1, "message": {
        "message_id": 1, "date": 1700000000,
        "from": {"id": 555, "is_bot": False, "first_name": "Admin"},
        "chat": {"id": 12345, "type": "supergroup"},
        "text": "/moderation", "entities": [{"type": "bot_command", "offset": 0, "length": 11}],
    }}, None)
    c = context()
    c.bot.get_chat_member = AsyncMock(side_effect=Forbidden("channel unavailable"))
    await subscription.require_subscription(event, c)
    c.bot.get_chat_member.assert_not_awaited()
