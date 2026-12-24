"""
Функционал скаута (раздел 4 ТЗ):
- Подача заявки — FSM из 7 шагов
- Мой кабинет — баланс/уровень/холд
- Запрос выплаты — уведомление в админ-чат
"""

import logging
import re
import secrets

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import ADMIN_CHAT_ID, MEETING_TIME_MAX_LENGTH, PAYMENTS_TEST_MODE
from database import crud
from keyboards import (
    after_deal_kb,
    back_menu_kb,
    offer_kb,
    payout_confirm_kb,
    scout_cabinet_kb,
    scout_main_menu_kb,
)
from moderation import deliver_moderation
from payments_jump import calc_payout, request_payout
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
    MEETING_NOTE,
    PAYOUT_CONFIRM,
    PAYOUT_DETAILS,
    UD_DEAL_ID,
)

logger = logging.getLogger(__name__)
PAYOUT_FLOW_VERSION = "repeat-deals-navigation-v4"
MENU_FILTER = filters.Regex(
    r"^(📝 Подать заявку|💼 Мой кабинет|📊 Моя статистика|✏️ Мой профиль|⬅️ Назад|🏠 Главное меню|📚 Правила работы|👥 Реферальная программа|🔄 Сменить роль|❌ Отмена выплаты)$"
)
INPUT_TEXT = filters.TEXT & ~filters.COMMAND & ~MENU_FILTER


# --------------------------------------------------------------------------
# Подача заявки — FSM (7 шагов из ТЗ)
# --------------------------------------------------------------------------


