import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import String, Text
from telegram.error import Forbidden, NetworkError
from telegram.ext import ConversationHandler

from config import MEETING_TIME_MAX_LENGTH
from database import crud
from database.migrations import upgrade_schema
from database.models import Deal, DealStatus, User
from handlers import admin, buyer, scout, start
import moderation
from states import DEAL_CONTACT, DEAL_MEETING_TIME, PAYOUT_CONFIRM, PAYOUT_DETAILS, SCOUT_REG_PHONE, UD_DEAL_ID
from text_utils import plain_html, send_text_parts, split_text, telegram_length


def update(text="", data="", user_id=100, chat_id=100):
    message = NS(text=text, photo=[], message_id=111, chat_id=chat_id, reply_text=AsyncMock(), delete=AsyncMock())
    query = NS(data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock(),
               edit_message_reply_markup=AsyncMock(), edit_message_caption=AsyncMock())
    return NS(message=message, effective_message=message, callback_query=query,
              effective_user=NS(id=user_id), effective_chat=NS(id=chat_id))


def context():
    counter = iter(range(1, 1000))
    async def send(**kwargs):
        if "text" in kwargs:
            assert telegram_length(plain_html(kwargs["text"]) if kwargs.get("parse_mode") == "HTML" else kwargs["text"]) <= 4096
        assert not kwargs.get("caption") or telegram_length(kwargs["caption"]) <= 1024
        return NS(message_id=next(counter))
    bot = NS(send_message=AsyncMock(side_effect=send), send_photo=AsyncMock(side_effect=send), send_media_group=AsyncMock())
    return NS(user_data={}, bot=bot)


async def draft(user, meeting="Завтра в 16:00, метро Ю́жная, выход 7."):
    deal = await crud.create_deal_draft(user.id)
    return await crud.update_deal_field(deal.id, photo_file_ids='["photo1"]', model_name="iPhone 13",
                                      battery_percent=90, defects_description="Без дефектов", district="м. Южная",
                                      price=30000, scout_name_used="Саша", meeting_time=meeting)


@pytest.mark.asyncio
async def test_registration_finishes_after_nickname_without_bank_details(database):
    user, _ = database
    u, c = update("Мой ник"), context()
    assert await start.scout_reg_nickname(u, c) == ConversationHandler.END
    saved = await crud.get_user_by_id(user.id)
    assert saved.scout_nickname == "Мой ник"
    assert saved.payout_phone is None
    assert SCOUT_REG_PHONE not in start.registration_conversation.states


@pytest.mark.asyncio
async def test_registered_scout_without_details_can_return_to_menu(database):
    user, _ = database
    await crud.set_scout_nickname(user.id, "Саша")
    saved = await crud.get_user_by_id(user.id)
    u, c = update(), context()
    assert await start._after_payment_type(u.callback_query, c, saved, "biweekly") == ConversationHandler.END
    assert "номер" not in u.callback_query.edit_message_text.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_long_meeting_is_stored_without_truncation(database):
    user, _ = database
    deal = await draft(user)
    value = "Встреча возле выхода 7. " + "Дополнительные подробности. " * 50
    assert 128 < len(value) < MEETING_TIME_MAX_LENGTH
    u, c = update(value), context()
    c.user_data[UD_DEAL_ID] = deal.id
    assert await scout.deal_meeting_time(u, c) == DEAL_CONTACT
    assert (await crud.get_deal(deal.id)).meeting_time == value.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("size,expected", [(2000, DEAL_CONTACT), (2001, DEAL_MEETING_TIME), (0, DEAL_MEETING_TIME)])
async def test_meeting_limit_is_explained_without_generic_error(database, size, expected):
    user, _ = database
    deal = await draft(user)
    u, c = update("я" * size), context()
    c.user_data[UD_DEAL_ID] = deal.id
    assert await scout.deal_meeting_time(u, c) == expected
    if expected == DEAL_MEETING_TIME:
        assert "2000" in u.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_submit_is_idempotent_and_city_is_added_once(database):
    user, _ = database
    deal = await draft(user)
    first = await crud.submit_deal(deal.id, user.id, "https://example.com/seller")
    second = await crud.submit_deal(deal.id, user.id, "different")
    assert first.submitted_at is not None
    assert second.district == "Москва, м. Южная"
    assert second.seller_contact == "https://example.com/seller"


