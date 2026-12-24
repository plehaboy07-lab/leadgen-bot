"""Проверка обязательной подписки до любых пользовательских обработчиков."""

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from config import ADMIN_CHAT_ID, REQUIRED_CHANNEL_ID, REQUIRED_CHANNEL_URL

logger = logging.getLogger(__name__)
CHECK_SUBSCRIPTION = "subscription:check"
PENDING_START = "subscription_pending_start"
ADMIN_ACTIONS = (
    "case:",
    "mod_approve:",
    "mod_reject:",
    "reason:",
    "dispute_refund:",
    "dispute_reject:",
    "payout_done:",
    "payout_settle:",
    "payout_cancel:",
    "pay_ok:",
    "pay_no:",
    "ad:",
    "ads:",
)


def subscription_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📢 Подписаться", url=REQUIRED_CHANNEL_URL)],
            [InlineKeyboardButton("✅ Проверить подписку", callback_data=CHECK_SUBSCRIPTION)],
        ]
    )


def is_subscribed(member) -> bool:
    if member.status == ChatMemberStatus.RESTRICTED:
        return member.is_member
    return member.status in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
        ChatMemberStatus.OWNER,
    )


async def _tell_user(update, context, text, reply_markup=None) -> None:
    """Кнопки из общей ленты не публикуют служебные сообщения в общий чат."""
    try:
        if update.effective_chat and update.effective_chat.type == ChatType.PRIVATE:
            await update.effective_message.reply_text(text, reply_markup=reply_markup)
        else:
            await context.bot.send_message(
                chat_id=update.effective_user.id,
                text=text,
                reply_markup=reply_markup,
            )
    except TelegramError:
        logger.warning("Не удалось отправить пользователю сообщение о проверке подписки.")


async def _resume_after_check(update, context) -> None:
    from database import crud
    from database.models import UserRole
    from handlers.start import start
    from keyboards import buyer_main_menu_kb, scout_main_menu_kb

    pending_args = context.user_data.pop(PENDING_START, None)
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    # Сохраняем реферальный параметр первого /start через экран подписки.
    if not user:
        context.args = pending_args or []
        await start(update, context)
        return
    if pending_args is not None:
        # Диспетчер должен сам завершить прежний FSM через следующий /start.
        # Прямой вызов start из проверки подписки не меняет состояние ConversationHandler.
        context.user_data["subscription_deferred_start_args"] = pending_args
        await _tell_user(
            update, context, "✅ Подписка подтверждена! Отправьте /start, чтобы открыть главное меню."
        )
        return
    markup = None
    if user.role == UserRole.SCOUT and user.scout_nickname:
        markup = scout_main_menu_kb()
    elif user.role == UserRole.BUYER:
        markup = buyer_main_menu_kb()
    await _tell_user(
        update,
        context,
        "✅ Подписка подтверждена! Продолжите с того шага, на котором остановились: "
        "повторите ответ или нажмите нужную кнопку. Для выбора роли — /start.",
        reply_markup=markup,
    )


