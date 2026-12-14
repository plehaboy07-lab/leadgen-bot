"""
Точка входа: /start, выбор роли, города, типа выплат, регистрация скаута/байера.
"""
from telegram import Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from database import crud
from config import ACTIVE_CITY
from database.models import PaymentType, UserRole
from keyboards import back_menu_kb, buyer_main_menu_kb, city_choice_kb, payment_type_kb, role_choice_kb, scout_main_menu_kb
from states import CITY_SELECT, PAYMENT_TYPE_SELECT, SCOUT_REG_NICKNAME, ROLE_SELECT

UD_PENDING_ROLE = "pending_role"
REGISTRATION_FLOW_VERSION = "profile-navigation-v4"

SELFEMPLOYED_TEXT = (
    "⚡️ <b>Самозанятость</b>\n\n"
    "Этот выбор задаёт условия выплат и бонусов в боте. "
    "Сам по себе выбор кнопки не регистрирует вас в ФНС и не подтверждает налоговый статус.\n\n"
    "Тип выплат можно изменить в любой момент: «✏️ Мой профиль → Изменить тип выплат»."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    tg_user = update.effective_user
    user = await crud.get_user_by_tg_id(tg_user.id)
    if not user:
        user = await crud.create_user(tg_user.id, tg_user.username, tg_user.full_name)
    if user.city != ACTIVE_CITY:
        await crud.set_city(user.id, ACTIVE_CITY)
        user.city = ACTIVE_CITY

    # Обработка реферального кода: /start ref_ABC123
    args = context.args
    if args and str(args[0]).startswith("ref_"):
        ref_code = str(args[0])[4:]  # убираем "ref_"
        referrer = await crud.get_user_by_referral_code(ref_code)
        if referrer and referrer.id != user.id:
            await crud.set_referrer(user.id, referrer.id)
            await update.effective_message.reply_text(
                f"👋 Вас пригласил @{referrer.username or 'скаут'} — реферальная связь установлена!"
            )

    if user.role == UserRole.BUYER and user.city:
        await update.effective_message.reply_text("Главное меню перекупщика:", reply_markup=buyer_main_menu_kb())
        return ConversationHandler.END
    if user.role == UserRole.SCOUT and user.city and user.payment_type and user.scout_nickname:
        await update.effective_message.reply_text("Главное меню скаута:", reply_markup=scout_main_menu_kb())
        return ConversationHandler.END

    current = ""
    if user.role:
        role_labels = {"scout": "Скаут", "buyer": "Перекупщик", "admin": "Админ"}
        current = f" (сейчас: {role_labels.get(user.role.value, user.role.value)})"
    await update.effective_message.reply_text(
        f"Выберите вашу роль{current}:",
        reply_markup=role_choice_kb()
    )
    return ROLE_SELECT


async def role_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    role_code = query.data.split(":")[1]
    context.user_data[UD_PENDING_ROLE] = role_code

    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user:
        tg = update.effective_user
        user = await crud.create_user(tg.id, tg.username, tg.full_name)

    if user.city != ACTIVE_CITY:
        await crud.set_city(user.id, ACTIVE_CITY)
        user.city = ACTIVE_CITY
    return await _after_city(query, context, user, role_code)


async def city_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    # Старая кнопка другого города не меняет единственный рабочий город.
    await crud.set_city(user.id, ACTIVE_CITY)
    user.city = ACTIVE_CITY
    role_code = context.user_data.get(UD_PENDING_ROLE, "buyer")
    return await _after_city(query, context, user, role_code)


async def _after_city(query, context, user, role_code: str) -> int:
    """После выбора города: скаутам — выбор типа выплат, байерам — сразу меню."""
    if role_code == "buyer":
        await crud.set_role(user.id, UserRole.BUYER)
        await query.edit_message_text("Вы в роли Перекупщика ✅\nОткройте «💳 Мой тариф / Баланс» в меню.")
        await context.bot.send_message(
            chat_id=user.telegram_id,
            text="Главное меню байера:",
            reply_markup=buyer_main_menu_kb(),
        )
        return ConversationHandler.END

    # Скаут: если тип выплат уже выбран — идём к регистрации/меню
    if user.payment_type:
        return await _after_payment_type(query, context, user, user.payment_type.value)

    await query.edit_message_text(
        "Выберите, как хотите получать оплату:",
        reply_markup=payment_type_kb()
    )
    return PAYMENT_TYPE_SELECT


async def payment_type_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    pt_code = query.data.split(":")[1]  # biweekly | self_employed
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    pt = PaymentType(pt_code)
    await crud.set_payment_type(user.id, pt)
    return await _after_payment_type(query, context, user, pt_code)


async def _after_payment_type(query, context, user, pt_code: str) -> int:
    """После выбора типа выплат продолжаем регистрацию до сохранения никнейма."""
    if pt_code == "self_employed" and not user.scout_nickname:
        await context.bot.send_message(chat_id=user.telegram_id, text=SELFEMPLOYED_TEXT, parse_mode="HTML")
    await crud.set_role(user.id, UserRole.SCOUT)
    if user.scout_nickname:
        await query.edit_message_text("Вы в роли скаута. Открываю меню:")
        await context.bot.send_message(
            chat_id=user.telegram_id,
            text="Главное меню скаута:",
            reply_markup=scout_main_menu_kb(),
        )
        return ConversationHandler.END
    await query.edit_message_text("Продолжим регистрацию скаута.")
    await context.bot.send_message(chat_id=user.telegram_id, text="Введите ваш никнейм (от 1 до 128 символов):",
                                   reply_markup=back_menu_kb())
    return SCOUT_REG_NICKNAME


async def scout_reg_nickname(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    nickname = update.message.text.strip()
    if not nickname or len(nickname) > 128:
        await update.message.reply_text("Введите никнейм от 1 до 128 символов.")
        return SCOUT_REG_NICKNAME
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    await crud.set_scout_nickname(user.id, nickname)
    if user.payment_type == PaymentType.SELF_EMPLOYED:
        finish_text = (
            "Регистрация завершена 🎉\n\n"
            "Вы выбрали <b>Самозанятость</b> — система лояльности активирована.\n"
            "Чем больше сделок в месяц — тем выше ваш бонус (до +50%).\n\n"
            "Выбор в боте не подтверждает налоговый статус. Изменить тип выплат можно в «✏️ Мой профиль»."
        )
    else:
        finish_text = (
            "Регистрация завершена 🎉\n\n"
            "Выплаты будут производиться <b>1 раз в месяц</b>.\n"
            "Изменить тип выплат можно в «✏️ Мой профиль»."
        )
    await update.message.reply_text(
        finish_text,
        parse_mode="HTML", reply_markup=scout_main_menu_kb(),
    )
    return ConversationHandler.END


async def cancel_registration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Регистрация отменена. Наберите /start, чтобы начать снова.")
    return ConversationHandler.END


registration_conversation = ConversationHandler(
    entry_points=[CallbackQueryHandler(role_chosen, pattern=r"^role:")],
    states={
        CITY_SELECT: [CallbackQueryHandler(city_chosen, pattern=r"^city:")],
        PAYMENT_TYPE_SELECT: [CallbackQueryHandler(payment_type_chosen, pattern=r"^payment:")],
        SCOUT_REG_NICKNAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, scout_reg_nickname)],
    },
    fallbacks=[CommandHandler("cancel", cancel_registration)],
    name="registration_conversation",
    persistent=False,
)

async def change_role(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Смена роли через кнопку в меню."""
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    current = ""
    if user and user.role:
        role_labels = {"scout": "Скаут", "buyer": "Перекупщик"}
        current = f" (сейчас: {role_labels.get(user.role.value, user.role.value)})"
    await update.message.reply_text(
        f"Выберите новую роль{current}:",
        reply_markup=role_choice_kb()
    )


start_handler = CommandHandler("start", start)
