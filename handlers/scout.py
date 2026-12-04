"""
Функционал скаута (раздел 4 ТЗ):
- Подача заявки — FSM из 7 шагов
- Мой кабинет — баланс/уровень/холд
- Запрос выплаты — уведомление в админ-чат
"""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import ADMIN_CHAT_ID
from database import crud
from keyboards import admin_moderation_kb, after_deal_kb, offer_kb, payout_confirm_kb, scout_cabinet_kb, scout_main_menu_kb
from payments_jump import calc_payout, get_jump_auth_url, request_payout
from states import (
    DEAL_BATTERY,
    DEAL_CONTACT,
    DEAL_DEFECTS,
    DEAL_DISTRICT,
    DEAL_MEETING_TIME,
    DEAL_MODEL,
    DEAL_PHOTOS,
    DEAL_PRICE,
    DEAL_SCOUT_NAME,
    PAYOUT_CONFIRM,
    UD_DEAL_ID,
)



# --------------------------------------------------------------------------
# Подача заявки — FSM (7 шагов из ТЗ)
# --------------------------------------------------------------------------

async def deal_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    deal = await crud.create_deal_draft(scout_id=user.id)
    context.user_data[UD_DEAL_ID] = deal.id
    context.user_data["deal_photos_count"] = 0

    await update.message.reply_text(
        "Отправьте чёткие фото устройства — количество не ограничено.\n"
        "Когда отправите все, напишите «Готово»."
    )
    return DEAL_PHOTOS


async def deal_photos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message.photo:
        await update.message.reply_text("Пожалуйста, отправьте фото устройства (не текст).")
        return DEAL_PHOTOS

    deal_id = context.user_data[UD_DEAL_ID]
    file_id = update.message.photo[-1].file_id  # самое крупное разрешение
    photos = await crud.append_deal_photo(deal_id, file_id)
    context.user_data["deal_photos_count"] = len(photos)

    # Альбом приходит отдельными апдейтами — отвечаем один раз на весь альбом
    group_id = update.message.media_group_id
    if group_id and context.user_data.get("last_photo_group") == group_id:
        return DEAL_PHOTOS
    context.user_data["last_photo_group"] = group_id

    if group_id:
        await update.message.reply_text("Фото получены. Отправьте ещё или напишите «Готово».")
    else:
        await update.message.reply_text(
            f"Фото {len(photos)} получено. Отправьте ещё или напишите «Готово»."
        )
    return DEAL_PHOTOS


