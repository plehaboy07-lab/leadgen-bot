"""
Функционал байера (раздел 5 ТЗ):
- Лента предложений — свайп-механика внутри бота (1 карточка на экране,
  👎 «Дальше» / 👍 «Хочу купить», карточка редактируется на месте — как в Тиндере)
- Мой тариф / Баланс — покупка пакетов/подписки
- Открытие контакта из карточки
- Отзыв через 12 часов -> разморозка холда / спор
"""
import json
from html import escape

from telegram import InputMediaPhoto, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import ADMIN_CHAT_ID, BOT_USERNAME, BUYER_PLANS, JUMP_PAYMENT_URL, PAYMENTS_TEST_MODE
from handlers.access import buyer_only
import payments
from database import crud
from database.crud import NotEnoughCredits
from database.models import BuyerPlanCode, DealStatus
from keyboards import admin_dispute_kb, admin_payment_kb, buyer_plans_kb, payment_claim_kb, dispute_category_kb, open_contact_kb, swipe_kb, swipe_confirm_kb, swipe_next_kb
from states import DISPUTE_CATEGORY, DISPUTE_PROOF, DISPUTE_REASON, UD_DISPUTE_DEAL_ID

UD_FEED_QUEUE = "feed_queue"
UD_FEED_POS = "feed_pos"
UD_CARD_EXTRA = "card_extra_ids"  # id сообщений-альбома текущей карточки


# --------------------------------------------------------------------------
# Лента предложений — свайп-механика
# --------------------------------------------------------------------------

def _all_photos(deal) -> list[str]:
    return json.loads(deal.photo_file_ids) if deal.photo_file_ids else []


def _card_photo(deal) -> str | None:
    """Одно фото — крепим к самой карточке. Если фото несколько — они идут альбомом, карточка текстовая."""
    photos = _all_photos(deal)
    return photos[0] if len(photos) == 1 else None


async def _send_card(bot, chat_id: int, context, deal, caption: str, reply_markup) -> None:
    """Отправляет карточку. Несколько фото — все альбомом (по 10), затем текстовая карточка с кнопками."""
    photos = _all_photos(deal)
    extra_ids: list[int] = []
    if len(photos) > 1:
        for i in range(0, len(photos), 10):
            chunk = photos[i:i + 10]
            if len(chunk) == 1:
                extra_ids.append((await bot.send_photo(chat_id=chat_id, photo=chunk[0])).message_id)
            else:
                msgs = await bot.send_media_group(chat_id=chat_id, media=[InputMediaPhoto(media=p) for p in chunk])
                extra_ids += [m.message_id for m in msgs]
        await bot.send_message(chat_id=chat_id, text=caption, reply_markup=reply_markup, parse_mode="HTML")
    elif photos:
        await bot.send_photo(chat_id=chat_id, photo=photos[0], caption=caption, reply_markup=reply_markup, parse_mode="HTML")
    else:
        await bot.send_message(chat_id=chat_id, text=caption, reply_markup=reply_markup, parse_mode="HTML")
    context.user_data[UD_CARD_EXTRA] = extra_ids


async def _clear_card_extra(bot, chat_id: int, context) -> None:
    for message_id in context.user_data.pop(UD_CARD_EXTRA, []):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass


def _card_caption(deal) -> str:
    meeting = f"\n\n⏰ <b>ВРЕМЯ ВСТРЕЧИ: {escape(deal.meeting_time)}</b>" if deal.meeting_time else ""
    return (
        f"📱 Модель: {escape(deal.model_name or '')}\n"
        f"🔋 АКБ: {deal.battery_percent}%\n"
        f"🛠 Состояние/Комплект: {escape(deal.defects_description or '')}\n"
        f"📍 Район: {escape(deal.district or '')}\n"
        f"💰 Цена: {deal.price} руб."
        f"{meeting}"
    )


async def _next_available_deal(context: ContextTypes.DEFAULT_TYPE):
    """
    Идёт по очереди ID, пропуская заявки, которые успели уйти из ленты
    (купил кто-то другой, пока этот байер свайпал). Возвращает None, если очередь кончилась.
    """
    queue = context.user_data.get(UD_FEED_QUEUE, [])
    pos = context.user_data.get(UD_FEED_POS, 0)

    while pos < len(queue):
        deal = await crud.get_deal(queue[pos])
        pos += 1
        if deal and deal.status == DealStatus.IN_FEED:
            context.user_data[UD_FEED_POS] = pos
            return deal

    context.user_data[UD_FEED_POS] = pos
    return None


