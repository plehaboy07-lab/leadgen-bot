"""
Функционал админ-чата (раздел 6 ТЗ).
Все хендлеры здесь предполагают, что бот добавлен в закрытый чат админов
и слушает callback'и именно из ADMIN_CHAT_ID.
"""
import logging
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

from config import ADMIN_CHAT_ID, BUYER_PLANS, FEED_CHANNEL_ID
from database import crud
from keyboards import admin_reject_reason_kb

logger = logging.getLogger(__name__)


async def _answer(query, text=None, *, show_alert=False) -> None:
    try:
        await query.answer(text, show_alert=show_alert)
    except TelegramError:
        # Подтверждение нажатия не определяет, можно ли сохранить решение.
        logger.warning("Не удалось подтвердить нажатие кнопки; проверка чата и обработка продолжаются.")


async def _moderator(query) -> bool:
    if not ADMIN_CHAT_ID or query.message.chat_id != ADMIN_CHAT_ID:
        await _answer(query, "Решение доступно только в чате администраторов.", show_alert=True)
        return False
    await _answer(query)
    return True


async def _decision(query, text: str) -> None:
    try:
        if query.message.photo:
            await query.edit_message_caption(caption=text, reply_markup=None)
        else:
            await query.edit_message_text(text, reply_markup=None)
    except TelegramError:
        logger.warning("Решение сохранено, но не удалось обновить сообщение модерации.")
        try:
            await query.message.reply_text(text)
        except TelegramError:
            logger.warning("Не удалось доставить подтверждение сохранённого решения.")