async def deal_photos_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Скаут написал «Готово» — переходим дальше, если загружено хотя бы 1 фото."""
    if context.user_data.get("deal_photos_count", 0) < 1:
        await update.message.reply_text("Нужно хотя бы одно фото устройства.")
        return DEAL_PHOTOS
    await update.message.reply_text(
        "Укажите точную модель и память (Например: iPhone 13 Pro, 256Gb)."
    )
    return DEAL_MODEL


async def deal_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, model_name=update.message.text.strip())
    await update.message.reply_text("Укажите состояние аккумулятора в % (например: 87).")
    return DEAL_BATTERY


async def deal_battery(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip().replace("%", "")
    if not text.isdigit() or not (0 <= int(text) <= 100):
        await update.message.reply_text("Введите процент числом от 0 до 100, например: 87")
        return DEAL_BATTERY

    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, battery_percent=int(text))
    await update.message.reply_text("Опишите дефекты и комплектность.")
    return DEAL_DEFECTS


async def deal_defects(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if len(text) > 200:
        await update.message.reply_text(
            f"⚠️ Описание слишком длинное ({len(text)} символов). "
            f"Пожалуйста, уложитесь в 200 символов — напишите только самое главное."
        )
        return DEAL_DEFECTS
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, defects_description=text)
    await update.message.reply_text("Укажите станцию метро / район для встречи.")
    return DEAL_DISTRICT


async def deal_district(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, district=update.message.text.strip())
    await update.message.reply_text("Итоговая цена (с учетом вашего торга с продавцом), в рублях.")
    return DEAL_PRICE


async def deal_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip().replace(" ", "").replace("₽", "")
    if not text.isdigit():
        await update.message.reply_text("Введите цену числом, например: 45000")
        return DEAL_PRICE

    price = float(text)
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, price=price)

    # Предупреждение если цена подозрительно низкая
    if price < 3000:
        await update.message.reply_text(
            "⚠️ Цена очень низкая для iPhone. Убедитесь что вы не ошиблись.\n"
            "Если всё верно — продолжайте дальше."
        )

    await update.message.reply_text(
        "Как вы представились продавцу? Укажите имя, которое вы использовали при общении.\n"
        "_(Байер будет знать, под каким именем с ним говорили)_",
        parse_mode="Markdown"
    )
    return DEAL_SCOUT_NAME


async def deal_scout_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, scout_name_used=update.message.text.strip())
    await update.message.reply_text(
        "На какое время и место договорились о встрече с продавцом?\n"
        "Например: _завтра в 16:00, м. Арбат_ или _пятница, 15:00, ул. Ленина 5_",
        parse_mode="Markdown"
    )
    return DEAL_MEETING_TIME


async def deal_meeting_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, meeting_time=update.message.text.strip())
    await update.message.reply_text(
        "Отправьте номер телефона продавца или ссылку на его профиль.\n"
        "⚠️ Эта информация будет скрыта от всех до момента покупки байером."
    )
    return DEAL_CONTACT


async def deal_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deal_id = context.user_data[UD_DEAL_ID]
    deal = await crud.update_deal_field(deal_id, seller_contact=update.message.text.strip())

    # Добавляем город скаута в заявку
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if user.city:
        deal = await crud.update_deal_field(deal_id, district=f"{user.city}, {deal.district}" if deal.district else user.city)

    await update.message.reply_text(
        "✅ Заявка отправлена на модерацию. Ожидайте.",
        reply_markup=after_deal_kb(),
    )
    await _send_deal_to_admin_chat(context, deal)

    context.user_data.pop(UD_DEAL_ID, None)
    context.user_data.pop("deal_photos_count", None)
    return ConversationHandler.END


async def _send_photos_chunked(bot, chat_id, photos: list[str], caption: str) -> int:
    """Шлёт все фото (в альбомах по 10 — лимит Telegram). Подпись — на первом. Возвращает id первого сообщения."""
    first_id = None
    for i in range(0, len(photos), 10):
        chunk = photos[i:i + 10]
        cap = caption if i == 0 else None
        if len(chunk) == 1:
            msgs = [await bot.send_photo(chat_id=chat_id, photo=chunk[0], caption=cap)]
        else:
            media = [InputMediaPhoto(media=p) for p in chunk]
            media[0] = InputMediaPhoto(media=chunk[0], caption=cap)
            msgs = await bot.send_media_group(chat_id=chat_id, media=media)
        if first_id is None:
            first_id = msgs[0].message_id
    return first_id


async def _send_deal_to_admin_chat(context: ContextTypes.DEFAULT_TYPE, deal) -> None:
    """Полная анкета (с фото и открытым контактом) уходит в чат админов на модерацию."""
    import json

    photos = json.loads(deal.photo_file_ids) if deal.photo_file_ids else []
    caption = (
        f"🆕 Новая заявка #{deal.id}\n\n"
        f"📱 Модель: {deal.model_name}\n"
        f"🔋 АКБ: {deal.battery_percent}%\n"
        f"🛠 Дефекты/комплект: {deal.defects_description}\n"
        f"📍 Район: {deal.district}\n"
        f"💰 Цена: {deal.price} руб.\n"
        f"👤 Скаут представился как: {deal.scout_name_used or '—'}\n"
        f"⏰ Время встречи: {deal.meeting_time or '—'}\n"
        f"☎️ Контакт продавца: {deal.seller_contact}"
    )

    if photos:
        anchor_message_id = await _send_photos_chunked(context.bot, ADMIN_CHAT_ID, photos, caption)
    else:
        msg = await context.bot.send_message(chat_id=ADMIN_CHAT_ID, text=caption)
        anchor_message_id = msg.message_id

    await context.bot.send_message(
        chat_id=ADMIN_CHAT_ID,
        text=f"Решение по заявке #{deal.id}:",
        reply_to_message_id=anchor_message_id,
        reply_markup=admin_moderation_kb(deal.id),
    )
    await crud.set_admin_message_id(deal.id, anchor_message_id)


async def _cancel_current_deal(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удаляет незавершённый черновик заявки и чистит user_data."""
    deal_id = context.user_data.pop(UD_DEAL_ID, None)
    context.user_data.pop("deal_photos_count", None)
    if deal_id:
        await crud.delete_deal(deal_id)


