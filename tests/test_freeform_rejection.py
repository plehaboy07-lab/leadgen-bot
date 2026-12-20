"""Ручной отказ: группы, параллельные модераторы, длинный текст и повторные ответы."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from telegram.error import Forbidden

from database import crud
from database.models import DealStatus, ModerationRejectionPrompt
from handlers import admin
from text_utils import telegram_length
from tests.test_updates import context, draft, update


async def submit(user):
    deal = await draft(user)
    return await crud.submit_deal(deal.id, user.id, "seller")


async def ask(h, factory, deal_id, moderator=501, data=None):
    await h.process(h.callback(data or f"mod_reject:{deal_id}", user_id=moderator,
                               chat_id=12345, chat_type="supergroup"))
    async with factory() as session:
        return (await session.execute(select(ModerationRejectionPrompt).where(
            ModerationRejectionPrompt.deal_id == deal_id,
            ModerationRejectionPrompt.moderator_id == moderator,
        ).order_by(ModerationRejectionPrompt.message_id.desc()))).scalars().first()


async def reply(h, prompt, text, moderator=501, chat_id=12345):
    await h.process(h.message(text, user_id=moderator, chat_id=chat_id, chat_type="supergroup",
                               reply_to_id=prompt.message_id))


def scout_messages(h, scout_id=100):
    return [p for name, p in h.calls if name == "sendMessage" and int(p.get("chat_id", 0)) == scout_id]


@pytest.mark.asyncio
async def test_reject_button_asks_for_manual_reason_and_full_text_reaches_scout(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    h.unavailable = True  # Модераторы работают независимо от подписки канала.
    prompt = await ask(h, factory, deal.id)
    assert prompt and (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION
    query_message = h.outgoing()[-1]
    assert "полную причину" in query_message["text"]
    assert '"force_reply": true' in query_message["reply_markup"]
    reason = "Цена завышена. Добавьте фото <АКБ> & комплекта.\n" + "🛠" * 140
    assert len(reason) <= 200 and len(reason) > 64
    await reply(h, prompt, reason)
    saved = await crud.get_deal(deal.id)
    assert saved.status == DealStatus.REJECTED and saved.rejection_reason == reason
    messages = scout_messages(h)
    assert len(messages) == 1
    assert "".join(p["text"] for p in messages) == f"❌ Ваша заявка #{deal.id} отклонена.\n\nПричина отказа:\n{reason}"
    assert all(telegram_length(p["text"]) <= 4000 and not p.get("parse_mode") for p in messages)
    assert not any(name == "getChatMember" for name, _ in h.calls)


@pytest.mark.asyncio
async def test_same_moderator_can_reject_two_requests_in_reverse_order_to_correct_scouts(database, app_harness):
    first_scout, factory = database
    second_scout = await crud.create_user(200, "other_scout", "Other Scout")
    first, second = await submit(first_scout), await submit(second_scout)
    h = app_harness
    prompt_first = await ask(h, factory, first.id)
    prompt_second = await ask(h, factory, second.id)
    await reply(h, prompt_second, "Причина для второй заявки")
    await reply(h, prompt_first, "Причина для первой заявки")
    assert (await crud.get_deal(first.id)).rejection_reason == "Причина для первой заявки"
    assert (await crud.get_deal(second.id)).rejection_reason == "Причина для второй заявки"
    assert "второй" not in "".join(p["text"] for p in scout_messages(h, 100))
    assert "первой" not in "".join(p["text"] for p in scout_messages(h, 200))


@pytest.mark.asyncio
async def test_other_moderator_reply_does_not_consume_owners_prompt(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id, moderator=501)
    await reply(h, prompt, "Чужой ответ", moderator=502)
    assert (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION
    assert not (await crud.get_rejection_prompt(12345, prompt.message_id)).closed
    await reply(h, prompt, "Ответ владельца", moderator=501)
    assert (await crud.get_deal(deal.id)).rejection_reason == "Ответ владельца"


@pytest.mark.asyncio
async def test_cancel_closes_only_prompt_and_keeps_request_pending(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id)
    await reply(h, prompt, "/cancel")
    assert (await crud.get_rejection_prompt(12345, prompt.message_id)).closed
    assert (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION
    await reply(h, prompt, "Отправлено после отмены")
    assert (await crud.get_deal(deal.id)).rejection_reason is None
    assert scout_messages(h) == []


@pytest.mark.asyncio
async def test_approval_before_reason_prevents_rejection(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id)
    await crud.approve_deal(deal.id)
    await reply(h, prompt, "Слишком поздняя причина")
    assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED
    assert scout_messages(h) == []


@pytest.mark.asyncio
async def test_second_answer_does_not_replace_reason_or_notify_scout_twice(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id)
    await reply(h, prompt, "Первая причина")
    sent = len(scout_messages(h))
    await reply(h, prompt, "Другая причина")
    assert (await crud.get_deal(deal.id)).rejection_reason == "Первая причина"
    assert len(scout_messages(h)) == sent


@pytest.mark.asyncio
async def test_legacy_preset_buttons_open_manual_input_instead_of_rejecting(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id, data=f"reason:{deal.id}:Фейк")
    assert prompt and (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION
    assert (await crud.get_deal(deal.id)).rejection_reason is None
    await reply(h, prompt, "У объявления не совпадает модель и фото")
    assert (await crud.get_deal(deal.id)).rejection_reason == "У объявления не совпадает модель и фото"


@pytest.mark.asyncio
async def test_unrelated_group_messages_and_replies_outside_group_do_not_reject(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id)
    await h.process(h.message("Разговор админов", user_id=501, chat_id=12345, chat_type="supergroup"))
    await reply(h, prompt, "Ответ в другом чате", chat_id=777)
    assert (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION
    assert scout_messages(h) == []


@pytest.mark.asyncio
async def test_prompt_survives_application_restart(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id)
    await h.app.shutdown()
    import main
    h.app = main.build_application()
    async def capture_error(update, context):
        h.errors.append(context.error)
    h.app.add_error_handler(capture_error)
    await h.app.initialize()
    await reply(h, prompt, "Ответ после перезапуска")
    assert (await crud.get_deal(deal.id)).rejection_reason == "Ответ после перезапуска"


@pytest.mark.asyncio
async def test_scout_unavailable_is_reported_without_losing_reason(database):
    scout, _ = database
    deal = await submit(scout)
    await crud.create_rejection_prompt(12345, 900, 100, deal.id, 111)
    u, c = update(text="Подробная причина " * 8, chat_id=12345), context()
    u.message.reply_to_message = NS(message_id=900)
    c.bot.send_message.side_effect = Forbidden("User blocked bot")
    c.bot.edit_message_reply_markup = AsyncMock()
    await admin.mod_reject_reason_message(u, c)
    saved = await crud.get_deal(deal.id)
    assert saved.status == DealStatus.REJECTED and saved.rejection_reason == u.message.text.strip()
    assert "не доставлено" in u.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_two_moderators_on_same_deal_cannot_submit_two_decisions(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    first = await ask(h, factory, deal.id, moderator=501)
    second = await ask(h, factory, deal.id, moderator=502)
    await reply(h, second, "Причина второго модератора", moderator=502)
    await reply(h, first, "Причина первого модератора", moderator=501)
    assert (await crud.get_deal(deal.id)).rejection_reason == "Причина второго модератора"
    assert len(scout_messages(h)) == 1
    assert (await crud.get_rejection_prompt(12345, first.message_id)).closed


@pytest.mark.asyncio
async def test_empty_reason_keeps_request_pending_and_creates_new_reply_prompt(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    first = await ask(h, factory, deal.id)
    await reply(h, first, "  \n  ")
    assert (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION
    async with factory() as session:
        prompts = list((await session.execute(select(ModerationRejectionPrompt).where(
            ModerationRejectionPrompt.deal_id == deal.id))).scalars())
    assert len(prompts) == 2
    assert scout_messages(h) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [199, 200])
async def test_reason_up_to_limit_is_stored_and_delivered_without_truncation(database, app_harness, size):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id)
    reason = "Я" * size
    await reply(h, prompt, reason)
    assert (await crud.get_deal(deal.id)).rejection_reason == reason
    assert "".join(p["text"] for p in scout_messages(h)).endswith(reason)


@pytest.mark.asyncio
async def test_201_characters_are_not_silently_truncated_and_can_be_corrected(database, app_harness):
    scout, factory = database
    deal = await submit(scout)
    h = app_harness
    prompt = await ask(h, factory, deal.id)
    await reply(h, prompt, "Я" * 201)
    saved = await crud.get_deal(deal.id)
    assert saved.status == DealStatus.PENDING_MODERATION and saved.rejection_reason is None
    assert scout_messages(h) == []
    assert "201" in h.outgoing()[-1]["text"] and "200" in h.outgoing()[-1]["text"]
    async with factory() as session:
        latest = (await session.execute(select(ModerationRejectionPrompt).where(
            ModerationRejectionPrompt.deal_id == deal.id,
        ).order_by(ModerationRejectionPrompt.message_id.desc()))).scalars().first()
    await reply(h, latest, "Исправленная причина")
    assert (await crud.get_deal(deal.id)).rejection_reason == "Исправленная причина"


@pytest.mark.asyncio
async def test_backend_also_refuses_reason_above_limit(database):
    scout, _ = database
    deal = await submit(scout)
    await crud.create_rejection_prompt(12345, 900, 100, deal.id, 111)
    with pytest.raises(ValueError, match="200"):
        await crud.reject_deal_from_prompt(12345, 900, 100, "Я" * 201)
    assert (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION
    assert not (await crud.get_rejection_prompt(12345, 900)).closed
