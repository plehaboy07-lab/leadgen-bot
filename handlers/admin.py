"""
Функционал админ-чата (раздел 6 ТЗ).
Все хендлеры здесь предполагают, что бот добавлен в закрытый чат админов
и слушает callback'и именно из ADMIN_CHAT_ID.
"""

import logging

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

from config import ADMIN_CHAT_ID, BUYER_PLANS, FEED_CHANNEL_ID, PAYMENTS_TEST_MODE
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
        if getattr(query.message, "photo", None) or getattr(query.message, "document", None):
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
            label = (
                "доставка приостановлена"
                if state and state["phase"] in {"paused", "sending"}
                else "карточка отправлена"
                if deal.admin_message_id
                else "карточка не отправлена"
            )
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
    if (
        not deal
        or not deal.submitted_at
        or deal.status not in (DealStatus.PENDING_MODERATION, DealStatus.IN_FEED)
    ):
        await update.effective_message.reply_text("Заявка не найдена, уже рассмотрена или не завершена.")
        return
    delivered = await deliver_moderation(
        context.bot, deal_id, force=True, live=deal.status == DealStatus.IN_FEED
    )
    await update.effective_message.reply_text(
        f"Карточка заявки #{deal_id} отправлена. Используйте кнопки на ней."
        if delivered
        else f"Не удалось повторно отправить заявку #{deal_id}. Если отправка уже идёт — подождите 2 минуты. "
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
    except crud.DuplicateListing as exc:
        await query.message.reply_text(str(exc))
        return
    except ValueError as exc:
        await _decision(query, str(exc))
        return

    from publication import publish

    note = (
        ""
        if await publish(context.bot, deal.id)
        else f"\nКанал не подтверждён. Проверьте /publish {deal.id}."
    )
    await _decision(
        query,
        f"✅ Заявка #{deal.id} одобрена и доступна во внутренней ленте.{note}",
        reply_markup=admin_withdraw_kb(deal.id),
    )


async def mod_reject_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not await _moderator(query):
        return
    deal_id = int(query.data.split(":")[1])
    from database.models import DealStatus

    deal = await crud.get_deal(deal_id)
    if (
        not deal
        or deal.status not in (DealStatus.PENDING_MODERATION, DealStatus.IN_FEED)
        or not deal.submitted_at
    ):
        await _decision(query, "Заявка уже рассмотрена или ещё не отправлена на модерацию.")
        return
    await _request_reason(
        query.message,
        update.effective_user.id,
        deal_id,
        query.message.message_id,
        published=deal.status == DealStatus.IN_FEED,
    )


async def mod_reject_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Старая кнопка «Дорого/Фейк/Мало инфы» больше не сохраняет шаблонную причину.
    await mod_reject_start(update, context)


async def _request_reason(
    message, moderator_id: int, deal_id: int, source_message_id: int, error=None, published=False
):
    try:
        question = await message.reply_text(
            (f"{error}\n\n" if error else "") + "Администраторы, "
            f"напишите полную причину отклонения заявки #{deal_id} "
            f"(до {crud.REJECTION_REASON_MAX_LENGTH} символов) в ответ на это сообщение.\n\n"
            "Скаут получит ваш текст полностью. Для отмены ответьте /cancel.",
            parse_mode="HTML",
            reply_markup=ForceReply(selective=False, input_field_placeholder="Полная причина отказа"),
        )
        await crud.create_rejection_prompt(
            message.chat_id,
            question.message_id,
            moderator_id,
            deal_id,
            source_message_id,
            published=published,
        )
    except Exception:
        logger.exception("Не удалось создать запрос причины для заявки #%s", deal_id)
        await message.reply_text(
            "Не удалось начать ввод причины. Нажмите «Отклонить» ещё раз. Заявка не отклонена."
        )


async def mod_reject_reason_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if (
        not ADMIN_CHAT_ID
        or not message
        or message.chat_id != ADMIN_CHAT_ID
        or not message.reply_to_message
        or not update.effective_user
    ):
        return
    prompt = await crud.get_rejection_prompt(message.chat_id, message.reply_to_message.message_id)
    if not prompt:
        return  # Обычная переписка группы не является причиной отказа.
    moderator_id = update.effective_user.id
    if getattr(update.effective_user, "is_bot", False):
        return
    if prompt.closed:
        await message.reply_text("Этот запрос причины уже закрыт. Сохранённое решение не изменено.")
        return
    text = (message.text or "").strip()
    command = text.split()[0].split("@", 1)[0].lower() if text else ""
    if command == "/cancel":
        await crud.cancel_rejection_prompt(message.chat_id, prompt.message_id, moderator_id)
        await message.reply_text(
            f"Ввод причины для заявки #{prompt.deal_id} отменён. Заявка не отклонена этим действием."
        )
        return
    if not text or text.startswith("/"):
        await _request_reason(
            message, moderator_id, prompt.deal_id, prompt.source_message_id, published=prompt.published
        )
        return
    if len(text) > crud.REJECTION_REASON_MAX_LENGTH:
        await _request_reason(
            message,
            moderator_id,
            prompt.deal_id,
            prompt.source_message_id,
            published=prompt.published,
            error=f"Текст слишком длинный: {len(text)} символов. Сократите до {crud.REJECTION_REASON_MAX_LENGTH}.",
        )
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
            await send_text_parts(
                context.bot,
                scout.telegram_id,
                f"❌ Ваша заявка #{deal.id} отклонена.\n\nПричина отказа:\n{deal.rejection_reason}",
            )
            delivered = True
        except TelegramError:
            logger.warning("Заявка #%s отклонена, но полную причину не удалось доставить скауту.", deal.id)
    if deal.feed_message_id:
        from publication import remove

        if not await remove(context.bot, deal):
            await message.reply_text("Заявка снята из ленты. Удалите публикацию из канала вручную.")
    # Сбой редактирования карточки не отменяет уже записанное решение.
    try:
        await context.bot.edit_message_reply_markup(
            chat_id=ADMIN_CHAT_ID, message_id=prompt.source_message_id, reply_markup=None
        )
    except TelegramError:
        logger.warning("Не удалось убрать кнопки с карточки отклонённой заявки #%s", deal.id)
    await message.reply_text(
        f"❌ Заявка #{deal.id} отклонена. Полная причина отправлена скауту."
        if delivered
        else f"❌ Заявка #{deal.id} отклонена, причина сохранена. Уведомление скауту не доставлено — проверьте доступность его чата."
    )


async def _ads_list(update, context, page=0):
    page = min(max(page, 0), 10000)
    deals = await crud.get_manageable_deals(offset=page * 10)
    rows = []
    for deal in deals[:10]:
        label = "модерация" if deal.status.value == "pending_moderation" else "в ленте"
        title = (deal.model_name or "без модели")[:35]
        rows.append(
            [InlineKeyboardButton(f"#{deal.id} · {label} · {title}", callback_data=f"ad:view:{deal.id}")]
        )
    pager = []
    if page:
        pager.append(InlineKeyboardButton("⬅️", callback_data=f"ads:page:{page - 1}"))
    if len(deals) > 10:
        pager.append(InlineKeyboardButton("➡️", callback_data=f"ads:page:{page + 1}"))
    if pager:
        rows.append(pager)
    await update.effective_message.reply_text(
        f"📋 Управление объявлениями · страница {page + 1}\nВыберите заявку для просмотра или снятия."
        if deals
        else "Нет заявок на модерации или объявлений в ленте.",
        reply_markup=InlineKeyboardMarkup(rows) if rows else None,
    )


async def ads_command(update, context):
    if not ADMIN_CHAT_ID or update.effective_chat.id != ADMIN_CHAT_ID:
        await update.effective_message.reply_text(
            "Управление объявлениями доступно только в группе модерации."
        )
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
        await _decision(
            query,
            f"Заявка #{deal_id} уже закрыта или контакт куплен. Для спорной покупки используйте арбитраж.",
        )
        return
    if action == "view":
        from moderation import moderation_text
        from text_utils import send_text_parts

        keyboard = (
            admin_moderation_kb(deal_id)
            if deal.status == DealStatus.PENDING_MODERATION
            else admin_withdraw_kb(deal_id)
        )
        await send_text_parts(context.bot, ADMIN_CHAT_ID, moderation_text(deal), reply_markup=keyboard)
        return
    if action == "withdraw":
        await _decision(
            query,
            f"Снять заявку #{deal_id}? Она исчезнет из ленты и не сможет быть куплена. История сохранится.",
            reply_markup=admin_withdraw_kb(deal_id, confirm=True),
        )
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
                await context.bot.edit_message_text(
                    chat_id=FEED_CHANNEL_ID,
                    message_id=deal.feed_message_id,
                    text=f"Объявление #{deal_id} снято администратором.",
                    reply_markup=None,
                )
            except TelegramError:
                logger.warning("Заявка #%s снята, но публикацию канала нужно удалить вручную.", deal_id)
                note = "\nПубликацию в канале удалить не удалось — уберите её вручную. Покупка уже заблокирована."
    await _decision(query, f"🗑 Заявка #{deal_id} снята администратором.{note}")
    owner = await crud.get_user_by_id(deal.scout_id)
    if owner:
        try:
            await context.bot.send_message(
                chat_id=owner.telegram_id, text=f"Заявка #{deal_id} снята администратором."
            )
        except TelegramError:
            logger.warning("Скаут недоступен для уведомления о снятии заявки #%s", deal_id)


# --------------------------------------------------------------------------
# Разрешение споров (арбитраж)
# --------------------------------------------------------------------------


async def _notify(bot, tg_id, text):
    try:
        await bot.send_message(chat_id=tg_id, text=text)
    except TelegramError:
        logger.warning("Не удалось доставить уведомление о сохранённом решении.")


async def _resolve(update, context, *, refund, warn=True, fraud=False):
    query = update.callback_query
    if not await _moderator(query):
        return
    deal_id = int(query.data.split(":")[-1])
    if refund:
        deal = await crud.resolve_dispute_refund_buyer(deal_id, warn=warn, moderator=update.effective_user.id)
    else:
        deal = await crud.resolve_dispute_reject_buyer(
            deal_id, fraud=fraud, moderator=update.effective_user.id
        )
    if not deal:
        await _decision(
            query, f"Спор по заявке #{deal_id} уже закрыт или недоступен. Повторных операций нет."
        )
        return
    if refund:
        decision = "В пользу перекупщика"
        buyer_text = (
            "Открытие возвращено на баланс."
            if deal.spent_credit
            else "Покупка по VIP. Платное открытие не списывалось."
        )
        scout_text = (
            "Подтверждена проблема. Начислено предупреждение."
            if warn
            else "Возврат по причине со стороны продавца. Предупреждений нет."
        )
    else:
        decision = "В пользу скаута"
        buyer_text = "Отказ в возврате. Данные признаны верными."
        scout_text = "Решение в вашу пользу. Сумма зачислена на баланс."
    markup = None
    if fraud:
        from cases import kb

        buyer = await crud.get_user_by_id(deal.buyer_id)
        n = buyer.buyer_strikes
        penalty = (
            "Предупреждение."
            if n == 1
            else (
                "Новые покупки ограничены на 7 дней."
                if n == 2
                else "Администратор рассмотрит ограничение доступа."
            )
        )
        buyer_text += f" Подтверждён обман при споре. Нарушений {n}. {penalty}"
        decision += f" Подтверждён обман · {n}. {penalty}"
        if n >= 3:
            markup = kb([("Ограничить новые покупки", f"case:block:{deal_id}")])
    await _decision(query, f"✅ Спор #{deal_id} закрыт. {decision}.", reply_markup=markup)
    for uid, note in ((deal.buyer_id, buyer_text), (deal.scout_id, scout_text)):
        user = await crud.get_user_by_id(uid)
        if user:
            await _notify(context.bot, user.telegram_id, f"Заявка #{deal.id}. {note}")


async def dispute_refund(update, context):
    await _resolve(update, context, refund=True)


async def dispute_reject(update, context):
    await _resolve(update, context, refund=False)


async def payout_done(update, context):
    query = update.callback_query
    if not await _moderator(query):
        return
    action, value = query.data.split(":")
    if action == "payout_done":
        await _decision(
            query,
            "Старая заявка без зафиксированной суммы. Сверьте перевод вручную до новой заявки. Баланс не изменён.",
        )
        return
    if PAYMENTS_TEST_MODE:
        await query.message.reply_text("Тестовый режим. Реальные выплаты отключены.")
        return
    cancel = action == "payout_cancel"
    try:
        result = await crud.finish_payout(int(value), cancel=cancel)
    except ValueError as exc:
        await query.message.reply_text(str(exc))
        return
    if not result:
        await _decision(query, "Эта заявка уже обработана или недоступна.")
        return
    user, order = result
    note = "отменена после сверки, баланс сохранён" if cancel else "подтверждена"
    text = f"Выплата №{order.id} на {order.amount:.2f} ₽ {note}."
    await _decision(query, text)
    await _notify(context.bot, user.telegram_id, text)


async def issues_command(update, context):
    """Ручной повтор только выбранного сообщения, без повторных расчётов."""
    if not ADMIN_CHAT_ID or update.effective_chat.id != ADMIN_CHAT_ID:
        return
    reply = update.effective_message.reply_text
    if not context.args:
        lines = ["Требуют проверки"]
        for d in await crud.pending_notifications():
            if d.dispute_pending:
                lines.append(f"Спор #{d.id} · /issues dispute {d.id}")
            if d.meeting_pending:
                lines.append(f"Ответ скаута #{d.id} · /issues meeting {d.id}")
            if d.contact_pending:
                lines.append(f"Нет подтверждения доставки #{d.id}. Покупателю доступна история.")
            elif d.status.value == "sold" and not d.review_requested:
                lines.append(f"Проверить отправку запроса отзыва #{d.id}.")
        if not PAYMENTS_TEST_MODE:
            for p in await crud.pending_payouts():
                lines.append(f"Выплата №{p.id} · /issues payout {p.id}")
        await reply("\n".join(lines) if len(lines) > 1 else "Нет задержанных уведомлений и выплат.")
        return
    if (
        len(context.args) != 2
        or not context.args[1].isascii()
        or not context.args[1].isdigit()
        or len(context.args[1]) > 9
    ):
        await reply("Используйте /issues для просмотра списка.")
        return
    kind, number = context.args
    if kind == "payout" and not PAYMENTS_TEST_MODE:
        from keyboards import admin_payout_kb

        order = next((p for p in await crud.pending_payouts() if p.id == int(number)), None)
        if order:
            await reply(
                f"Сверьте статус перевода №{order.id} для скаута #{order.user_id} на {order.amount:.2f} ₽. "
                "Не повторяйте перевод. Закройте только после проверки.",
                reply_markup=admin_payout_kb(order.id),
            )
            return
    deal = await crud.get_deal(int(number))
    if kind == "dispute" and deal and deal.dispute_pending:
        from handlers.buyer import notify_dispute

        ok = await notify_dispute(context.bot, deal)
    elif kind == "meeting" and deal and deal.meeting_pending:
        from handlers.scout import notify_meeting

        ok = await notify_meeting(context.bot, deal)
    else:
        await reply("Для этой заявки нет ожидающего сообщения.")
        return
    if not ok:
        await reply("Доставка не удалась. Проверьте права бота.")


# --------------------------------------------------------------------------
# Ручное подтверждение оплаты тарифа (Jump Finance)
# --------------------------------------------------------------------------


async def payment_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.message.chat_id != ADMIN_CHAT_ID:
        return
    if PAYMENTS_TEST_MODE:
        await query.edit_message_text("Тестовый режим. Подтверждение реального платежа отключено.")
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
        await query.edit_message_text(
            query.message.text + "\n\n⚠️ Пробный тариф у байера уже использован — не зачислено."
        )
        return

    if not await crud.apply_buyer_plan(buyer.id, plan_code, external_payment_id=payment_key):
        await _decision(query, "Заявка уже обработана или пробный тариф использован.")
        return
    await _decision(
        query, f"✅ Оплата подтверждена. Тариф {plan['title']} подключён пользователю #{buyer.id}."
    )
    await context.bot.send_message(
        chat_id=buyer.telegram_id,
        text=f"✅ Оплата подтверждена! Тариф «{plan['title']}» подключён.",
    )


async def payment_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if query.message.chat_id != ADMIN_CHAT_ID:
        return
    if PAYMENTS_TEST_MODE:
        await query.edit_message_text("Тестовый режим. Подтверждение реального платежа отключено.")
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
payout_done_callback = CallbackQueryHandler(payout_done, pattern=r"^payout_(done|settle|cancel):\d+$")
administration_callback = CallbackQueryHandler(
    manage_ad, pattern=r"^(ad:(view|withdraw|confirm):\d+|ads:page:\d+)$"
)