async def cancel_deal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Отмена подачи заявки через /cancel."""
    await _cancel_current_deal(context)
    await update.message.reply_text(
        "Подача заявки отменена. Нажмите 📝 Подать заявку, чтобы начать заново.",
        reply_markup=scout_main_menu_kb(),
    )
    return ConversationHandler.END


async def deal_menu_interrupted(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Пользователь нажал «Мой кабинет» или «Правила работы» во время заполнения анкеты.
    Прерываем анкету, показываем запрошенный раздел и сообщаем, что заявку надо начать заново.
    """
    await _cancel_current_deal(context)
    text = update.message.text
    if text == "💼 Мой кабинет":
        user = await crud.get_user_by_tg_id(update.effective_user.id)
        cabinet_text = (
            f"Ваш уровень: {LEVEL_TITLES.get(user.scout_level.value, '?')}\n"
            f"Ставка за сделку: {user.scout_rate}₽\n\n"
            f"Баланс доступный к выводу: {user.balance_available}₽\n"
            f"В обработке: {user.balance_hold}₽"
        )
        await update.message.reply_text(cabinet_text, reply_markup=scout_cabinet_kb())
    elif text == "📚 Правила работы":
        await update.message.reply_text(
            "📚 Правила работы:\n"
            "1. Указывайте только проверенную информацию о товаре.\n"
            "2. Контакт продавца передаётся честно — без фейков.\n"
            "3. Уровень и ставка растут с числом успешных сделок.\n"
            "4. За подтверждённый фейк — предупреждение и потеря холда."
        )
    await update.message.reply_text(
        "⚠️ Подача заявки прервана. Нажмите 📝 Подать заявку, чтобы начать заново.",
        reply_markup=scout_main_menu_kb(),
    )
    return ConversationHandler.END


deal_conversation = ConversationHandler(
    entry_points=[MessageHandler(filters.Regex(r"^📝 Подать заявку$"), deal_start)],
    states={
        DEAL_PHOTOS: [
            MessageHandler(filters.PHOTO, deal_photos),
            MessageHandler(filters.Regex(r"(?i)^готово$"), deal_photos_done),
        ],
        DEAL_MODEL: [MessageHandler(filters.TEXT & ~filters.COMMAND, deal_model)],
        DEAL_BATTERY: [MessageHandler(filters.TEXT & ~filters.COMMAND, deal_battery)],
        DEAL_DEFECTS: [MessageHandler(filters.TEXT & ~filters.COMMAND, deal_defects)],
        DEAL_DISTRICT: [MessageHandler(filters.TEXT & ~filters.COMMAND, deal_district)],
        DEAL_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, deal_price)],
        DEAL_SCOUT_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, deal_scout_name)],
        DEAL_MEETING_TIME: [MessageHandler(filters.TEXT & ~filters.COMMAND, deal_meeting_time)],
        DEAL_CONTACT: [MessageHandler(filters.TEXT & ~filters.COMMAND, deal_contact)],
    },
    fallbacks=[
        CommandHandler("cancel", cancel_deal),
        MessageHandler(filters.Regex(r"^💼 Мой кабинет$"), deal_menu_interrupted),
        MessageHandler(filters.Regex(r"^📚 Правила работы$"), deal_menu_interrupted),
    ],
    name="deal_conversation",
    persistent=False,
)