async def deal_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    from database.models import UserRole

    if not user or user.role != UserRole.SCOUT:
        await update.effective_message.reply_text("Сначала выберите роль скаута через /start.")
        return ConversationHandler.END
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except TelegramError:
            pass
    await _cancel_current_deal(context)
    deal = await crud.create_deal_draft(scout_id=user.id)
    context.user_data[UD_DEAL_ID] = deal.id
    context.user_data["deal_photos_count"] = 0
    context.user_data.pop("last_photo_group", None)

    from keyboards import back_menu_kb

    await update.effective_message.reply_text(
        "Отправьте чёткие фото устройства — количество не ограничено.\n"
        "Когда отправите все, напишите «Готово».",
        reply_markup=back_menu_kb(),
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
        await update.message.reply_text(f"Фото {len(photos)} получено. Отправьте ещё или напишите «Готово».")
    return DEAL_PHOTOS


async def deal_photos_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Скаут написал «Готово» — переходим дальше, если загружено хотя бы 1 фото."""
    if context.user_data.get("deal_photos_count", 0) < 1:
        await update.message.reply_text("Нужно хотя бы одно фото устройства.")
        return DEAL_PHOTOS
    await update.message.reply_text("Укажите точную модель и память (Например: iPhone 13 Pro, 256Gb).")
    return DEAL_MODEL


async def deal_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    value = update.message.text.strip()
    if not value or len(value) > 128:
        await update.message.reply_text("Укажите модель и память: от 1 до 128 символов.")
        return DEAL_MODEL
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, model_name=value)
    await update.message.reply_text("Укажите состояние аккумулятора в % (например: 87).")
    return DEAL_BATTERY


async def deal_battery(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip().replace("%", "")
    if not text.isascii() or not text.isdigit() or len(text) > 3 or not (0 <= int(text) <= 100):
        await update.message.reply_text("Введите процент числом от 0 до 100, например: 87")
        return DEAL_BATTERY

    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, battery_percent=int(text))
    await update.message.reply_text("Опишите дефекты и комплектность.")
    return DEAL_DEFECTS


async def deal_defects(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if not text:
        await update.message.reply_text("Опишите состояние или напишите «Без дефектов».")
        return DEAL_DEFECTS
    if len(text) > 200:
        await update.message.reply_text(
            f"⚠️ Описание слишком длинное ({len(text)} символов). "
            f"Пожалуйста, уложитесь в 200 символов — напишите только самое главное."
        )
        return DEAL_DEFECTS
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, defects_description=text)
    await update.message.reply_text("Укажите станцию метро / район Москвы для встречи.")
    return DEAL_DISTRICT


async def deal_district(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deal_id = context.user_data[UD_DEAL_ID]
    district = update.message.text.strip()
    other_cities = {
        "казань",
        "санкт-петербург",
        "спб",
        "питер",
        "екатеринбург",
        "новосибирск",
        "уфа",
        "ростов-на-дону",
        "краснодар",
        "пермь",
        "челябинск",
        "ставрополь",
        "нижний новгород",
        "самара",
        "ярославль",
        "воронеж",
    }
    if district.casefold().removeprefix("г. ").split(",")[0].strip() in other_cities:
        await update.message.reply_text(
            "Сейчас доступны только встречи в Москве. Укажите станцию метро или район Москвы."
        )
        return DEAL_DISTRICT
    if not 2 <= len(district) <= 160 or not any(c.isalpha() for c in district):
        await update.message.reply_text("Укажите метро или район Москвы, до 160 символов.")
        return DEAL_DISTRICT
    await crud.update_deal_field(deal_id, district=district)
    await update.message.reply_text("Итоговая цена (с учетом вашего торга с продавцом), в рублях.")
    return DEAL_PRICE


async def deal_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip().replace(" ", "").replace("₽", "")
    if not text.isascii() or not text.isdigit() or len(text) > 8 or int(text) < 1:
        await update.message.reply_text("Введите цену целым числом до 99 999 999, например: 45000")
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
        parse_mode="Markdown",
    )
    return DEAL_SCOUT_NAME


async def deal_scout_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    value = update.message.text.strip()
    if not value or len(value) > 64:
        await update.message.reply_text("Введите имя, которым представились продавцу: от 1 до 64 символов.")
        return DEAL_SCOUT_NAME
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, scout_name_used=value)
    await update.message.reply_text(
        "Дата, время, место\n"
        f"Например: _20.12.2026, 16:00, м. Арбат_. Можно написать до {MEETING_TIME_MAX_LENGTH} символов.",
        parse_mode="Markdown",
    )
    return DEAL_MEETING_TIME


async def deal_meeting_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    value = update.message.text.strip()
    if value.casefold() in {"вчера", "позавчера", "-", "—"}:
        await update.message.reply_text("Укажите предстоящую встречу в Москве.")
        return DEAL_MEETING_TIME
    if not value or len(value) > MEETING_TIME_MAX_LENGTH:
        await update.message.reply_text(
            f"Укажите дату, время и место: от 1 до {MEETING_TIME_MAX_LENGTH} символов. Сейчас: {len(value)}."
        )
        return DEAL_MEETING_TIME
    deal_id = context.user_data[UD_DEAL_ID]
    await crud.update_deal_field(deal_id, meeting_time=value)
    await update.message.reply_text(
        "Отправьте номер телефона продавца или ссылку на его профиль.\n"
        "⚠️ Эта информация будет скрыта от всех до момента покупки байером."
    )
    return DEAL_CONTACT


async def deal_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deal_id = context.user_data.get(UD_DEAL_ID)
    if deal_id is None:
        await update.message.reply_text(
            "Анкета уже завершена. Новую заявку можно создать через меню.", reply_markup=scout_main_menu_kb()
        )
        return ConversationHandler.END
    contact = update.message.text.strip()
    phone = re.fullmatch(r"\+?[0-9 ()-]+", contact) and 10 <= len(re.sub(r"\D", "", contact)) <= 15
    profile = re.fullmatch(r"(?i)(?:https?://)?(?:[\w-]+\.)+[\w-]{2,}/[^\s<>]+", contact)
    if len(contact) > 256 or not (phone or profile or re.fullmatch(r"@[a-zA-Z0-9_]{5,32}", contact)):
        await update.message.reply_text(
            "Нужен номер с кодом, @username или ссылка на профиль продавца до 256 символов."
        )
        return DEAL_CONTACT
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user:
        await update.message.reply_text("Начните регистрацию командой /start.")
        return ConversationHandler.END
    try:
        from config import AUTO_PUBLISH

        deal = await crud.submit_deal(deal_id, user.id, contact, publish=AUTO_PUBLISH)
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return DEAL_CONTACT
    # Сохранение анкеты завершено. Ошибки Telegram больше не держат состояние DEAL_CONTACT.
    context.user_data.pop(UD_DEAL_ID, None)
    context.user_data.pop("deal_photos_count", None)
    context.user_data.pop("last_photo_group", None)
    if deal.status.value == "in_feed":
        text = f"✅ Заявка #{deal.id} уже в ленте перекупщиков."
        try:
            from publication import publish
            from config import AUTO_PUBLISH_CHANNEL

            if AUTO_PUBLISH_CHANNEL:
                await publish(context.bot, deal.id)
        except Exception:
            logger.exception("Проверьте канал по заявке #%s", deal.id)
        try:
            await deliver_moderation(context.bot, deal.id, live=True)
        except Exception:
            logger.exception("Карточка #%s доступна в /ads", deal.id)
    else:
        delivered = await deliver_moderation(context.bot, deal.id)
        text = (
            f"✅ Заявка #{deal.id} отправлена на модерацию. Ожидайте."
            if delivered
            else f"Заявка #{deal.id} сохранена. Доставка модератору задерживается. Повторно заполнять анкету не нужно."
        )
    try:
        await update.message.reply_text(text, reply_markup=after_deal_kb())
    except TelegramError:
        logger.exception("Не удалось подтвердить завершение анкеты #%s в личном чате", deal.id)
    return ConversationHandler.END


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
            "4. За подтверждённый фейк — предупреждение и потеря холда.\n"
            "5. В случае спора ответьте в течение 24 часов с получения запроса. Решение принимает администратор.\n"
            "6. Не помещайте контакты продавца в открытые поля и на фото. Указывайте имя, которым представились продавцу."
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
        DEAL_MODEL: [MessageHandler(INPUT_TEXT, deal_model)],
        DEAL_BATTERY: [MessageHandler(INPUT_TEXT, deal_battery)],
        DEAL_DEFECTS: [MessageHandler(INPUT_TEXT, deal_defects)],
        DEAL_DISTRICT: [MessageHandler(INPUT_TEXT, deal_district)],
        DEAL_PRICE: [MessageHandler(INPUT_TEXT, deal_price)],
        DEAL_SCOUT_NAME: [MessageHandler(INPUT_TEXT, deal_scout_name)],
        DEAL_MEETING_TIME: [MessageHandler(INPUT_TEXT, deal_meeting_time)],
        DEAL_CONTACT: [MessageHandler(INPUT_TEXT, deal_contact)],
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
    stats = await crud.get_scout_statistics(user.id)
    monthly = int(user.monthly_deals)
    base_rate = user.scout_rate
    effective = calc_effective_rate(user)
    bonus_pct = get_loyalty_bonus_percent(monthly + 1) if user.payment_type == PT.SELF_EMPLOYED else 0

    if user.payment_type == PT.SELF_EMPLOYED:
        payment_line = "⚡️ Самозанятость (вывод 24/7)"
        loyalty_line = (
            f"📈 Лояльность: {LOYALTY_LABELS.get(bonus_pct, f'+{bonus_pct}%')}\n"
            f"   Сделок в этом месяце: {monthly}\n"
        )
        rate_line = (
            f"💵 За следующую сделку: {base_rate}₽ × (1 + {bonus_pct}%) = <b>{effective:.2f}₽/сделка</b>"
        )
    else:
        payment_line = "📅 Выплата 1 раз в месяц"
        loyalty_line = "✏️ Тип выплат можно изменить в «Моём профиле».\n"
        rate_line = f"💵 За следующую сделку: <b>{base_rate}₽/сделка</b>"

    text = (
        f"👤 <b>Мой кабинет</b>\n\n"
        f"🏅 Уровень: {LEVEL_TITLES[user.scout_level.value]}\n"
        f"{rate_line}\n"
        f"💳 Тип выплат: {payment_line}\n\n"
        f"{loyalty_line}"
        f"💰 Доступно к выводу: <b>{float(user.balance_available):.2f}₽</b>\n"
        f"⏳ В обработке: {float(user.balance_hold):.0f}₽\n"
        f"📝 Всего подано заявок: {stats['total']}\n"
        f"✅ Успешных сделок (куплено): {stats['successful']}"
    )
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=scout_cabinet_kb())


async def scout_statistics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from database.models import UserRole

    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user or user.role != UserRole.SCOUT:
        await update.effective_message.reply_text(
            "Статистика доступна скаутам. Выберите роль скаута через /start."
        )
        return
    stats = await crud.get_scout_statistics(user.id)
    await update.effective_message.reply_text(
        "📊 Моя статистика за всё время\n\n"
        f"📝 Всего подано заявок: {stats['total']}\n"
        f"✅ Успешных сделок: {stats['successful']}\n"
        f"⏳ На модерации: {stats['pending']}\n"
        f"🛒 Ожидают покупки: {stats['awaiting_purchase']}\n"
        f"📈 Доля успешных сделок: {stats['success_rate']:.1f}%\n\n"
        "Успешная сделка — покупка контакта перекупщиком без возврата.\n"
        "Процент считается от всех поданных заявок. Незавершённые анкеты не учитываются."
    )


async def rules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "📚 Правила работы:\n"
        "1. Указывайте только проверенную информацию о товаре.\n"
        "2. Контакт продавца передаётся честно — без фейков.\n"
        "3. Уровень и ставка растут с числом успешных сделок.\n"
        "4. За подтверждённый фейк — предупреждение и потеря холда.\n"
        "5. В случае спора ответьте в течение 24 часов с получения запроса. Решение принимает администратор.\n"
        "6. Не помещайте контакты продавца в открытые поля и на фото. Указывайте имя, которым представились продавцу."
    )


# --------------------------------------------------------------------------
# Запрос выплаты (раздел 4 + 6 ТЗ)
# --------------------------------------------------------------------------


async def payout_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    from database.models import UserRole

    if not user or user.role != UserRole.SCOUT:
        await query.message.reply_text("Сначала выберите роль скаута через /start.")
        return ConversationHandler.END
    if float(user.balance_available) <= 0:
        await query.message.reply_text("На балансе нет средств, доступных к выводу.")
        return ConversationHandler.END
    if not user.offer_accepted:
        await query.message.reply_text(
            "Перед первым выводом необходимо принять публичную оферту. Затем нажмите «Запросить выплату» ещё раз.",
            reply_markup=offer_kb(),
        )
        return ConversationHandler.END
    clear_payout(context)
    context.user_data["payout_user_id"] = user.id
    await query.message.reply_text(
        (
            "🧪 Тест. Укажите номер телефона или карты только в виде вымышленного примера или отправьте ТЕСТ. "
            "Реальные данные не нужны."
            if PAYMENTS_TEST_MODE
            else "Укажите номер телефона или карты для этой выплаты."
        )
        + "\nДля отмены отправьте /cancel.",
        reply_markup=back_menu_kb(),
    )
    return PAYOUT_DETAILS


def clear_payout(context) -> None:
    for key in (
        "payout_user_id",
        "payout_net",
        "payout_tax",
        "payout_gross",
        "payout_details",
        "payout_key",
        "payout_type",
    ):
        context.user_data.pop(key, None)


def validate_payout_details(raw: str) -> str | None:
    raw = raw.strip()
    if len(raw) > 64 or not re.fullmatch(r"[+0-9 ()-]+", raw):
        return None
    digits = re.sub(r"[^0-9]", "", raw)
    return digits if 10 <= len(digits) <= 19 else None


async def payout_details_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    demo = PAYMENTS_TEST_MODE and update.message.text.strip().casefold() == "тест"
    details = "ТЕСТ" if demo else validate_payout_details(update.message.text)
    if not details:
        await update.message.reply_text(
            "Проверьте реквизиты: нужен номер телефона или карты (от 10 до 19 цифр). Для отмены — /cancel."
        )
        return PAYOUT_DETAILS
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user or user.id != context.user_data.get("payout_user_id") or float(user.balance_available) <= 0:
        clear_payout(context)
        await update.message.reply_text(
            "Запрос выплаты устарел. Откройте кабинет заново.", reply_markup=scout_main_menu_kb()
        )
        return ConversationHandler.END
    from database.models import PaymentType

    net, tax = calc_payout(float(user.balance_available), user.payment_type == PaymentType.SELF_EMPLOYED)
    if PAYMENTS_TEST_MODE:
        details = "ТЕСТ"
    context.user_data.update(
        payout_details=details,
        payout_gross=float(user.balance_available),
        payout_net=net,
        payout_tax=tax,
        payout_key=secrets.token_hex(8),
        payout_type=user.payment_type,
    )
    await update.message.reply_text(
        f"💸 Запрос на выплату\n\nСумма с баланса: {float(user.balance_available):.2f}₽\n"
        f"К выплате по настройкам платформы: {net:.2f}₽\n"
        f"Реквизиты: {details if PAYMENTS_TEST_MODE else '•••• ' + details[-4:]}\n\nПодтвердить?",
        reply_markup=payout_confirm_kb(context.user_data["payout_key"]),
    )
    return PAYOUT_CONFIRM


async def cancel_payout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    clear_payout(context)
    await update.effective_message.reply_text("Запрос выплаты отменён.", reply_markup=scout_main_menu_kb())
    return ConversationHandler.END


async def payout_confirmed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    parts = query.data.split(":")
    if len(parts) != 3 or parts[-1] != context.user_data.get("payout_key"):
        await query.answer("Эта кнопка устарела. Используйте последнее сообщение.", show_alert=True)
        return PAYOUT_CONFIRM
    await query.answer()
    if parts[1] == "cancel":
        clear_payout(context)
        await query.edit_message_text("Запрос на выплату отменён.")
        return ConversationHandler.END
    user_id = context.user_data.get("payout_user_id")
    details = context.user_data.get("payout_details")
    gross = context.user_data.get("payout_gross", 0)
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if (
        not user
        or user.id != user_id
        or not details
        or gross <= 0
        or float(user.balance_available) < gross
        or user.payment_type != context.user_data.get("payout_type")
        or not user.offer_accepted
    ):
        clear_payout(context)
        await query.edit_message_text("Запрос выплаты устарел. Создайте новый запрос из кабинета.")
        return ConversationHandler.END
    clear_payout(context)
    if PAYMENTS_TEST_MODE:
        try:
            await context.bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=f"🧪 ТЕСТОВАЯ заявка на вывод\nСкаут #{user.id} · {gross:.2f} ₽\n"
                "Без реквизитов и переводов. Баланс не изменён.",
            )
            result_text = "🧪 Тестовая заявка отправлена. Деньги не переводились, баланс сохранён."
        except TelegramError:
            result_text = "Тестовая заявка не доставлена. Денег не списано."
        await query.edit_message_text(result_text)
        return ConversationHandler.END

    from config import JUMP_FINANCE_API_KEY
    from database.models import PaymentType
    from keyboards import admin_payout_kb

    try:
        order = await crud.create_payout_request(user.id, gross, user.payment_type)
    except ValueError as exc:
        await query.edit_message_text(str(exc))
        return ConversationHandler.END
    if JUMP_FINANCE_API_KEY:
        result = await request_payout(
            telegram_id=user.telegram_id,
            username=user.username,
            phone=details,
            inn=user.inn,
            gross_amount=gross,
            is_self_employed=user.payment_type == PaymentType.SELF_EMPLOYED,
        )
        if result.success:
            await crud.finish_payout(order.id)
            await query.edit_message_text(
                f"Выплата №{order.id} отправлена. Сумма {result.amount_sent:.2f} ₽."
            )
            return ConversationHandler.END
        note = "Ответ сервиса требует сверки. Не переводите повторно. Проверьте статус перед закрытием."
    else:
        note = f"Ручная выплата. Реквизиты {details}. Подтверждайте только после проверки перевода."
    try:
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=f"Заявка на выплату №{order.id}. Скаут #{user.id}.\nС баланса {gross:.2f} ₽.\n{note}",
            reply_markup=admin_payout_kb(order.id),
        )
    except TelegramError:
        logger.warning("Нужна сверка выплаты №%s через /issues.", order.id)
    await query.edit_message_text(f"Выплата №{order.id} ожидает сверки. Повторять заявку не нужно.")
    return ConversationHandler.END


async def payout_interrupted(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Пользователь нажал кнопку меню во время запроса выплаты — отменяем и выполняем запрос."""
    clear_payout(context)
    text = update.message.text
    if text == "📝 Подать заявку":
        await update.message.reply_text("Запрос выплаты отменён.", reply_markup=scout_main_menu_kb())
        # Перенаправляем в анкету через меню — пользователь сам нажмёт кнопку
    elif text == "💼 Мой кабинет":
        user = await crud.get_user_by_tg_id(update.effective_user.id)
        from database.crud import calc_effective_rate, get_loyalty_bonus_percent
        from database.models import PaymentType as PT

        monthly = int(user.monthly_deals)
        base_rate = user.scout_rate
        effective = calc_effective_rate(user)
        bonus_pct = get_loyalty_bonus_percent(monthly + 1) if user.payment_type == PT.SELF_EMPLOYED else 0
        if user.payment_type == PT.SELF_EMPLOYED:
            payment_line = "⚡️ Самозанятость (вывод 24/7)"
            loyalty_line = f"📈 Сделок в месяце: {monthly} → бонус +{bonus_pct}%\n"
            rate_line = (
                f"💵 За следующую сделку: {base_rate}₽ × (1 + {bonus_pct}%) = <b>{effective:.2f}₽/сделка</b>"
            )
        else:
            payment_line = "📅 Выплата 1 раз в месяц"
            loyalty_line = ""
            rate_line = f"💵 За следующую сделку: <b>{base_rate}₽/сделка</b>"
        text_out = (
            f"👤 <b>Мой кабинет</b>\n\n"
            f"🏅 Уровень: {LEVEL_TITLES[user.scout_level.value]}\n"
            f"{rate_line}\n"
            f"💳 Тип выплат: {payment_line}\n\n"
            f"{loyalty_line}"
            f"💰 Доступно к выводу: <b>{float(user.balance_available):.2f}₽</b>\n"
            f"⏳ В обработке: {float(user.balance_hold):.0f}₽"
        )
        await update.message.reply_text(text_out, parse_mode="HTML", reply_markup=scout_cabinet_kb())
    else:
        await update.message.reply_text("Запрос выплаты отменён.", reply_markup=scout_main_menu_kb())
    return ConversationHandler.END


payout_conversation = ConversationHandler(
    entry_points=[CallbackQueryHandler(payout_request, pattern=r"^payout:request$")],
    states={
        PAYOUT_DETAILS: [MessageHandler(INPUT_TEXT, payout_details_received)],
        PAYOUT_CONFIRM: [
            CallbackQueryHandler(payout_confirmed, pattern=r"^payout:(confirm|cancel)(:[a-f0-9]{16})?$")
        ],
    },
    fallbacks=[
        CommandHandler("cancel", cancel_payout),
        MessageHandler(MENU_FILTER, payout_interrupted),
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
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📤 Поделиться ссылкой",
                        url=f"https://t.me/share/url?url={ref_link}&text=Присоединяйся+к+AppleHub+%E2%80%94+зарабатывай+на+б%2Fу+iPhone%21",
                    )
                ]
            ]
        ),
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
        parse_mode="HTML",
    )


