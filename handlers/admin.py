"""
Функционал админ-чата (раздел 6 ТЗ).
Все хендлеры здесь предполагают, что бот добавлен в закрытый чат админов
и слушает callback'и именно из ADMIN_CHAT_ID.
"""
from telegram import Update
from telegram.ext import CallbackQueryHandler, ContextTypes

from config import ADMIN_CHAT_ID, BUYER_PLANS, FEED_CHANNEL_ID
from database import crud
from keyboards import admin_reject_reason_kb
from handlers.access import admin_only


# --------------------------------------------------------------------------
# Модерация новых заявок
# --------------------------------------------------------------------------

@admin_only
async def mod_approve(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    deal_id = int(query.data.split(":")[1])

    deal = await crud.approve_deal(deal_id)

    # Публикуем карточку БЕЗ контактов в ленту байеров (отдельный канал)
    text = (
        f"📱 Модель: {deal.model_name}\n"
        f"🔋 АКБ: {deal.battery_percent}%\n"
        f"🛠 Состояние/Комплект: {deal.defects_description}\n"
        f"📍 Район: {deal.district}\n"
        f"💰 Цена: {deal.price} руб."
    )
    from keyboards import open_contact_kb
    if FEED_CHANNEL_ID:
        msg = await context.bot.send_message(
            chat_id=FEED_CHANNEL_ID, text=text, reply_markup=open_contact_kb(deal.id)
        )
        await crud.set_feed_message_id(deal.id, msg.message_id)

    await query.edit_message_text(query.message.text + "\n\n✅ Одобрено и опубликовано в ленте.")


@admin_only
async def mod_reject_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    deal_id = int(query.data.split(":")[1])
    await query.edit_message_reply_markup(reply_markup=admin_reject_reason_kb(deal_id))


@admin_only
async def mod_reject_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    _, deal_id_str, reason = query.data.split(":")
    deal_id = int(deal_id_str)

    deal = await crud.reject_deal(deal_id, reason)
    await query.edit_message_text(query.message.text + f"\n\n❌ Отклонено. Причина: {reason}")

    scout = await crud.get_user_by_id(deal.scout_id)
    await context.bot.send_message(
        chat_id=scout.telegram_id,
        text=f"❌ Ваша заявка #{deal.id} отклонена.\nПричина: {reason}",
    )


# --------------------------------------------------------------------------
# Разрешение споров (арбитраж)
# --------------------------------------------------------------------------

@admin_only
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


@admin_only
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

@admin_only
async def payout_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    user_id = int(query.data.split(":")[1])
    amount = int(query.data.split(":")[2]) / 100

    payment_key = f"manual-payout:{query.message.chat_id}:{query.message.message_id}"
    user = await crud.mark_payout_done(user_id, amount=amount, external_payment_id=payment_key)
    await query.edit_message_text(query.message.text + "\n\n✅ Выплачено.")
    await context.bot.send_message(
        chat_id=user.telegram_id, text=f"💸 Администратор подтвердил выплату {amount:.2f}₽."
    )


# --------------------------------------------------------------------------
# Ручное подтверждение оплаты тарифа (Jump Finance)
# --------------------------------------------------------------------------

@admin_only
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


@admin_only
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
payout_done_callback = CallbackQueryHandler(payout_done, pattern=r"^payout_done:\d+:\d+$")