@buyer_only
async def feed_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    # Пересчёт за последний месяц: бан снимается сам, когда плохие сделки выпадают из окна
    is_banned, _, _ = await crud.refresh_buyer_antifraud(buyer.id)
    buyer.is_shadow_banned = is_banned
    context.user_data[UD_FEED_QUEUE] = await crud.get_feed_deal_ids(shadow_banned=buyer.is_shadow_banned)
    context.user_data[UD_FEED_POS] = 0

    deal = await _next_available_deal(context)
    if not deal:
        await update.message.reply_text("Сейчас в ленте нет доступных предложений. Загляните позже.")
        return

    context.user_data[UD_CARD_EXTRA] = []
    await _send_card(context.bot, update.effective_chat.id, context, deal, _card_caption(deal), swipe_kb(deal.id))


async def _edit_card(query, caption: str, reply_markup, photo: str | None) -> None:
    """Меняет текущую карточку на новую без удаления сообщения — эффект свайпа."""
    if photo:
        await query.edit_message_media(media=InputMediaPhoto(media=photo, caption=caption, parse_mode="HTML"), reply_markup=reply_markup)
    elif query.message.photo:
        await query.edit_message_caption(caption=caption, reply_markup=reply_markup, parse_mode="HTML")
    else:
        await query.edit_message_text(text=caption, reply_markup=reply_markup, parse_mode="HTML")


async def _render_next_card(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    deal = await _next_available_deal(context)
    chat_id = query.message.chat_id
    had_album = bool(context.user_data.get(UD_CARD_EXTRA))

    if not deal:
        await _clear_card_extra(context.bot, chat_id, context)
        await _edit_card(query, "Это все предложения на сейчас. Загляните позже 🙂", reply_markup=None, photo=None)
        return

    # Альбом или текстовая карточка: редактировать на месте нельзя — убираем старое и шлём новую
    if len(_all_photos(deal)) > 1 or had_album or not query.message.photo:
        await _clear_card_extra(context.bot, chat_id, context)
        try:
            await query.message.delete()
        except Exception:
            pass
        await _send_card(context.bot, chat_id, context, deal, _card_caption(deal), swipe_kb(deal.id))
        return

    await _edit_card(query, _card_caption(deal), swipe_kb(deal.id), photo=_card_photo(deal))


@buyer_only
async def swipe_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """👎 Дальше — просто показываем следующую карточку."""
    query = update.callback_query
    await query.answer()
    await _render_next_card(query, context)


@buyer_only
async def swipe_buy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """👍 Хочу купить — показываем подтверждение, чтобы избежать мискликов."""
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    deal = await crud.get_deal(deal_id)
    if not deal or deal.status != DealStatus.IN_FEED:
        await query.answer("Это предложение уже недоступно.", show_alert=True)
        await _render_next_card(query, context)
        return

    await query.answer()
    caption = (
        _card_caption(deal) +
        "\n\n❓ <b>Подтвердите покупку</b> — спишется 1 открытие контакта.\n"
        "Отменить после подтверждения будет нельзя."
    )
    await _edit_card(query, caption, swipe_confirm_kb(deal_id), photo=_card_photo(deal))


@buyer_only
async def swipe_buy_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """✅ Подтвердить покупку — списываем открытие и показываем контакт + инструкцию."""
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)

    try:
        deal = await crud.buy_deal_contact(deal_id, buyer.id)
    except NotEnoughCredits:
        await query.answer("Открытий не осталось — пополните баланс в «💳 Мой тариф / Баланс».", show_alert=True)
        return

    await query.answer("Контакт открыт ✅")

    # Карточка с контактом
    caption = _card_caption(deal) + f"\n\n☎️ <b>Контакт продавца:</b> {escape(deal.seller_contact or '')}"
    await _edit_card(query, caption, swipe_next_kb(), photo=_card_photo(deal))

    # Инструкция по коммуникации + дисклеймер о маркировке
    scout_name = escape(deal.scout_name_used or "представитель платформы")
    meeting = escape(deal.meeting_time or "уточните у продавца")
    instruction = (
        "📋 <b>Инструкция по коммуникации</b>\n\n"
        f"👤 <b>Продавец знает вас под именем: {scout_name}</b>\n"
        "Представьтесь именно так — иначе продавец может не понять, кто вы.\n\n"
        f"⏰ <b>Договорённость о встрече: {meeting}</b>\n"
        "Не меняйте время и место без согласования с продавцом.\n\n"
        "💬 <b>Как начать разговор:</b>\n"
        f"«Здравствуйте, меня зовут {scout_name}, я вам писал насчёт {escape(deal.model_name or '')}. "
        "Подтверждаете встречу?»\n\n"
        "✅ <b>Что уточнить до встречи:</b>\n"
        "• Телефон ещё в наличии и не продан?\n"
        "• Место встречи удобно?\n"
        "• Комплектация на месте (коробка, зарядка)?\n\n"
        "❌ Если что-то не так — кнопка «Проблема с лидом» в уведомлении об отзыве."
    )
    await context.bot.send_message(
        chat_id=update.effective_user.id,
        text=instruction,
        parse_mode="HTML"
    )