scout_cabinet_handler = MessageHandler(filters.Regex(r"^💼 Мой кабинет$"), scout_cabinet)
scout_statistics_handler = MessageHandler(filters.Regex(r"^📊 Моя статистика$"), scout_statistics)
scout_rules_handler = MessageHandler(filters.Regex(r"^📚 Правила работы$"), rules)
referral_handler = MessageHandler(filters.Regex(r"^👥 Реферальная программа$"), referral_program)
after_deal_new_callback = CallbackQueryHandler(after_deal_new, pattern=r"^after_deal:new$")
after_deal_menu_callback = CallbackQueryHandler(after_deal_menu, pattern=r"^after_deal:menu$")
offer_accept_callback = CallbackQueryHandler(offer_accept, pattern=r"^offer:accept$")


async def notify_meeting(bot, deal):
    try:
        await bot.send_message(
            chat_id=ADMIN_CHAT_ID, text=f"Ответ скаута по заявке #{deal.id}\n{deal.meeting_feedback}"
        )
    except TelegramError:
        logger.warning("Ответ по заявке #%s сохранён для /issues.", deal.id)
        return False
    await crud.notification_sent(deal.id, "meeting")
    return True


async def scout_meeting_ok(update, context):
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    scout = await crud.get_user_by_tg_id(update.effective_user.id)
    if not scout or not await crud.save_meeting_feedback(deal_id, scout.id, "Встреча состоялась"):
        await query.answer("Ответ уже записан или заявка недоступна.", show_alert=True)
        return
    await crud.notification_sent(deal_id, "meeting")
    await query.answer("Спасибо за подтверждение!")
    await query.edit_message_text(f"✅ Встреча по заявке #{deal_id} состоялась.")