async def _require_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat = update.effective_chat
    user = update.effective_user
    data = query.data if query and isinstance(query.data, str) else ""
    if chat and ADMIN_CHAT_ID and chat.id == ADMIN_CHAT_ID:
        from config import ADMIN_USER_IDS

        msg = update.message
        command = (((msg.text or "").split() or [""])[0].split("@", 1)[0].lower()) if msg else ""
        if command == "/myid" and user and not user.is_bot:
            return
        if data.startswith(ADMIN_ACTIONS) or (
            msg
            and (msg.reply_to_message or command in {"/ads", "/issues", "/moderation", "/cases", "/publish"})
        ):
            ok = False
            if user and not user.is_bot:
                if ADMIN_USER_IDS:
                    ok = user.id in ADMIN_USER_IDS
                elif chat.type == ChatType.PRIVATE:
                    ok = user.id == chat.id
                else:
                    try:
                        member = await context.bot.get_chat_member(chat_id=chat.id, user_id=user.id)
                        ok = member.status in {"creator", "administrator"}
                    except TelegramError:
                        logger.warning("Не удалось проверить администратора в группе.")
            if not ok:
                note = "Нет прав. Пишите от своего аккаунта. Проверьте /myid и ADMIN_USER_IDS."
                if query:
                    await query.answer(note, show_alert=True)
                elif msg and (
                    command
                    or (
                        msg.reply_to_message
                        and msg.reply_to_message.from_user
                        and msg.reply_to_message.from_user.id == context.bot.id
                    )
                ):
                    await msg.reply_text(note)
                raise ApplicationHandlerStop
            return
    if data.startswith(ADMIN_ACTIONS):
        await query.answer("Решение доступно только в группе модерации.", show_alert=True)
        raise ApplicationHandlerStop
    if query and chat and chat.type != ChatType.PRIVATE and not data.startswith("buy:"):
        raise ApplicationHandlerStop
    if not user or user.is_bot or not update.effective_message:
        raise ApplicationHandlerStop
    text = (update.message.text or "") if update.message else ""
    parts = text.split()
    is_command = bool(
        update.message
        and update.message.entities
        and update.message.entities[0].type == "bot_command"
        and update.message.entities[0].offset == 0
    )
    command = parts[0].split("@", 1)[0].lower() if parts and is_command else ""
    if not query and (not chat or chat.type != ChatType.PRIVATE):
        raise ApplicationHandlerStop
    # Диагностика и отмена ввода остаются доступны при проблемах с каналом.
    if command in {"/version", "/cancel", "/myid"}:
        return
    if command == "/start":
        context.user_data[PENDING_START] = parts[1:]

    try:
        member = await context.bot.get_chat_member(chat_id=REQUIRED_CHANNEL_ID, user_id=user.id)
        subscribed = is_subscribed(member)
    except TelegramError:
        logger.exception("Не удалось проверить подписку на %s", REQUIRED_CHANNEL_ID)
        subscribed = None

    checking = data == CHECK_SUBSCRIPTION
    if subscribed and not checking:
        if command == "/start":
            context.user_data.pop(PENDING_START, None)
        return

    # Запрещённое событие никогда не доходит до FSM/покупок/выплат, даже если
    # Telegram не смог доставить подсказку или ответ на устаревшую кнопку.
    try:
        if query:
            try:
                await query.answer(
                    "Подписка подтверждена"
                    if subscribed
                    else "Проверка временно недоступна. Откройте личный чат с ботом."
                    if subscribed is None
                    else "Подпишитесь на @telehunts и проверьте подписку в личном чате с ботом.",
                    show_alert=not subscribed,
                )
            except TelegramError:
                logger.warning("Не удалось ответить на кнопку проверки подписки.")
        if subscribed:
            await _resume_after_check(update, context)
        else:
            prompt = (
                "Не удалось проверить подписку. Попробуйте ещё раз чуть позже. "
                "Если ошибка повторяется — сообщите администратору."
                if subscribed is None
                else "Чтобы пользоваться ботом, подпишитесь на канал @telehunts.\n\n"
                "После подписки нажмите «✅ Проверить подписку». "
                "Если вы уже подписаны, нажмите эту кнопку ещё раз."
            )
            await _tell_user(update, context, prompt, subscription_keyboard())
    except Exception:
        logger.exception("Не удалось завершить проверку подписки")
        await _tell_user(update, context, "Не удалось завершить проверку. Попробуйте ещё раз чуть позже.")
    finally:
        raise ApplicationHandlerStop


async def require_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await _require_subscription(update, context)
    except ApplicationHandlerStop:
        raise
    except Exception:
        # Application продолжает следующие группы после обычного исключения.
        # Ошибка проверки никогда не должна разрешать бизнес-действие.
        logger.exception("Ошибка ограничения доступа по подписке")
        try:
            if update.effective_user and update.effective_message:
                await _tell_user(
                    update, context, "Не удалось проверить подписку. Попробуйте ещё раз чуть позже."
                )
        finally:
            raise ApplicationHandlerStop