@pytest.mark.asyncio
async def test_submitted_deal_is_not_deleted_or_changed_by_stale_draft(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    await crud.delete_deal(deal.id)
    assert await crud.get_deal(deal.id) is not None
    with pytest.raises(ValueError):
        await crud.update_deal_field(deal.id, seller_contact="changed")


@pytest.mark.asyncio
async def test_failed_delivery_still_ends_conversation_and_queues_retry(database, monkeypatch):
    user, _ = database
    deal = await draft(user)
    c, u = context(), update("https://example.com/seller")
    c.user_data.update({UD_DEAL_ID: deal.id, "deal_photos_count": 1})
    monkeypatch.setattr(scout, "deliver_moderation", AsyncMock(return_value=False))
    assert await scout.deal_contact(u, c) == ConversationHandler.END
    assert UD_DEAL_ID not in c.user_data
    assert (await crud.get_deal(deal.id)).submitted_at is not None
    assert [d.id for d in await crud.get_pending_moderation_notifications()] == [deal.id]
    assert "сохранена" in u.message.reply_text.await_args.args[0]
    assert "отправлена на модерацию" not in u.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_failed_success_ack_does_not_leave_contact_state_active(database, monkeypatch):
    user, _ = database
    deal = await draft(user)
    c, u = context(), update("https://example.com/seller")
    c.user_data[UD_DEAL_ID] = deal.id
    u.message.reply_text.side_effect = NetworkError("test timeout")
    monkeypatch.setattr(scout, "deliver_moderation", AsyncMock(return_value=True))
    assert await scout.deal_contact(u, c) == ConversationHandler.END
    assert UD_DEAL_ID not in c.user_data


@pytest.mark.asyncio
async def test_repeated_contact_after_completion_does_not_create_new_submission(database, monkeypatch):
    user, _ = database
    deal = await draft(user)
    c, u = context(), update("https://example.com/seller")
    c.user_data[UD_DEAL_ID] = deal.id
    deliver = AsyncMock(return_value=True)
    monkeypatch.setattr(scout, "deliver_moderation", deliver)
    assert await scout.deal_contact(u, c) == ConversationHandler.END
    assert await scout.deal_contact(u, c) == ConversationHandler.END
    deliver.assert_awaited_once()


@pytest.mark.asyncio
async def test_long_moderation_card_survives_photo_error_and_is_not_repeated(database):
    user, _ = database
    deal = await draft(user, "🕓" * 2000)
    await crud.submit_deal(deal.id, user.id, "seller")
    c = context()
    c.bot.send_photo.side_effect = NetworkError("temporary test failure")
    assert await moderation.deliver_moderation(c.bot, deal.id)
    assert (await crud.get_deal(deal.id)).admin_message_id is not None
    count = c.bot.send_message.await_count
    assert await moderation.deliver_moderation(c.bot, deal.id)
    assert c.bot.send_message.await_count == count
    sent = "".join(call.kwargs["text"] for call in c.bot.send_message.await_args_list)
    assert "🕓" * 2000 in sent
    assert (await crud.get_deal(deal.id)).admin_message_id is not None
    assert await crud.get_pending_moderation_notifications() == []


@pytest.mark.asyncio
async def test_approve_reject_buttons_are_state_guarded(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    await crud.approve_deal(deal.id)
    with pytest.raises(ValueError): await crud.approve_deal(deal.id)
    with pytest.raises(ValueError): await crud.reject_deal(deal.id, "Фейк")
    assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED


@pytest.mark.asyncio
async def test_rejection_cannot_be_applied_twice(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    await crud.reject_deal(deal.id, "Фейк")
    with pytest.raises(ValueError): await crud.reject_deal(deal.id, "Дорого")
    assert (await crud.get_deal(deal.id)).rejection_reason == "Фейк"


@pytest.mark.asyncio
async def test_feed_publish_error_does_not_undo_or_break_moderation(database, monkeypatch):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    monkeypatch.setattr(admin, "FEED_CHANNEL_ID", -999)
    c, u = context(), update(data=f"mod_approve:{deal.id}", chat_id=12345)
    c.bot.send_message.side_effect = Forbidden("test feed permission denied")
    await admin.mod_approve(u, c)
    assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED
    assert "Одобрена".lower() in u.callback_query.edit_message_text.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_admin_buttons_rejected_in_other_chat(database):
    user, _ = database
    deal = await draft(user)
    await crud.submit_deal(deal.id, user.id, "seller")
    u, c = update(data=f"mod_approve:{deal.id}", chat_id=777), context()
    await admin.mod_approve(u, c)
    assert (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION


@pytest.mark.asyncio
async def test_payout_collects_details_at_withdrawal_not_registration(database):
    user, _ = database
    u, c = update(data="payout:request"), context()
    assert await scout.payout_request(u, c) == PAYOUT_DETAILS
    assert "номер телефона или карты" in u.callback_query.message.reply_text.await_args.args[0]
    u.message.text = "8 (999) 123-45-67"
    assert await scout.payout_details_received(u, c) == PAYOUT_CONFIRM
    assert c.user_data["payout_details"] == "ТЕСТ"
    assert (await crud.get_user_by_id(user.id)).payout_phone is None


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["8888888", "abc", "1234", "<script>89991234567", "1" * 65])
async def test_invalid_payout_details_keep_same_step(database, value):
    user, _ = database
    u, c = update(value), context()
    c.user_data["payout_user_id"] = user.id
    assert await scout.payout_details_received(u, c) == PAYOUT_DETAILS
    assert "payout_details" not in c.user_data


@pytest.mark.asyncio
async def test_cancel_payout_does_not_save_details_or_touch_balance(database):
    user, _ = database
    u, c = update(), context()
    c.user_data.update(payout_user_id=user.id, payout_details="89991234567", payout_gross=500)
    assert await scout.cancel_payout(u, c) == ConversationHandler.END
    assert not c.user_data
    saved = await crud.get_user_by_id(user.id)
    assert saved.payout_phone is None and float(saved.balance_available) == 500


@pytest.mark.asyncio
async def test_test_payout_never_stores_details_transfers_or_debits(database, monkeypatch):
    user, _ = database
    u, c = update(data="payout:request"), context()
    assert await scout.payout_request(u, c) == PAYOUT_DETAILS
    u.message.text = "89991234567"
    assert await scout.payout_details_received(u, c) == PAYOUT_CONFIRM
    u.callback_query.data = "payout:confirm:" + c.user_data["payout_key"]
    request = AsyncMock()
    monkeypatch.setattr(scout, "request_payout", request)
    assert await scout.payout_confirmed(u, c) == ConversationHandler.END
    request.assert_not_awaited()
    saved = await crud.get_user_by_id(user.id)
    assert saved.payout_phone is None
    assert float(saved.balance_available) == 500
    assert c.user_data == {}


@pytest.mark.asyncio
async def test_long_buyer_card_has_no_oversized_photo_caption(database):
    user, _ = database
    deal = await draft(user, "🕓" * 2000)
    c = context()
    await buyer._send_card(c.bot, 100, c, deal, buyer._card_caption(deal), None)
    assert "caption" not in c.bot.send_photo.await_args.kwargs
    text = "".join(plain_html(call.kwargs["text"]) if call.kwargs.get("parse_mode") else call.kwargs["text"]
                   for call in c.bot.send_message.await_args_list)
    assert "🕓" * 2000 in text


def test_split_preserves_every_character_and_unicode_budget():
    value = "До встречи\n" + "🕓" * 7000 + " <конец>"
    parts = split_text(value)
    assert "".join(parts) == value
    assert all(telegram_length(part) <= 4000 for part in parts)


@pytest.mark.asyncio
async def test_postgres_schema_upgrade_adds_fields_and_widens_existing_column():
    conn = NS(dialect=NS(name="postgresql"), execute=AsyncMock(), run_sync=AsyncMock(return_value={
        "users": {}, "deals": {"meeting_time": {"type": String(64)}, "district": {"type": String(128)},
                                "rejection_reason": {"type": String(64)}}}))
    await upgrade_schema(conn)
    statements = [str(call.args[0]) for call in conn.execute.await_args_list]
    assert any("meeting_time TYPE TEXT" in s for s in statements)
    assert any("ADD COLUMN scout_nickname" in s for s in statements)
    assert any("ADD COLUMN submitted_at" in s for s in statements)
    assert any("UPDATE deals SET submitted_at" in s for s in statements)
    assert any("rejection_reason TYPE TEXT" in s for s in statements)
    assert not any("DROP" in s or "TRUNCATE" in s for s in statements)


@pytest.mark.asyncio
async def test_schema_upgrade_is_repeatable_when_columns_already_exist():
    conn = NS(dialect=NS(name="postgresql"), execute=AsyncMock(), run_sync=AsyncMock(return_value={
        "users": {c.name:{} for c in User.__table__.columns},
        "moderation_rejection_prompts":{"published":{}},
        "deals": {**{c.name: {} for c in Deal.__table__.columns}, "meeting_time": {"type": Text()}, "district": {"type": Text()},
                  "rejection_reason": {"type": Text()}}}))
    await upgrade_schema(conn)
    assert not any("ALTER TABLE" in str(call.args[0]) for call in conn.execute.await_args_list)


def test_real_libraries_build_application_and_background_retry_job():
    import main
    from sqlalchemy.orm import configure_mappers
    configure_mappers()
    app = main.build_application()
    assert app.job_queue.get_jobs_by_name("moderation_delivery")
    assert PAYOUT_DETAILS in scout.payout_conversation.states
