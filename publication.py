"""Внутренняя лента не зависит от доступности дополнительного канала."""

from datetime import timedelta
from telegram.error import TelegramError
from sqlalchemy import select
from database import crud
from database.models import Deal, DealStatus
from config import ADMIN_CHAT_ID, FEED_CHANNEL_ID
from keyboards import open_contact_kb


async def publish(bot, did, manual=False):
    if not FEED_CHANNEL_ID:
        return True
    async with crud.get_session() as session:
        d = await session.get(Deal, did, with_for_update=True)
        if not d or d.status != DealStatus.IN_FEED or not crud.is_moscow_deal(d):
            return False
        if d.feed_message_id:
            return True
        if not manual and d.channel_state != "queued":
            return False
        if (
            d.channel_state == "sending"
            and d.channel_attempt
            and crud.utcnow() - crud.as_utc(d.channel_attempt) < timedelta(minutes=2)
        ):
            return False
        d.channel_state = "sending"
        d.channel_attempt = crud.utcnow()
        await session.commit()
    try:
        msg = await bot.send_message(
            chat_id=FEED_CHANNEL_ID,
            text=(
                f"📱 #{d.id} · {d.model_name}\n🔋 АКБ {d.battery_percent}%\n🛠 {d.defects_description or '—'}\n📍 {d.district}\n💰 {d.price} ₽"
            )[:2000],
            reply_markup=open_contact_kb(d.id),
            disable_web_page_preview=True,
        )
    except TelegramError:
        async with crud.get_session() as session:
            d = await session.get(Deal, did, with_for_update=True)
            d.channel_state = "paused"
            await session.commit()
        return False
    async with crud.get_session() as session:
        d = await session.get(Deal, did, with_for_update=True)
        d.feed_message_id = msg.message_id
        d.channel_state = "sent"
        await session.commit()
    if d.status != DealStatus.IN_FEED:
        await remove(bot, d)
    return True


async def remove(bot, d):
    if FEED_CHANNEL_ID and d.feed_message_id:
        try:
            await bot.delete_message(chat_id=FEED_CHANNEL_ID, message_id=d.feed_message_id)
        except TelegramError:
            try:
                await bot.edit_message_text(
                    chat_id=FEED_CHANNEL_ID,
                    message_id=d.feed_message_id,
                    text=f"Заявка #{d.id} закрыта.",
                    reply_markup=None,
                )
            except TelegramError:
                return False
    return True


async def command(update, context):
    if not ADMIN_CHAT_ID or update.effective_chat.id != ADMIN_CHAT_ID:
        return
    reply = update.effective_message.reply_text
    if not FEED_CHANNEL_ID:
        return await reply("Работает внутренняя лента. Дополнительный канал не настроен.")
    if not context.args:
        async with crud.get_session() as session:
            ids = list(
                await session.scalars(
                    select(Deal.id)
                    .where(Deal.status == DealStatus.IN_FEED, Deal.feed_message_id.is_(None))
                    .order_by(Deal.id.desc())
                    .limit(30)
                )
            )
        return await reply(
            "Без подтверждения в канале · "
            + (", ".join(map(str, ids)) or "нет")
            + ". Сначала проверьте канал на дубли. Для одной заявки /publish 123."
        )
    if (
        len(context.args) == 1
        and context.args[0].isascii()
        and context.args[0].isdigit()
        and len(context.args[0]) < 10
    ):
        ok = await publish(context.bot, int(context.args[0]), True)
        return await reply(
            "Опубликовано или уже было в канале."
            if ok
            else "Не удалось. Проверьте статус, права и ID канала."
        )
    await reply("Используйте /publish или /publish 123.")
