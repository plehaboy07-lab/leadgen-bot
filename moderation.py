"""Карточка с кнопками отправляется первой; ошибки не запускают вечную рассылку."""

import asyncio
import json
import logging

from telegram import InputMediaPhoto

from config import ADMIN_CHAT_ID
from database import crud
from database.models import DealStatus
from delivery_state import claim_delivery, complete_delivery, pause_delivery, record_details_error
from keyboards import admin_moderation_kb, admin_withdraw_kb
from text_utils import split_text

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
        f"⏰ Дата, время, место: {deal.meeting_time or '—'}\n"
        f"☎️ Контакт продавца: {deal.seller_contact}"
    )


async def deliver_moderation(bot, deal_id: int, *, force: bool = False, live=False) -> bool:
    async with _delivery_lock:
        deal = await crud.get_deal(deal_id)
        if not deal or deal.submitted_at is None:
            return False
        if deal.status != (DealStatus.IN_FEED if live else DealStatus.PENDING_MODERATION):
            return True
        if deal.admin_message_id is not None and not force:
            return True
        if not ADMIN_CHAT_ID:
            logger.error("ADMIN_CHAT_ID не настроен; заявка #%s сохранена без отправки", deal.id)
            return False
        # Транзакция завершается ДО сети: после сбоя/перезапуска повторный job
        # не отправляет ту же заявку заново. Ручной повтор — /moderation ID.
        if not await claim_delivery(deal.id, ADMIN_CHAT_ID, force=force, live=live):
            return False
        parts = split_text(("🟢 Уже в ленте.\n" if live else "") + moderation_text(deal))
        try:
            controls = await bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=parts[0],
                reply_markup=admin_withdraw_kb(deal.id) if live else admin_moderation_kb(deal.id),
            )
            await complete_delivery(deal.id, controls.message_id)
        except Exception as exc:
            logger.exception("Доставка заявки #%s приостановлена; автоматических повторов не будет", deal.id)
            try:
                # Не записываем текст исключения: URL запроса может содержать токен.
                await pause_delivery(deal.id, type(exc).__name__)
            except Exception:
                # Ранее сохранённое sending тоже блокирует автоматический повтор.
                logger.exception("Не удалось записать состояние приостановки заявки #%s", deal.id)
            return False

        # Основная карточка уже доставлена и записана. Ошибка дополнительного
        # текста/альбома не удаляет кнопки и не перезапускает отправку всей заявки.
        try:
            for part in parts[1:]:
                await bot.send_message(chat_id=ADMIN_CHAT_ID, text=part)
            photos = json.loads(deal.photo_file_ids) if deal.photo_file_ids else []
            for i in range(0, len(photos), 10):
                chunk = photos[i : i + 10]
                if len(chunk) == 1:
                    await bot.send_photo(chat_id=ADMIN_CHAT_ID, photo=chunk[0])
                else:
                    await bot.send_media_group(
                        chat_id=ADMIN_CHAT_ID, media=[InputMediaPhoto(media=p) for p in chunk]
                    )
        except Exception:
            logger.exception("Карточка #%s доставлена; часть дополнительных данных не отправлена", deal.id)
            try:
                await record_details_error(deal.id)
                await bot.send_message(
                    chat_id=ADMIN_CHAT_ID,
                    text=f"⚠️ Не все подробности/фото заявки #{deal.id} доставлены. "
                    f"Кнопки работают. Для ручной повторной отправки: /moderation {deal.id}",
                )
            except Exception:
                logger.warning("Не удалось сообщить о неполной доставке заявки #%s", deal.id)
        return True