# --------------------------------------------------------------------------
# Мой кабинет
# --------------------------------------------------------------------------

LEVEL_TITLES = {"novice": "Новичок", "advanced": "Продвинутый", "pro": "PRO"}

LOYALTY_LABELS = {
    0: "нет бонуса (0–0 сделок)",
    5: "+5% (1–10 сделок)",
    10: "+10% (11–15 сделок)",
    20: "+20% (16–20 сделок)",
    35: "+35% (21–35 сделок)",
    50: "+50% (36+ сделок)",
}


async def scout_cabinet(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from database.crud import calc_effective_rate, get_loyalty_bonus_percent
    from database.models import PaymentType as PT

    user = await crud.get_user_by_tg_id(update.effective_user.id)
    monthly = int(user.monthly_deals)
    base_rate = user.scout_rate
    effective = calc_effective_rate(user)
    bonus_pct = get_loyalty_bonus_percent(monthly) if user.payment_type == PT.SELF_EMPLOYED else 0

    if user.payment_type == PT.SELF_EMPLOYED:
        payment_line = "⚡️ Самозанятость (вывод 24/7)"
        loyalty_line = (
            f"📈 Лояльность: {LOYALTY_LABELS.get(bonus_pct, f'+{bonus_pct}%')}\n"
            f"   Сделок в этом месяце: {monthly}\n"
        )
        rate_line = f"💵 Ставка: {base_rate}₽ × (1 + {bonus_pct}%) = <b>{effective:.0f}₽/сделка</b>"
    else:
        payment_line = "📅 Выплата 1 раз в месяц"
        loyalty_line = "💡 Перейдите на самозанятость за 5 минут для бонуса до +50% НАВСЕГДА\n"
        rate_line = f"💵 Ставка: <b>{base_rate}₽/сделка</b>"

    text = (
        f"👤 <b>Мой кабинет</b>\n\n"
        f"🏅 Уровень: {LEVEL_TITLES[user.scout_level.value]}\n"
        f"{rate_line}\n"
        f"💳 Тип выплат: {payment_line}\n\n"
        f"{loyalty_line}"
        f"💰 Доступно к выводу: <b>{float(user.balance_available):.0f}₽</b>\n"
        f"⏳ В обработке: {float(user.balance_hold):.0f}₽\n"
        f"📊 Всего сделок: {user.scout_rating}"
    )
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=scout_cabinet_kb())


async def rules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "📚 Правила работы:\n"
        "1. Указывайте только проверенную информацию о товаре.\n"
        "2. Контакт продавца передаётся честно — без фейков.\n"
        "3. Уровень и ставка растут с числом успешных сделок.\n"
        "4. За подтверждённый фейк — предупреждение и потеря холда."
    )


# --------------------------------------------------------------------------
# Запрос выплаты (раздел 4 + 6 ТЗ)
# --------------------------------------------------------------------------