async def scout_meeting_fail(update, context):
    query = update.callback_query
    deal = await crud.get_deal(int(query.data.split(":")[1]))
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not deal or not user or deal.scout_id != user.id or not deal.buyer_id or deal.meeting_feedback:
        await query.answer("Ответ уже записан или заявка недоступна.", show_alert=True)
        return ConversationHandler.END
    await query.answer()
    context.user_data["meeting_deal_id"] = deal.id
    await query.message.reply_text(
        f"Опишите, что произошло на встрече по заявке #{deal.id}, до 1000 символов. Отмена /cancel."
    )
    return MEETING_NOTE


async def meeting_note(update, context):
    note = update.message.text.strip()
    if not 1 <= len(note) <= 1000:
        await update.message.reply_text("Опишите ситуацию одним сообщением до 1000 символов.")
        return MEETING_NOTE
    deal_id = context.user_data.pop("meeting_deal_id", None)
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if (
        not deal_id
        or not user
        or not await crud.save_meeting_feedback(deal_id, user.id, "Встреча не состоялась. " + note)
    ):
        await update.message.reply_text("Ответ уже записан или заявка недоступна.")
        return ConversationHandler.END
    await notify_meeting(context.bot, await crud.get_deal(deal_id))
    await update.message.reply_text(f"Спасибо, пояснение по заявке #{deal_id} сохранено.")
    return ConversationHandler.END


scout_meeting_ok_callback = CallbackQueryHandler(scout_meeting_ok, pattern=r"^scout_meeting_ok:\d+$")