@buyer_only
async def swipe_buy_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """❌ Отмена — возвращаемся к карточке без списания."""
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    await query.answer("Отменено.")
    deal = await crud.get_deal(deal_id)
    if deal and deal.status == DealStatus.IN_FEED:
        await _edit_card(query, _card_caption(deal), swipe_kb(deal_id), photo=_card_photo(deal))
    else:
        await _render_next_card(query, context)


@buyer_only
async def swipe_continue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """➡️ Следующее предложение — после успешной покупки продолжаем листать ленту."""
    query = update.callback_query
    await query.answer()
    await _render_next_card(query, context)


@buyer_only
async def buy_contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Открытие контакта по кнопке из карточки, опубликованной в отдельном канале-ленте
    (FEED_CHANNEL_ID, см. handlers/admin.py::mod_approve) — отдельный путь от свайп-ленты в боте.
    """
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)

    # Проверяем доступность личного чата до списания открытия.
    await context.bot.send_chat_action(chat_id=update.effective_user.id, action="typing")

    try:
        deal = await crud.buy_deal_contact(deal_id, buyer.id)
    except NotEnoughCredits:
        await query.answer("Открытий не осталось — пополните баланс.", show_alert=True)
        return

    await query.answer()
    # Карточка канала общая для всех: контакт отправляется только покупателю в личку.
    await context.bot.send_message(
        chat_id=update.effective_user.id,
        text=f"Заявка #{deal.id}\n☎️ Контакт продавца: {deal.seller_contact}",
    )
    await query.edit_message_reply_markup(reply_markup=None)


# --------------------------------------------------------------------------
# Мой тариф / Баланс
# --------------------------------------------------------------------------

@buyer_only
async def my_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await crud.get_user_by_tg_id(update.effective_user.id)

    if user.subscription_until:
        status = f"VIP-подписка активна до {user.subscription_until:%d.%m.%y}"
    else:
        status = f"Доступно открытий: {user.buyer_credits}"

    await update.message.reply_text(
        f"{status}\n\nВыберите тариф для пополнения:",
        reply_markup=buyer_plans_kb(show_trial=not user.used_trial),
    )


@buyer_only
async def buy_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    plan_code_str = query.data.split(":")[1]
    plan_code = BuyerPlanCode(plan_code_str)
    plan = BUYER_PLANS[plan_code.value]

    user = await crud.get_user_by_tg_id(update.effective_user.id)

    if plan_code == BuyerPlanCode.TRIAL and user.used_trial:
        await query.edit_message_text("Пробный тариф уже был использован.")
        return

    if PAYMENTS_TEST_MODE:
        await crud.apply_buyer_plan(user.id, plan_code)
        await query.edit_message_text(
            f"🧪 Тестовый режим. Тариф «{plan['title']}» начислен бесплатно, без реальных денег."
        )
        return

    if JUMP_PAYMENT_URL:
        await query.edit_message_text(
            f"Тариф «{plan['title']}» — {plan['price']}₽.\n\n"
            f"1. Оплатите {plan['price']}₽ по ссылке:\n{JUMP_PAYMENT_URL}\n\n"
            "2. После оплаты нажмите «✅ Я оплатил». Администратор проверит платёж и подключит тариф.",
            reply_markup=payment_claim_kb(plan_code.value),
        )
        return

    if not payments.PAYMENTS_ENABLED:
        await query.edit_message_text("Оплата пока не настроена. Обратитесь к администратору для подключения тарифа.")
        return

    return_url = f"https://t.me/{BOT_USERNAME}" if BOT_USERNAME else "https://t.me"
    confirmation_url = await payments.create_payment(user.telegram_id, plan_code, return_url)

    await query.edit_message_text(
        f"Тариф «{plan['title']}» — {plan['price']}₽.\n\n"
        f"Оплатите по ссылке ниже. Тариф подключится автоматически в течение пары секунд "
        f"после оплаты — отдельное сообщение пришлёт бот:\n\n{confirmation_url}"
    )


@buyer_only
async def payment_claim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Байер нажал «Я оплатил» — отправляем заявку админу на проверку."""
    query = update.callback_query
    await query.answer()
    plan_code = BuyerPlanCode(query.data.split(":")[1])
    plan = BUYER_PLANS[plan_code.value]
    user = await crud.get_user_by_tg_id(update.effective_user.id)

    await context.bot.send_message(
        chat_id=ADMIN_CHAT_ID,
        text=(
            f"💳 <b>Заявка на подтверждение оплаты</b>\n"
            f"Байер: @{user.username or user.full_name or '—'} (TG ID {user.telegram_id})\n"
            f"Тариф: {plan['title']}\n"
            f"Сумма: <b>{plan['price']}₽</b>\n\n"
            f"Сверьте поступление в кабинете Jump Finance."
        ),
        parse_mode="HTML",
        reply_markup=admin_payment_kb(user.id, plan_code.value),
    )
    await query.edit_message_text(
        f"✅ Заявка отправлена. Тариф «{plan['title']}» подключим сразу после проверки оплаты."
    )