async def payout_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    user = await crud.get_user_by_tg_id(update.effective_user.id)

    if float(user.balance_available) <= 0:
        await query.message.reply_text("На балансе нет средств, доступных к выводу.")
        return ConversationHandler.END

    # Проверяем принятие оферты
    if not user.offer_accepted:
        await query.message.reply_text(
            "📄 <b>Перед первым выводом необходимо принять публичную оферту</b>\n\n"
            "Оферта регулирует условия выплат, налогообложение и порядок работы с платформой.",
            parse_mode="HTML",
            reply_markup=offer_kb()
        )
        return ConversationHandler.END

    from database.models import PaymentType as PT
    is_se = user.payment_type == PT.SELF_EMPLOYED
    gross = float(user.balance_available)
    net, tax = calc_payout(gross, is_se)

    if is_se:
        tax_note = "Вы самозанятый — НДФЛ не удерживается, платите сами через «Мой налог»."
    else:
        tax_note = f"НДФЛ 13% удержан платформой: {tax:.2f}₽ → вы получите: {net:.2f}₽"

    context.user_data["payout_user_id"] = user.id
    context.user_data["payout_net"] = net
    context.user_data["payout_tax"] = tax

    await query.message.reply_text(
        f"💸 <b>Запрос на выплату</b>\n\n"
        f"Сумма к выводу: <b>{gross:.2f}₽</b>\n"
        f"{tax_note}\n\n"
        f"Реквизиты: <code>{user.payout_phone}</code>\n\n"
        f"Подтвердить?",
        parse_mode="HTML",
        reply_markup=payout_confirm_kb()
    )
    return PAYOUT_CONFIRM


async def payout_confirmed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()

    if query.data == "payout:cancel":
        await query.edit_message_text("Запрос на выплату отменён.")
        return ConversationHandler.END

    user_id = context.user_data.pop("payout_user_id", None)
    net = context.user_data.pop("payout_net", 0)
    tax = context.user_data.pop("payout_tax", 0)
    user = await crud.get_user_by_id(user_id)
    if not user or user.telegram_id != update.effective_user.id or float(user.balance_available) <= 0:
        await query.edit_message_text("Запрос выплаты устарел. Откройте кабинет и создайте новый запрос.")
        return ConversationHandler.END
    gross = float(user.balance_available)

    from database.models import PaymentType as PT
    is_se = user.payment_type == PT.SELF_EMPLOYED

    await query.edit_message_text("⏳ Обрабатываем выплату...")

    result = await request_payout(
        telegram_id=user.telegram_id,
        username=user.username,
        phone=user.payout_phone or "",
        inn=user.inn,
        gross_amount=gross,
        is_self_employed=is_se,
    )

    if result.success:
        await crud.mark_payout_done(user_id, amount=gross, external_payment_id=f"jump:{result.payment_id}")
        tax_line = f"\n🧾 Удержан НДФЛ: {result.tax_withheld:.2f}₽" if result.tax_withheld > 0 else ""
        await query.edit_message_text(
            f"✅ <b>Выплата отправлена!</b>\n\n"
            f"💰 Сумма: {result.amount_sent:.2f}₽{tax_line}\n"
            f"🔖 ID платежа: <code>{result.payment_id}</code>\n\n"
            f"Средства поступят на карту в течение нескольких минут.",
            parse_mode="HTML"
        )
        from keyboards import admin_payout_kb
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=(
                f"💸 Выплата #{result.payment_id}\n"
                f"Скаут: @{user.username or user.full_name}\n"
                f"К выплате: {result.amount_sent:.2f}₽\n"
                f"НДФЛ: {result.tax_withheld:.2f}₽\n"
                f"Статус: {'Самозанятый' if is_se else 'Физлицо'}"
            ),
        )
    else:
        from keyboards import admin_payout_kb
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=(
                f"⚠️ Автовыплата не прошла!\n"
                f"Скаут: @{user.username or user.full_name}\n"
                f"Сумма: {net:.2f}₽\n"
                f"Реквизиты: {user.payout_phone}\n"
                f"Ошибка: {result.error}"
            ),
            reply_markup=admin_payout_kb(user.id, gross),
        )
        await query.edit_message_text(
            "Заявка на выплату передана администратору. Автоматический перевод не выполнен.\n"
            "Баланс будет уменьшен только после подтверждения администратора."
        )
    return ConversationHandler.END


