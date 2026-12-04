"""Проверки доступа для callback-кнопок и меню."""
from functools import wraps

from config import ADMIN_CHAT_ID
from database import crud
from database.models import UserRole


def admin_only(callback):
    @wraps(callback)
    async def wrapped(update, context):
        if not ADMIN_CHAT_ID or not update.effective_chat or update.effective_chat.id != ADMIN_CHAT_ID:
            if update.callback_query:
                await update.callback_query.answer("Доступ только из чата администраторов.", show_alert=True)
            return
        return await callback(update, context)
    return wrapped


def buyer_only(callback):
    @wraps(callback)
    async def wrapped(update, context):
        user = await crud.get_user_by_tg_id(update.effective_user.id)
        if not user or user.role != UserRole.BUYER:
            if update.callback_query:
                await update.callback_query.answer("Сначала выберите роль перекупщика через /start.", show_alert=True)
            else:
                await update.effective_message.reply_text("Сначала выберите роль перекупщика через /start.")
            from telegram.ext import ConversationHandler
            return ConversationHandler.END
        return await callback(update, context)
    return wrapped
