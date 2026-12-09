"""Доставка анкет: полный текст отдельно от фото, очередь хранится в PostgreSQL."""
import asyncio
import json
import logging

from telegram import InputMediaPhoto

from config import ADMIN_CHAT_ID
from database import crud
from database.models import DealStatus
from keyboards import admin_moderation_kb
from text_utils import send_text_parts

logger = logging.getLogger(__name__)
_delivery_lock = asyncio.Lock()


def moderation_text(deal) -> str:
    return (
        f"🆕 Новая заявка #{deal.id}\n\n"
        f"📱 Модель: {deal.model_name}\n"
        f"🔋 АКБ: {deal.battery_percent}%\n"
        f"🛠 Дефекты/комплект: {deal.defects_description}\n"
        f"📍 Район: {deal.district}\n"
        f"💰 Цена: {deal.price} руб.\n"
        f"👤 Скаут представился как: {deal.scout_name_used or '—'}\n"
        f"⏰ Время и место встречи: {deal.meeting_time or '—'}\n"
        f"☎️ Контакт продавца: {deal.seller_contact}"
    )


async def deliver_moderation(bot, deal_id: int) -> bool:
    # В одном polling-процессе синхронизирует обработчик анкеты и фоновую доставку.
    async with _delivery_lock:
        deal = await crud.get_deal(deal_id)
        if not deal or deal.submitted_at is None:
            return False
        if deal.admin_message_id is not None or deal.status != DealStatus.PENDING_MODERATION:
            return True
        try:
            if not ADMIN_CHAT_ID:
                raise ValueError("ADMIN_CHAT_ID не настроен")
            photos = json.loads(deal.photo_file_ids) if deal.photo_file_ids else []
            for i in range(0, len(photos), 10):
                chunk = photos[i:i + 10]
                if len(chunk) == 1:
                    await bot.send_photo(chat_id=ADMIN_CHAT_ID, photo=chunk[0])
                else:
                    await bot.send_media_group(chat_id=ADMIN_CHAT_ID, media=[InputMediaPhoto(media=p) for p in chunk])
            await send_text_parts(bot, ADMIN_CHAT_ID, moderation_text(deal))
            controls = await bot.send_message(
                chat_id=ADMIN_CHAT_ID, text=f"Решение по заявке #{deal.id}:",
                reply_markup=admin_moderation_kb(deal.id),
            )
            await crud.set_admin_message_id(deal.id, controls.message_id)
            return True
        except Exception:
            # Заявка уже сохранена. Ошибка доставки не возвращает пользователя к вводу контакта.
            logger.exception("Заявка #%s сохранена, доставка модератору будет повторена", deal.id)
            return False