async def cancel_payout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    for key in ("payout_user_id", "payout_net", "payout_tax"):
        context.user_data.pop(key, None)
    await update.message.reply_text("Запрос выплаты отменён.", reply_markup=scout_main_menu_kb())
    return ConversationHandler.END


async def payout_interrupted(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Пользователь нажал кнопку меню во время запроса выплаты — отменяем и выполняем запрос."""
    context.user_data.pop("payout_user_id", None)
    text = update.message.text
    if text == "📝 Подать заявку":
        await update.message.reply_text(
            "Запрос выплаты отменён.",
            reply_markup=scout_main_menu_kb()
        )
        # Перенаправляем в анкету через меню — пользователь сам нажмёт кнопку
    elif text == "💼 Мой кабинет":
        user = await crud.get_user_by_tg_id(update.effective_user.id)
        from database.crud import calc_effective_rate, get_loyalty_bonus_percent
        from database.models import PaymentType as PT
        monthly = int(user.monthly_deals)
        base_rate = user.scout_rate
        effective = calc_effective_rate(user)
        bonus_pct = get_loyalty_bonus_percent(monthly) if user.payment_type == PT.SELF_EMPLOYED else 0
        if user.payment_type == PT.SELF_EMPLOYED:
            payment_line = "⚡️ Самозанятость (вывод 24/7)"
            loyalty_line = f"📈 Сделок в месяце: {monthly} → бонус +{bonus_pct}%\n"
            rate_line = f"💵 Ставка: {base_rate}₽ × (1 + {bonus_pct}%) = <b>{effective:.0f}₽/сделка</b>"
        else:
            payment_line = "📅 Выплата 1 раз в месяц"
            loyalty_line = ""
            rate_line = f"💵 Ставка: <b>{base_rate}₽/сделка</b>"
        text_out = (
            f"👤 <b>Мой кабинет</b>\n\n"
            f"🏅 Уровень: {LEVEL_TITLES[user.scout_level.value]}\n"
            f"{rate_line}\n"
            f"💳 Тип выплат: {payment_line}\n\n"
            f"{loyalty_line}"
            f"💰 Доступно к выводу: <b>{float(user.balance_available):.0f}₽</b>\n"
            f"⏳ В обработке: {float(user.balance_hold):.0f}₽"
        )
        await update.message.reply_text(text_out, parse_mode="HTML", reply_markup=scout_cabinet_kb())
    else:
        await update.message.reply_text(
            "Запрос выплаты отменён.",
            reply_markup=scout_main_menu_kb()
        )
    return ConversationHandler.END


payout_conversation = ConversationHandler(
    entry_points=[CallbackQueryHandler(payout_request, pattern=r"^payout:request$")],
    states={
        PAYOUT_CONFIRM: [CallbackQueryHandler(payout_confirmed, pattern=r"^payout:(confirm|cancel)$")],
    },
    fallbacks=[
        CommandHandler("cancel", cancel_payout),
        MessageHandler(filters.Regex(r"^(📝 Подать заявку|💼 Мой кабинет|📚 Правила работы)$"), payout_interrupted),
    ],
    name="payout_conversation",
    persistent=False,
)


# --------------------------------------------------------------------------
# Кнопки после подачи заявки
# --------------------------------------------------------------------------

async def after_deal_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Скаут хочет подать ещё одну заявку."""
    query = update.callback_query
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=None)
    # Нельзя запустить ConversationHandler из callback — он активируется только
    # через свою точку входа (reply-кнопка «📝 Подать заявку»).
    # Показываем главное меню с подсказкой — скаут нажимает кнопку и FSM стартует корректно.
    await context.bot.send_message(
        chat_id=update.effective_user.id,
        text="Нажмите кнопку ниже, чтобы подать следующую заявку 👇",
        reply_markup=scout_main_menu_kb(),
    )


