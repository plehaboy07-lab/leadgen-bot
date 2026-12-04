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
from database.models import PaymentType, UserRole
from keyboards import buyer_main_menu_kb, city_choice_kb, payment_type_kb, role_choice_kb, scout_main_menu_kb
from states import CITY_SELECT, PAYMENT_TYPE_SELECT, SCOUT_REG_NICKNAME, SCOUT_REG_PHONE

UD_PENDING_ROLE = "pending_role"

SELFEMPLOYED_TEXT = (
    "⚡️ <b>Самозанятость — что это и зачем?</b>\n\n"
    "Самозанятость — официальный статус, который позволяет легально получать доход от работы на платформе.\n\n"
    "💰 <b>Сколько вы будете зарабатывать за одну сделку:</b>\n\n"
    "📅 <b>Без самозанятости:</b>\n"
    "└ 175₽ за сделку, выплата <b>1 раз в месяц</b>\n\n"
    "📈 <b>С самозанятостью (бонус растёт с объёмом):</b>\n"
    "├ 1–10 сделок в месяц → 175₽ + 5% = <b>184₽/сделка</b>\n"
    "├ 11–15 сделок в месяц → 175₽ + 10% = <b>193₽/сделка</b>\n"
    "├ 16–20 сделок в месяц → 175₽ + 20% = <b>210₽/сделка</b>\n"
    "├ 21–35 сделок в месяц → 175₽ + 35% = <b>237₽/сделка</b>\n"
    "└ 36+ сделок в месяц → 175₽ + 50% = <b>263₽/сделка</b> 🔥\n\n"
    "✨ <b>Дополнительные плюсы:</b>\n"
    "├ 🕐 Вывод средств <b>24/7</b> — не нужно ждать конца месяца\n"
    "└ 📊 Официальный доход для банков и справок\n\n"
    "📝 <b>Как оформить за 5 минут:</b>\n"
    "1. Скачай приложение <b>«Мой налог»</b>\n"
    "2. Войди через Госуслуги\n"
    "3. Укажи вид деятельности: «Информационные услуги»\n"
    "4. Пришли свой ИНН администратору — готово ✅\n\n"
    "💡 Налог: всего <b>6%</b> только с реально выплаченных сумм.\n\n"
    "Выберите тип выплат:"
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_user = update.effective_user
    user = await crud.get_user_by_tg_id(tg_user.id)
    if not user:
        user = await crud.create_user(tg_user.id, tg_user.username, tg_user.full_name)

    # Обработка реферального кода: /start ref_ABC123
    args = context.args
    if args and str(args[0]).startswith("ref_"):
        ref_code = str(args[0])[4:]  # убираем "ref_"
        referrer = await crud.get_user_by_referral_code(ref_code)
        if referrer and referrer.id != user.id:
            await crud.set_referrer(user.id, referrer.id)
            await update.message.reply_text(
                f"👋 Вас пригласил @{referrer.username or 'скаут'} — реферальная связь установлена!"
            )

    current = ""
    if user.role:
        role_labels = {"scout": "Скаут", "buyer": "Перекупщик", "admin": "Админ"}
        current = f" (сейчас: {role_labels.get(user.role.value, user.role.value)})"
    await update.message.reply_text(
        f"Выберите вашу роль{current}:",
        reply_markup=role_choice_kb()
    )


async def role_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    role_code = query.data.split(":")[1]
    context.user_data[UD_PENDING_ROLE] = role_code

    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user:
        await query.edit_message_text("Начните регистрацию командой /start.")
        return ConversationHandler.END

    # Если город уже выбран — пропускаем этот шаг
    if user.city:
        return await _after_city(query, context, user, role_code)

    await query.edit_message_text("В каком городе вы работаете?", reply_markup=city_choice_kb())
    return CITY_SELECT


async def city_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    city = query.data.split(":", 1)[1]
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    await crud.set_city(user.id, city)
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
    """После выбора типа выплат — показываем инфо по самозанятости или сразу идём дальше."""
    from keyboards import payment_type_kb as _pt_kb
    if pt_code == "self_employed" and not user.payout_phone:
        # Показываем подробное описание самозанятости и оставляем клавиатуру выбора
        await context.bot.send_message(
            chat_id=user.telegram_id,
            text=SELFEMPLOYED_TEXT,
            parse_mode="HTML",
            reply_markup=payment_type_kb()
        )
        # Пользователь уже выбрал self_employed, дальше жмёт ещё раз — в этот раз уже идём к нику
        # Реализовано: второй клик на ту же кнопку — уже с payment_type установленным, переходим к нику
    await crud.set_role(user.id, UserRole.SCOUT)
    if user.payout_phone:
        await query.edit_message_text("Вы в роли скаута. Открываю меню:")
        await context.bot.send_message(
            chat_id=user.telegram_id,
            text="Главное меню скаута:",
            reply_markup=scout_main_menu_kb(),
        )
        return ConversationHandler.END
    await query.edit_message_text("Отлично! Введите ваш никнейм:")
    return SCOUT_REG_NICKNAME


async def scout_reg_nickname(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["scout_nickname"] = update.message.text.strip()
    await update.message.reply_text("Укажите номер телефона или карты для выплат:")
    return SCOUT_REG_PHONE


async def scout_reg_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    await crud.set_payout_phone(user.id, update.message.text.strip())
    # Перечитываем пользователя, чтобы получить payment_type
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if user.payment_type == PaymentType.SELF_EMPLOYED:
        finish_text = (
            "Регистрация завершена 🎉\n\n"
            "Вы выбрали <b>Самозанятость</b> — система лояльности активирована.\n"
            "Чем больше сделок в месяц — тем выше ваш бонус (до +50%).\n\n"
            "Не забудьте оформить самозанятость через «Мой налог» и прислать ИНН администратору."
        )
    else:
        finish_text = (
            "Регистрация завершена 🎉\n\n"
            "Выплаты будут производиться <b>1 раз в месяц</b>.\n"
            "Хотите перейти на самозанятость для повышенного дохода — нажмите /start в любой момент."
        )
    await update.message.reply_text(finish_text, parse_mode="HTML", reply_markup=scout_main_menu_kb())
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
        SCOUT_REG_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, scout_reg_phone)],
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