# --------------------------------------------------------------------------
# Отзыв байера (раздел 5 ТЗ) — кнопки приходят из jobs.py через 12 часов
# --------------------------------------------------------------------------

@buyer_only
async def review_ok(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    deal_id = int(query.data.split(":")[1])
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    await crud.mark_deal_success(deal_id, buyer_id=buyer.id)
    await query.edit_message_text("Спасибо за отзыв! Сделка закрыта как успешная ✅")


@buyer_only
async def review_bad_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    deal_id = int(query.data.split(":")[1])
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    deal = await crud.get_deal(deal_id)
    if not deal or deal.buyer_id != buyer.id or deal.status != DealStatus.SOLD:
        await query.edit_message_text("Спор по этой сделке недоступен.")
        return ConversationHandler.END
    context.user_data[UD_DISPUTE_DEAL_ID] = deal_id
    await query.edit_message_text(
        "Выберите причину проблемы с лидом:",
        reply_markup=dispute_category_kb(deal_id)
    )
    return DISPUTE_CATEGORY


@buyer_only
async def dispute_category_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":", 2)
    deal_id = int(parts[1])
    category = parts[2]
    context.user_data[UD_DISPUTE_DEAL_ID] = deal_id
    context.user_data["dispute_category"] = category
    await query.edit_message_text(
        "📎 <b>Прикрепите доказательство</b>\n\n"
        "Отправьте фото или скриншот:\n"
        "• Фото дефекта устройства\n"
        "• Скриншот переписки с продавцом\n"
        "• Любое подтверждение проблемы\n\n"
        "<i>Без доказательства спор не принимается — "
        "сделка автоматически признаётся успешной.</i>",
        parse_mode="HTML"
    )
    return DISPUTE_PROOF


@buyer_only
async def dispute_proof_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deal_id = context.user_data.get(UD_DISPUTE_DEAL_ID)
    category = context.user_data.get("dispute_category", "")

    if not deal_id:
        await update.message.reply_text("Не нашёл сделку. Обратитесь к администратору.")
        return ConversationHandler.END

    proof_file_id = ""
    proof_text = ""
    if update.message.photo:
        proof_file_id = update.message.photo[-1].file_id
        proof_text = "📷 фото"
    elif update.message.document:
        proof_file_id = update.message.document.file_id
        proof_text = "📎 файл"
    elif update.message.text:
        await update.message.reply_text("Прикрепите фото или файл с доказательством. Текстового сообщения недостаточно.")
        return DISPUTE_PROOF

    category_labels = {
        "defect": "Дефект устройства",
        "no_show": "Продавец не пришёл",
        "price_change": "Цена изменилась",
        "no_answer": "Продавец не отвечает",
        "fake": "Фейковое объявление",
        "already_sold": "Телефон уже продан",
    }
    category_label = category_labels.get(category, category)
    reason = f"{category_label}. Доказательство: {proof_text or 'не прикреплено'}"

    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    deal = await crud.open_dispute(deal_id, reason, category=category, proof_file_id=proof_file_id, buyer_id=buyer.id)
    context.user_data.pop(UD_DISPUTE_DEAL_ID, None)
    context.user_data.pop("dispute_category", None)

    await update.message.reply_text(
        f"✅ Спор зарегистрирован.\nКатегория: <b>{category_label}</b>\n"
        "Администратор рассмотрит его в ближайшее время.",
        parse_mode="HTML"
    )

    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    is_banned, purchases, disputes = await crud.refresh_buyer_antifraud(buyer.id)  # за последний месяц
    buyer.is_shadow_banned = is_banned
    win_rate = round((purchases - disputes) / purchases * 100) if purchases > 0 else 100
    shadow_note = "\n🚫 <b>ТЕНЕВОЙ БАН АКТИВИРОВАН</b>" if buyer.is_shadow_banned else ""

    admin_text = (
        f"⚠️ <b>Спор по заявке #{deal.id}</b>\n"
        f"Модель: {deal.model_name}\n"
        f"Категория: <b>{category_label}</b>\n\n"
        f"👤 Байер: @{buyer.username or buyer.full_name}\n"
        f"📊 Успешность байера за 30 дней: {win_rate}% "
        f"({purchases} покупок, {disputes} споров){shadow_note}"
    )

    if proof_file_id:
        send_proof = context.bot.send_photo if update.message.photo else context.bot.send_document
        file_arg = {"photo": proof_file_id} if update.message.photo else {"document": proof_file_id}
        await send_proof(
            chat_id=ADMIN_CHAT_ID, **file_arg,
            caption=admin_text, parse_mode="HTML",
            reply_markup=admin_dispute_kb(deal.id)
        )
    else:
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID, text=admin_text,
            parse_mode="HTML", reply_markup=admin_dispute_kb(deal.id)
        )
    return ConversationHandler.END