async def after_deal_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Скаут возвращается в главное меню."""
    query = update.callback_query
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=None)
    await context.bot.send_message(
        chat_id=update.effective_user.id,
        text="Главное меню:",
        reply_markup=scout_main_menu_kb(),
    )


async def referral_program(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Раздел реферальной программы скаута."""
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    code = await crud.ensure_referral_code(user.id)
    stats = await crud.get_referral_stats(user.id)
    from config import BOT_USERNAME, REFERRAL_L1_AMOUNT, REFERRAL_L2_AMOUNT
    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{code}"

    text = (
        "👥 <b>Реферальная программа AppleHub</b>\n\n"
        "Приглашай скаутов — зарабатывай с каждой их сделки навсегда.\n\n"
        "💰 <b>Твой заработок с каждой сделки реферала:</b>\n"
        f"├ Уровень 1 (кого ты пригласил): <b>{REFERRAL_L1_AMOUNT:.0f}₽</b> фикс\n"
        f"└ Уровень 2 (кого пригласил твой реф): <b>{REFERRAL_L2_AMOUNT:.2f}₽</b> фикс\n\n"
        "📊 <b>Твоя статистика:</b>\n"
        f"├ Рефералов 1-го уровня: {stats['l1_count']}\n"
        f"├ Рефералов 2-го уровня: {stats['l2_count']}\n"
        f"└ Заработано на рефералах: <b>{stats['total_earnings']:.2f}₽</b>\n\n"
        "🔗 <b>Твоя реферальная ссылка:</b>\n"
        f"<code>{ref_link}</code>\n\n"
        "Скопируй и отправь другу — когда он зарегистрируется и закроет сделки, "
        "ты начнёшь получать пассивный доход автоматически."
    )
    await update.message.reply_text(
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📤 Поделиться ссылкой", url=f"https://t.me/share/url?url={ref_link}&text=Присоединяйся+к+AppleHub+%E2%80%94+зарабатывай+на+б%2Fу+iPhone%21")
        ]])
    )


async def offer_accept(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Принятие публичной оферты."""
    query = update.callback_query
    await query.answer()
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    await crud.accept_offer(user.id)
    await query.edit_message_text(
        "✅ <b>Оферта принята!</b>\n\n"
        "Теперь вы можете запрашивать выплаты. "
        "Нажмите «💸 Запросить выплату» в кабинете.",
        parse_mode="HTML"
    )


scout_cabinet_handler = MessageHandler(filters.Regex(r"^💼 Мой кабинет$"), scout_cabinet)
scout_rules_handler = MessageHandler(filters.Regex(r"^📚 Правила работы$"), rules)
referral_handler = MessageHandler(filters.Regex(r"^👥 Реферальная программа$"), referral_program)
after_deal_new_callback = CallbackQueryHandler(after_deal_new, pattern=r"^after_deal:new$")
after_deal_menu_callback = CallbackQueryHandler(after_deal_menu, pattern=r"^after_deal:menu$")
offer_accept_callback = CallbackQueryHandler(offer_accept, pattern=r"^offer:accept$")


async def scout_meeting_ok(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Скаут подтверждает что встреча состоялась."""
    query = update.callback_query
    await query.answer("Спасибо за подтверждение!")
    await query.edit_message_text(
        query.message.text + "\n\n✅ Скаут подтвердил: встреча состоялась.",
        parse_mode="HTML"
    )


async def scout_meeting_fail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Скаут говорит что встреча не состоялась."""
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        query.message.text + "\n\n⚠️ Скаут сообщил: встреча не состоялась.",
        parse_mode="HTML"
    )
    await query.message.reply_text(
        "Опишите кратко что произошло (например: продавец не пришёл / не отвечает).\n"
        "Это поможет разрешить ситуацию с покупателем."
    )


scout_meeting_ok_callback = CallbackQueryHandler(scout_meeting_ok, pattern=r"^scout_meeting_ok:")
scout_meeting_fail_callback = CallbackQueryHandler(scout_meeting_fail, pattern=r"^scout_meeting_fail:")