async def moderation_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Просмотр очереди и явный ручной повтор без массовой рассылки."""
    if not ADMIN_CHAT_ID or update.effective_chat.id != ADMIN_CHAT_ID:
        await update.effective_message.reply_text("Команда доступна только в группе модерации.")
        return
    from delivery_state import get_delivery_state, list_pending_moderation
    from moderation import deliver_moderation

    if not context.args:
        deals = await list_pending_moderation()
        lines = ["Ожидают решения (до 10 старейших заявок):"]
        if not deals:
            lines.append("Очередь пуста.")
        for deal in deals:
            state = await get_delivery_state(deal.id)
            label = ("доставка приостановлена" if state and state["phase"] in {"paused", "sending"}
                     else "карточка отправлена" if deal.admin_message_id else "карточка не отправлена")
            lines.append(f"#{deal.id}: {label}. Открыть: /moderation {deal.id}")
        lines.append("Команда с номером повторно отправляет только одну выбранную заявку.")
        await update.effective_message.reply_text("\n".join(lines))
        return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Формат: /moderation или /moderation 4")
        return
    deal_id = int(context.args[0])
    from database.models import DealStatus
    deal = await crud.get_deal(deal_id)
    if not deal or not deal.submitted_at or deal.status != DealStatus.PENDING_MODERATION:
        await update.effective_message.reply_text("Заявка не найдена, уже рассмотрена или не завершена.")
        return
    delivered = await deliver_moderation(context.bot, deal_id, force=True)
    await update.effective_message.reply_text(
        f"Карточка заявки #{deal_id} отправлена. Используйте кнопки на ней." if delivered else
        f"Не удалось повторно отправить заявку #{deal_id}. Если отправка уже идёт — подождите 2 минуты. "
        "Проверьте свежие Deploy Logs. Автоматической повторной рассылки нет."
    )


# --------------------------------------------------------------------------
# Модерация новых заявок
# --------------------------------------------------------------------------

async def mod_approve(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _moderator(query):
        return
    deal_id = int(query.data.split(":")[1])

    try:
        deal = await crud.approve_deal(deal_id)
    except ValueError as exc:
        await _decision(query, str(exc))
        return

    # Публикуем карточку БЕЗ контактов в ленту байеров (отдельный канал)
    text = (
        f"📱 Модель: {deal.model_name}\n"
        f"🔋 АКБ: {deal.battery_percent}%\n"
        f"🛠 Состояние/Комплект: {deal.defects_description}\n"
        f"📍 Район: {deal.district}\n"
        f"💰 Цена: {deal.price} руб."
    )
    from keyboards import open_contact_kb
    note = ""
    if FEED_CHANNEL_ID:
        try:
            msg = await context.bot.send_message(chat_id=FEED_CHANNEL_ID, text=text, reply_markup=open_contact_kb(deal.id))
            await crud.set_feed_message_id(deal.id, msg.message_id)
        except TelegramError:
            logger.exception("Заявка #%s одобрена, публикация в дополнительный канал не удалась", deal.id)
            note = "\nВ дополнительный канал отправить не удалось — проверьте права бота."
    await _decision(query, f"✅ Заявка #{deal.id} одобрена и доступна во внутренней ленте.{note}")


async def mod_reject_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _moderator(query):
        return
    deal_id = int(query.data.split(":")[1])
    from database.models import DealStatus
    deal = await crud.get_deal(deal_id)
    if not deal or deal.status != DealStatus.PENDING_MODERATION or not deal.submitted_at:
        await _decision(query, "Заявка уже рассмотрена или ещё не отправлена на модерацию.")
        return
    try:
        await query.edit_message_reply_markup(reply_markup=admin_reject_reason_kb(deal_id))
    except TelegramError:
        await query.message.reply_text(
            f"Выберите причину отклонения заявки #{deal_id}:",
            reply_markup=admin_reject_reason_kb(deal_id),
        )


async def mod_reject_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _moderator(query):
        return
    _, deal_id_str, reason = query.data.split(":")
    deal_id = int(deal_id_str)

    try:
        deal = await crud.reject_deal(deal_id, reason)
    except ValueError as exc:
        await _decision(query, str(exc))
        return
    await _decision(query, f"❌ Заявка #{deal.id} отклонена. Причина: {reason}")

    scout = await crud.get_user_by_id(deal.scout_id)
    try:
        await context.bot.send_message(chat_id=scout.telegram_id, text=f"❌ Ваша заявка #{deal.id} отклонена.\nПричина: {reason}")
    except TelegramError:
        logger.warning("Отклонение #%s сохранено, но скаут недоступен для уведомления.", deal.id)


# --------------------------------------------------------------------------
# Разрешение споров (арбитраж)
# --------------------------------------------------------------------------

async def dispute_refund(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    deal_id = int(query.data.split(":")[1])

    deal = await crud.resolve_dispute_refund_buyer(deal_id)
    await query.edit_message_text(query.message.text + "\n\n✅ Решение: возврат байеру. Холд скаута сгорел.")

    buyer = await crud.get_user_by_id(deal.buyer_id)
    scout = await crud.get_user_by_id(deal.scout_id)
    await context.bot.send_message(
        chat_id=buyer.telegram_id,
        text=f"По заявке #{deal.id} принято решение в вашу пользу. Открытие контакта возвращено на баланс.",
    )
    await context.bot.send_message(
        chat_id=scout.telegram_id,
        text=f"⚠️ По заявке #{deal.id} подтверждена проблема. Вам начислено предупреждение.",
    )


async def dispute_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    deal_id = int(query.data.split(":")[1])

    deal = await crud.resolve_dispute_reject_buyer(deal_id)
    await query.edit_message_text(query.message.text + "\n\n✅ Решение: лид был верным. Скауту начислены деньги.")

    buyer = await crud.get_user_by_id(deal.buyer_id)
    scout = await crud.get_user_by_id(deal.scout_id)
    await context.bot.send_message(
        chat_id=buyer.telegram_id,
        text=f"По заявке #{deal.id} спор решён не в вашу пользу — лид был признан верным.",
    )
    await context.bot.send_message(
        chat_id=scout.telegram_id,
        text=f"✅ Спор по заявке #{deal.id} решён в вашу пользу. Холд разморожен.",
    )


# --------------------------------------------------------------------------
# Выплаты
# --------------------------------------------------------------------------

async def payout_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = int(query.data.split(":")[1])

    user = await crud.mark_payout_done(user_id)
    await query.edit_message_text(query.message.text + "\n\n✅ Выплачено.")
    await context.bot.send_message(
        chat_id=user.telegram_id, text="💸 Выплата произведена. Баланс к выводу обнулён."
    )


# --------------------------------------------------------------------------
# Ручное подтверждение оплаты тарифа (Jump Finance)
# --------------------------------------------------------------------------

async def payment_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.message.chat_id != ADMIN_CHAT_ID:
        return
    _, buyer_id_str, plan_code_str = query.data.split(":")
    from database.models import BuyerPlanCode
    plan_code = BuyerPlanCode(plan_code_str)
    plan = BUYER_PLANS[plan_code.value]
    buyer = await crud.get_user_by_id(int(buyer_id_str))

    # Ключ = id этого сообщения: повторное нажатие не зачислит тариф дважды
    payment_key = f"manual:{query.message.chat_id}:{query.message.message_id}"
    if await crud.is_payment_processed(payment_key):
        await query.edit_message_reply_markup(reply_markup=None)
        return
    if plan_code == BuyerPlanCode.TRIAL and buyer.used_trial:
        await query.edit_message_text(query.message.text + "\n\n⚠️ Пробный тариф у байера уже использован — не зачислено.")
        return

    await crud.apply_buyer_plan(buyer.id, plan_code, external_payment_id=payment_key)
    await query.edit_message_text(query.message.text + "\n\n✅ Оплата подтверждена, тариф подключён.")
    await context.bot.send_message(
        chat_id=buyer.telegram_id,
        text=f"✅ Оплата подтверждена! Тариф «{plan['title']}» подключён.",
    )


async def payment_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.message.chat_id != ADMIN_CHAT_ID:
        return
    _, buyer_id_str, plan_code_str = query.data.split(":")
    buyer = await crud.get_user_by_id(int(buyer_id_str))
    await query.edit_message_text(query.message.text + "\n\n❌ Оплата не найдена.")
    await context.bot.send_message(
        chat_id=buyer.telegram_id,
        text="Мы не нашли вашу оплату. Если вы оплатили — напишите в «🆘 Поддержка / Спор» и приложите чек.",
    )


payment_confirm_callback = CallbackQueryHandler(payment_confirm, pattern=r"^pay_ok:\d+:")
payment_reject_callback = CallbackQueryHandler(payment_reject, pattern=r"^pay_no:\d+:")
mod_approve_callback = CallbackQueryHandler(mod_approve, pattern=r"^mod_approve:\d+$")
mod_reject_start_callback = CallbackQueryHandler(mod_reject_start, pattern=r"^mod_reject:\d+$")
mod_reject_reason_callback = CallbackQueryHandler(mod_reject_reason, pattern=r"^reason:\d+:")
dispute_refund_callback = CallbackQueryHandler(dispute_refund, pattern=r"^dispute_refund:\d+$")
dispute_reject_callback = CallbackQueryHandler(dispute_reject, pattern=r"^dispute_reject:\d+$")
payout_done_callback = CallbackQueryHandler(payout_done, pattern=r"^payout_done:\d+$")