async def support_dispute_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "Если есть проблема со сделкой — используйте кнопку «❌ Проблема с лидом» "
        "в уведомлении об отзыве (приходит через 12 часов после покупки контакта).\n\n"
        "Для других вопросов обратитесь к администратору."
    )
    return ConversationHandler.END


dispute_conversation = ConversationHandler(
    entry_points=[CallbackQueryHandler(review_bad_start, pattern=r"^review_bad:")],
    states={
        DISPUTE_CATEGORY: [CallbackQueryHandler(dispute_category_chosen, pattern=r"^dispute_cat:")],
        DISPUTE_PROOF: [
            MessageHandler(filters.PHOTO | filters.Document.ALL, dispute_proof_received),
            MessageHandler(filters.TEXT & ~filters.COMMAND, dispute_proof_received),
        ],
    },
    fallbacks=[],
    name="dispute_conversation",
    persistent=False,
)

@buyer_only
async def purchase_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """История покупок байера."""
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    deals = await crud.get_buyer_purchases(buyer.id)

    if not deals:
        await update.message.reply_text("У вас пока нет купленных контактов.")
        return

    status_labels = {
        "sold": "⏳ Ожидает отзыва",
        "success": "✅ Успешно",
        "dispute": "⚠️ Спор",
        "refunded": "↩️ Возврат",
    }

    lines = [f"📋 <b>История покупок</b> ({len(deals)} шт.)\n"]
    for i, deal in enumerate(deals[:20], 1):
        status = status_labels.get(deal.status.value, deal.status.value)
        date = deal.sold_at.strftime("%d.%m.%y") if deal.sold_at else "—"
        lines.append(
            f"{i}. {deal.model_name or '?'} | {deal.price:.0f}₽ | {date} | {status}"
        )
    if len(deals) > 20:
        lines.append(f"\n...и ещё {len(deals) - 20} покупок.")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def platform_rules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from keyboards import BUYER_PLATFORM_RULES
    await update.message.reply_text(BUYER_PLATFORM_RULES, parse_mode="HTML")


feed_handler = MessageHandler(filters.Regex(r"^📱 Лента предложений$"), feed_start)
my_plan_handler = MessageHandler(filters.Regex(r"^💳 Мой тариф / Баланс$"), my_plan)
support_handler = MessageHandler(filters.Regex(r"^🆘 Поддержка / Спор$"), support_dispute_entry)
purchase_history_handler = MessageHandler(filters.Regex(r"^📋 История покупок$"), purchase_history)
buy_plan_callback = CallbackQueryHandler(buy_plan, pattern=r"^plan:")
payment_claim_callback = CallbackQueryHandler(payment_claim, pattern=r"^paid:")
buy_contact_callback = CallbackQueryHandler(buy_contact, pattern=r"^buy:\d+$")
swipe_skip_callback = CallbackQueryHandler(swipe_skip, pattern=r"^swipe_skip:\d+$")
swipe_buy_callback = CallbackQueryHandler(swipe_buy, pattern=r"^swipe_buy:\d+$")
swipe_buy_confirm_callback = CallbackQueryHandler(swipe_buy_confirm, pattern=r"^swipe_confirm:\d+$")
swipe_buy_cancel_callback = CallbackQueryHandler(swipe_buy_cancel, pattern=r"^swipe_cancel:\d+$")
swipe_continue_callback = CallbackQueryHandler(swipe_continue, pattern=r"^swipe_continue$")
review_ok_callback = CallbackQueryHandler(review_ok, pattern=r"^review_ok:")
