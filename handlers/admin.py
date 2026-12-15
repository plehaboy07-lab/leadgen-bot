"""
Функционал админ-чата (раздел 6 ТЗ).
Все хендлеры здесь предполагают, что бот добавлен в закрытый чат админов
и слушает callback'и именно из ADMIN_CHAT_ID.
"""
import logging
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

from config import ADMIN_CHAT_ID, BUYER_PLANS, FEED_CHANNEL_ID
from database import crud
from keyboards import admin_moderation_kb, admin_withdraw_kb
from text_utils import send_text_parts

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


async def _decision(query, text: str, reply_markup=None) -> None:
    try:
        if query.message.photo:
            await query.edit_message_caption(caption=text, reply_markup=reply_markup)
        else:
            await query.edit_message_text(text, reply_markup=reply_markup)
    except TelegramError:
        logger.warning("Решение сохранено, но не удалось обновить сообщение модерации.")
        try:
            await query.message.reply_text(text, reply_markup=reply_markup)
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
    await _decision(query, f"✅ Заявка #{deal.id} одобрена и доступна во внутренней ленте.{note}",
                    reply_markup=admin_withdraw_kb(deal.id))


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
    await _request_reason(query.message, update.effective_user.id, deal_id, query.message.message_id)


async def mod_reject_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Старая кнопка «Дорого/Фейк/Мало инфы» больше не сохраняет шаблонную причину.
    await mod_reject_start(update, context)


async def _request_reason(message, moderator_id: int, deal_id: int, source_message_id: int, error=None):
    try:
        question = await message.reply_text(
            (f"{error}\n\n" if error else "")
            + f'<a href="tg://user?id={moderator_id}">Модератор</a>, '
            f"напишите полную причину отклонения заявки #{deal_id} "
            f"(до {crud.REJECTION_REASON_MAX_LENGTH} символов) в ответ на это сообщение.\n\n"
            "Скаут получит ваш текст полностью. Для отмены ответьте /cancel.",
            parse_mode="HTML",
            reply_markup=ForceReply(selective=True, input_field_placeholder="Полная причина отказа"),
        )
        await crud.create_rejection_prompt(message.chat_id, question.message_id, moderator_id,
                                           deal_id, source_message_id)
    except Exception:
        logger.exception("Не удалось создать запрос причины для заявки #%s", deal_id)
        await message.reply_text("Не удалось начать ввод причины. Нажмите «Отклонить» ещё раз. Заявка не отклонена.")


async def mod_reject_reason_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if (not ADMIN_CHAT_ID or not message or message.chat_id != ADMIN_CHAT_ID
            or not message.reply_to_message or not update.effective_user):
        return
    prompt = await crud.get_rejection_prompt(message.chat_id, message.reply_to_message.message_id)
    if not prompt:
        return  # Обычная переписка группы не является причиной отказа.
    moderator_id = update.effective_user.id
    if prompt.moderator_id != moderator_id or getattr(update.effective_user, "is_bot", False):
        await message.reply_text("Ответить должен тот модератор, который нажал «Отклонить», от своего аккаунта. "
                                 "Для своей заявки нажмите её кнопку «Отклонить».")
        return
    if prompt.closed:
        await message.reply_text("Этот запрос причины уже закрыт. Сохранённое решение не изменено.")
        return
    text = (message.text or "").strip()
    command = text.split()[0].split("@", 1)[0].lower() if text else ""
    if command == "/cancel":
        await crud.cancel_rejection_prompt(message.chat_id, prompt.message_id, moderator_id)
        await message.reply_text(f"Ввод причины для заявки #{prompt.deal_id} отменён. Заявка не отклонена этим действием.")
        return
    if not text or text.startswith("/"):
        await _request_reason(message, moderator_id, prompt.deal_id, prompt.source_message_id)
        return
    if len(text) > crud.REJECTION_REASON_MAX_LENGTH:
        await _request_reason(message, moderator_id, prompt.deal_id, prompt.source_message_id,
                              error=f"Текст слишком длинный: {len(text)} символов. Сократите до {crud.REJECTION_REASON_MAX_LENGTH}.")
        return
    try:
        deal = await crud.reject_deal_from_prompt(message.chat_id, prompt.message_id, moderator_id, text)
    except ValueError as exc:
        await message.reply_text(str(exc))
        return

    scout = await crud.get_user_by_id(deal.scout_id)
    delivered = False
    if scout:
        try:
            await send_text_parts(context.bot, scout.telegram_id,
                                  f"❌ Ваша заявка #{deal.id} отклонена.\n\nПричина отказа:\n{deal.rejection_reason}")
            delivered = True
        except TelegramError:
            logger.warning("Заявка #%s отклонена, но полную причину не удалось доставить скауту.", deal.id)
    # Сбой редактирования карточки не отменяет уже записанное решение.
    try:
        await context.bot.edit_message_reply_markup(chat_id=ADMIN_CHAT_ID,
                                                    message_id=prompt.source_message_id, reply_markup=None)
    except TelegramError:
        logger.warning("Не удалось убрать кнопки с карточки отклонённой заявки #%s", deal.id)
    await message.reply_text(
        f"❌ Заявка #{deal.id} отклонена. Полная причина отправлена скауту." if delivered else
        f"❌ Заявка #{deal.id} отклонена, причина сохранена. Уведомление скауту не доставлено — проверьте доступность его чата."
    )


