"""Редактирование собственных данных без повторной регистрации и без реквизитов."""
from telegram.error import TelegramError
from telegram.ext import ConversationHandler

from database import crud
from database.models import PaymentType, UserRole
from keyboards import AVAILABLE_CITIES, back_menu_kb, city_choice_kb, payment_type_kb, profile_kb
from states import PROFILE_CITY, PROFILE_MENU, PROFILE_NICKNAME, PROFILE_PAYMENT


async def show_profile(update, context):
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except TelegramError:
            pass
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user:
        await update.effective_message.reply_text("Начните регистрацию командой /start.")
        return ConversationHandler.END
    labels = {PaymentType.BIWEEKLY: "Выплата 1 раз в месяц", PaymentType.SELF_EMPLOYED: "Самозанятость"}
    text = (f"✏️ Мой профиль\n\nНикнейм: {user.scout_nickname or 'не указан'}\n"
            f"Город: {user.city or 'не выбран'}\n")
    if user.role == UserRole.SCOUT:
        text += f"Тип выплат: {labels.get(user.payment_type, 'не выбран')}\n"
    await update.effective_message.reply_text(text, reply_markup=profile_kb(user.role == UserRole.SCOUT))
    return PROFILE_MENU


async def edit_field(update, context):
    query = update.callback_query
    await query.answer()
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user:
        return ConversationHandler.END
    field = query.data.split(":", 1)[1]
    if field == "nickname":
        await query.message.reply_text("Введите новый никнейм (от 1 до 128 символов):", reply_markup=back_menu_kb())
        return PROFILE_NICKNAME
    if field == "city":
        await query.message.reply_text("Выберите новый город:", reply_markup=city_choice_kb("profile_city", "profile:menu"))
        return PROFILE_CITY
    if field == "payment" and user.role == UserRole.SCOUT:
        await query.message.reply_text("Выберите тип выплат. Изменение действует для следующих начислений. "
                                       "Выбор в боте не оформляет самозанятость в ФНС:",
                                       reply_markup=payment_type_kb("profile_payment", "profile:menu"))
        return PROFILE_PAYMENT
    return await show_profile(update, context)


async def save_nickname(update, context):
    value = update.message.text.strip()
    if not value or len(value) > 128:
        await update.message.reply_text("Введите никнейм от 1 до 128 символов.")
        return PROFILE_NICKNAME
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    await crud.set_scout_nickname(user.id, value)
    await update.message.reply_text("✅ Никнейм изменён.")
    return await show_profile(update, context)


async def save_city(update, context):
    query = update.callback_query
    await query.answer()
    city = query.data.split(":", 1)[1]
    if city not in AVAILABLE_CITIES:
        await query.message.reply_text("Выберите город кнопкой из списка.")
        return PROFILE_CITY
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    await crud.set_city(user.id, city)
    await query.message.reply_text("✅ Город изменён. Ранее поданные заявки сохраняют прежний город.")
    return await show_profile(update, context)


async def save_payment(update, context):
    query = update.callback_query
    await query.answer()
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user or user.role != UserRole.SCOUT:
        return ConversationHandler.END
    try:
        payment_type = PaymentType(query.data.split(":", 1)[1])
    except ValueError:
        await query.message.reply_text("Выберите тип выплат кнопкой из списка.")
        return PROFILE_PAYMENT
    await crud.set_payment_type(user.id, payment_type)
    await query.message.reply_text("✅ Тип выплат изменён. Уже начисленный баланс не пересчитывается.")
    return await show_profile(update, context)