async def _ads_list(update, context, page=0):
    page = min(max(page, 0), 10000)
    deals = await crud.get_manageable_deals(offset=page * 10)
    rows = []
    for deal in deals[:10]:
        label = "модерация" if deal.status.value == "pending_moderation" else "в ленте"
        title = (deal.model_name or "без модели")[:35]
        rows.append([InlineKeyboardButton(f"#{deal.id} · {label} · {title}", callback_data=f"ad:view:{deal.id}")])
    pager = []
    if page:
        pager.append(InlineKeyboardButton("⬅️", callback_data=f"ads:page:{page-1}"))
    if len(deals) > 10:
        pager.append(InlineKeyboardButton("➡️", callback_data=f"ads:page:{page+1}"))
    if pager:
        rows.append(pager)
    await update.effective_message.reply_text(
        f"📋 Управление объявлениями · страница {page+1}\nВыберите заявку для просмотра или снятия."
        if deals else "Нет заявок на модерации или объявлений в ленте.",
        reply_markup=InlineKeyboardMarkup(rows) if rows else None,
    )


async def ads_command(update, context):
    if not ADMIN_CHAT_ID or update.effective_chat.id != ADMIN_CHAT_ID:
        await update.effective_message.reply_text("Управление объявлениями доступно только в группе модерации.")
        return
    await _ads_list(update, context)


async def manage_ad(update, context):
    query = update.callback_query
    if not await _moderator(query):
        return
    parts = query.data.split(":")
    if parts[0] == "ads":
        await _ads_list(update, context, int(parts[2]))
        return
    action, deal_id = parts[1], int(parts[2])
    deal = await crud.get_deal(deal_id)
    if not deal or not deal.submitted_at:
        await _decision(query, "Заявка не найдена.")
        return
    from database.models import DealStatus
    if deal.status not in {DealStatus.PENDING_MODERATION, DealStatus.IN_FEED}:
        await _decision(query, f"Заявка #{deal_id} уже закрыта или контакт куплен. Для спорной покупки используйте арбитраж.")
        return
    if action == "view":
        from moderation import moderation_text
        from text_utils import send_text_parts
        keyboard = admin_moderation_kb(deal_id) if deal.status == DealStatus.PENDING_MODERATION else admin_withdraw_kb(deal_id)
        await send_text_parts(context.bot, ADMIN_CHAT_ID, moderation_text(deal), reply_markup=keyboard)
        return
    if action == "withdraw":
        await _decision(query, f"Снять заявку #{deal_id}? Она исчезнет из ленты и не сможет быть куплена. История сохранится.",
                        reply_markup=admin_withdraw_kb(deal_id, confirm=True))
        return
    try:
        deal = await crud.withdraw_deal(deal_id, update.effective_user.id)
    except ValueError as exc:
        await _decision(query, str(exc))
        return
    note = ""
    if FEED_CHANNEL_ID and deal.feed_message_id:
        try:
            await context.bot.delete_message(chat_id=FEED_CHANNEL_ID, message_id=deal.feed_message_id)
        except TelegramError:
            try:
                await context.bot.edit_message_text(chat_id=FEED_CHANNEL_ID, message_id=deal.feed_message_id,
                                                     text=f"Объявление #{deal_id} снято администратором.", reply_markup=None)
            except TelegramError:
                logger.warning("Заявка #%s снята, но публикацию канала нужно удалить вручную.", deal_id)
                note = "\nПубликацию в канале удалить не удалось — уберите её вручную. Покупка уже заблокирована."
    await _decision(query, f"🗑 Заявка #{deal_id} снята администратором.{note}")
    owner = await crud.get_user_by_id(deal.scout_id)
    if owner:
        try:
            await context.bot.send_message(chat_id=owner.telegram_id, text=f"Заявка #{deal_id} снята администратором.")
        except TelegramError:
            logger.warning("Скаут недоступен для уведомления о снятии заявки #%s", deal_id)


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
administration_callback = CallbackQueryHandler(manage_ad, pattern=r"^(ad:(view|withdraw|confirm):\d+|ads:page:\d+)$")
