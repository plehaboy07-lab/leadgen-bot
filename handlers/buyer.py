"""
Функционал байера (раздел 5 ТЗ):
- Лента предложений — свайп-механика внутри бота (1 карточка на экране,
  👎 «Дальше» / 👍 «Хочу купить», карточка редактируется на месте — как в Тиндере)
- Мой тариф / Баланс — покупка пакетов/подписки
- Открытие контакта из карточки
- Отзыв через 12 часов -> разморозка холда / спор
"""

import json
from datetime import timedelta
import logging
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    CallbackQueryHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import payments
from config import (
    ADMIN_CHAT_ID,
    BOT_USERNAME,
    BUYER_PLANS,
    JUMP_PAYMENT_URL,
    PAYMENTS_TEST_MODE,
)
from database import crud
from database.crud import DealUnavailable, NotEnoughCredits
from database.models import BuyerPlanCode, DealStatus, UserRole
from keyboards import (
    admin_dispute_kb,
    admin_payment_kb,
    buyer_plans_kb,
    dispute_category_kb,
    payment_claim_kb,
    review_request_kb,
    swipe_confirm_kb,
    swipe_kb,
    swipe_next_kb,
)
from states import DISPUTE_CATEGORY, DISPUTE_PROOF, UD_DISPUTE_DEAL_ID
from text_utils import send_text_parts, telegram_length

logger = logging.getLogger(__name__)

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
    # Фото без длинной подписи; полное описание отдельным текстом с кнопками.
    photos = _all_photos(deal)
    extra_ids = []
    for i in range(0, len(photos), 10):
        chunk = photos[i : i + 10]
        if len(chunk) == 1:
            extra_ids.append((await bot.send_photo(chat_id=chat_id, photo=chunk[0])).message_id)
        else:
            messages = await bot.send_media_group(
                chat_id=chat_id, media=[InputMediaPhoto(media=p) for p in chunk]
            )
            extra_ids.extend(m.message_id for m in messages)
    await send_text_parts(bot, chat_id, caption, reply_markup=reply_markup, parse_mode="HTML")
    context.user_data[UD_CARD_EXTRA] = extra_ids


async def _clear_card_extra(bot, chat_id: int, context) -> None:
    for message_id in context.user_data.pop(UD_CARD_EXTRA, []):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            pass


def _card_caption(deal) -> str:
    meeting = f"\n\n⏰ <b>Дата, время, место: {escape(deal.meeting_time)}</b>" if deal.meeting_time else ""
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
        if deal and deal.status == DealStatus.IN_FEED and crud.is_moscow_deal(deal):
            context.user_data[UD_FEED_POS] = pos
            return deal

    context.user_data[UD_FEED_POS] = pos
    return None


async def feed_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    if not buyer or buyer.role != UserRole.BUYER:
        await update.message.reply_text("Сначала выберите роль перекупщика через /start.")
        return
    if crud.restricted(buyer):
        await update.message.reply_text("Доступ к новым предложениям ограничен. История и споры доступны.")
        return
    is_banned, _, _ = await crud.refresh_buyer_antifraud(buyer.id)
    buyer.is_shadow_banned = is_banned
    context.user_data[UD_FEED_QUEUE] = await crud.get_feed_deal_ids(
        shadow_banned=is_banned, buyer_id=buyer.id
    )
    context.user_data[UD_FEED_POS] = 0

    deal = await _next_available_deal(context)
    if not deal:
        await update.message.reply_text("Сейчас в ленте нет доступных предложений. Загляните позже.")
        return

    context.user_data[UD_CARD_EXTRA] = []
    await _send_card(
        context.bot, update.effective_chat.id, context, deal, _card_caption(deal), swipe_kb(deal.id)
    )


async def _edit_card(query, caption: str, reply_markup, photo: str | None) -> None:
    # Новые карточки всегда текстовые. Старые карточки с фото тоже переводим в текст.
    if not query.message.photo and telegram_length(caption) <= 4000:
        await query.edit_message_text(text=caption, reply_markup=reply_markup, parse_mode="HTML")
        return
    await query.edit_message_reply_markup(reply_markup=None)
    await send_text_parts(
        query.get_bot(), query.message.chat_id, caption, reply_markup=reply_markup, parse_mode="HTML"
    )


async def _render_next_card(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = await crud.get_user_by_tg_id(query.from_user.id)
    if not u or crud.restricted(u):
        return await query.message.reply_text("Новые предложения недоступны. История и споры доступны.")
    deal = await _next_available_deal(context)
    chat_id = query.message.chat_id
    had_album = bool(context.user_data.get(UD_CARD_EXTRA))

    if not deal:
        await _clear_card_extra(context.bot, chat_id, context)
        await _edit_card(
            query, "Это все предложения на сейчас. Загляните позже 🙂", reply_markup=None, photo=None
        )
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


async def swipe_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """👎 Дальше — просто показываем следующую карточку."""
    query = update.callback_query
    await query.answer()
    await _render_next_card(query, context)


def terms(user, deal):
    cost = (
        "Действует прежний безлимитный VIP до окончания срока."
        if crud.unlimited(user)
        else "Спишется 1 открытие. Сначала PRO или VIP с ближайшей датой окончания, затем обычные открытия."
    )
    return (
        f"📱 Заявка #{deal.id} · {escape(deal.model_name or '')} · {deal.price} ₽\n{cost}\n\n"
        "В течение <b>17 минут</b> с получения контакта напишите продавцу от имени скаута. "
        "Скажите, кто вас направил. Обязательно загрузите скриншот с именем скаута, адресатом и временем отправки. Скройте лишние данные.\n"
        "До подтверждения следующая покупка недоступна. Если написать невозможно, откройте спор с доказательством. "
        "Оплачивается контакт и договорённость. Отказ от покупки или неудачный торг сами по себе не дают основания для возврата."
    )


async def swipe_buy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """👍 Хочу купить — показываем подтверждение, чтобы избежать мискликов."""
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    deal = await crud.get_deal(deal_id)
    if not deal or deal.status != DealStatus.IN_FEED or not crud.is_moscow_deal(deal):
        await query.answer("Это предложение уже недоступно.", show_alert=True)
        await _render_next_card(query, context)
        return

    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user or user.role != UserRole.BUYER or user.id == deal.scout_id or crud.restricted(user):
        await query.answer("Эта покупка недоступна.", show_alert=True)
        return
    await query.answer()
    caption = terms(user, deal)
    await _edit_card(query, caption, swipe_confirm_kb(deal_id), photo=_card_photo(deal))
    context.user_data["terms_17"] = deal_id


async def _answer(query, message, alert=False):
    try:
        await query.answer(message, show_alert=alert)
    except TelegramError:
        logger.info("Уведомление о нажатии устарело.")


async def _send_contact(bot, buyer, deal, *, first=False):
    # Один короткий запрос содержит сам контакт. Длинное описание идёт отдельно.
    try:
        await bot.send_message(
            chat_id=buyer.telegram_id,
            text=f"☎️ Контакт продавца по заявке #{deal.id} · {deal.model_name or ''}\n{deal.seller_contact}"
            + (
                f"\nНапишите от имени скаута ({deal.scout_name_used or '—'}) в течение 17 минут. Нужен скриншот первого сообщения."
                if deal.needs_proof and deal.contact_pending
                else ""
            ),
            disable_web_page_preview=True,
        )
    except (Forbidden, BadRequest):
        if first:
            await crud.finish_contact_delivery(deal.id, buyer.id, rejected=True)
        return False
    except TelegramError:
        # При таймауте Telegram уже мог принять сообщение. Не продаём тот же контакт второй раз.
        logger.warning("Нет подтверждения доставки контакта #%s. Доступ сохранён в истории.", deal.id)
        return None
    if deal.contact_pending:
        await crud.finish_contact_delivery(deal.id, buyer.id)
    return True


async def _purchase(update, context):
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    try:
        if not buyer:
            raise DealUnavailable("Сначала зарегистрируйтесь через /start.")
        deal = await crud.buy_deal_contact(deal_id, buyer.id, pending_delivery=True)
    except DealUnavailable as exc:
        await _answer(query, str(exc), True)
        return None
    except NotEnoughCredits:
        await _answer(query, "Нет активных открытий. Проверьте раздел «Мой тариф / Баланс».", True)
        return None
    delivered = await _send_contact(context.bot, buyer, deal, first=True)
    if delivered is False:
        await _answer(
            query,
            "Бот не смог написать вам. Покупка отменена, баланс сохранён. Откройте личный чат и нажмите /start.",
            True,
        )
        return None
    if delivered is None:
        await _answer(
            query, f"Доставка #{deal.id} не подтверждена. Повторите бесплатно через «История покупок».", True
        )
        return None
    await _answer(query, "Контакт отправлен в личный чат ✅")
    if deal.feed_message_id:
        from publication import remove

        await remove(context.bot, deal)
    return await crud.get_deal(deal.id)


async def swipe_buy_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if (
        not query.data.startswith("accept17:")
        or query.message.chat_id != update.effective_user.id
        or context.user_data.get("terms_17") != int(query.data.split(":")[1])
    ):
        return await buy_contact(update, context)
    context.user_data.pop("terms_17", None)
    deal = await _purchase(update, context)
    if not deal:
        return
    try:
        await _edit_card(
            query,
            f"Покупка #{deal.id} сохранена в истории. Контакт отправлен в личный чат.",
            swipe_next_kb(),
            photo=None,
        )
    except TelegramError:
        logger.warning("Устарела карточка покупки #%s", deal.id)

    try:
        await _send_details(context.bot, update.effective_user.id, deal)
    except TelegramError:
        logger.warning("Подробности #%s доступны в истории.", deal.id)


async def swipe_buy_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """❌ Отмена — возвращаемся к карточке без списания."""
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    context.user_data.pop("terms_17", None)
    await query.answer("Отменено.")
    deal = await crud.get_deal(deal_id)
    if deal and deal.status == DealStatus.IN_FEED and crud.is_moscow_deal(deal):
        await _edit_card(query, _card_caption(deal), swipe_kb(deal_id), photo=_card_photo(deal))
    else:
        await _render_next_card(query, context)


async def swipe_continue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """➡️ Следующее предложение — после успешной покупки продолжаем листать ленту."""
    query = update.callback_query
    await query.answer()
    await _render_next_card(query, context)


async def buy_contact(update, context):
    query = update.callback_query
    deal = await crud.get_deal(int(query.data.split(":")[1]))
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not deal or deal.status != DealStatus.IN_FEED or not crud.is_moscow_deal(deal):
        return await _answer(query, "Объявление снято или уже недоступно.", True)
    if not user or user.role != UserRole.BUYER or user.id == deal.scout_id or crud.restricted(user):
        return await _answer(query, "Проверьте доступ и роль перекупщика в личном чате с ботом.", True)
    if user.is_shadow_banned and crud.utcnow() - crud.as_utc(deal.approved_at or deal.created_at) < timedelta(
        minutes=10
    ):
        if (await crud.refresh_buyer_antifraud(user.id))[0]:
            return await _answer(query, "Это предложение пока недоступно.", True)
    try:
        await context.bot.send_message(
            chat_id=user.telegram_id,
            text=terms(user, deal),
            parse_mode="HTML",
            reply_markup=swipe_confirm_kb(deal.id),
        )
    except TelegramError:
        return await _answer(query, "Откройте личный чат с ботом и нажмите /start. Списаний нет.", True)
    context.user_data["terms_17"] = deal.id
    await _answer(query, "Условия покупки отправлены в личный чат.", True)


async def _send_details(bot, telegram_id, deal):
    from cases import instructions, buyer_buttons

    deal = await crud.get_deal(deal.id)
    await send_text_parts(
        bot,
        telegram_id,
        _card_caption(deal)
        + "\n\n"
        + escape(instructions(deal))
        + (
            "\n\nСоответствовала ли информация из объявления действительности?"
            if deal.status == DealStatus.SOLD
            else ""
        ),
        parse_mode="HTML",
        reply_markup=buyer_buttons(deal),
    )


async def reopen_contact(update, context):
    query = update.callback_query
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    deal = await crud.get_deal(int(query.data.split(":")[1]))
    if (
        not buyer
        or not deal
        or buyer.id != deal.buyer_id
        or deal.status not in (DealStatus.SOLD, DealStatus.SUCCESS, DealStatus.DISPUTE)
    ):
        await _answer(query, "Контакт недоступен.", True)
        return
    if not await _send_contact(context.bot, buyer, deal):
        await _answer(
            query,
            "Не удалось доставить контакт. Проверьте личный чат с ботом. Повторное открытие бесплатно.",
            True,
        )
        return
    await _answer(query, "Отправлено без списания")
    if deal.contact_pending and deal.feed_message_id:
        from publication import remove

        await remove(context.bot, deal)
    try:
        await _send_details(context.bot, buyer.telegram_id, deal)
    except TelegramError:
        logger.warning("Не отправлены подробности #%s.", deal.id)


# --------------------------------------------------------------------------
# Мой тариф / Баланс
# --------------------------------------------------------------------------


async def my_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    now = crud.utcnow()
    if not user:
        await update.message.reply_text("Нажмите /start.")
        return
    vip = crud.active(user.subscription_until)
    credits = user.buyer_credits if not user.package_expires_at or crud.active(user.package_expires_at) else 0
    status = f"Доступно обычных открытий: {credits}"
    if crud.unlimited(user):
        status += f"\nVIP без лимита до {(user.legacy_until or user.subscription_until):%d.%m.%y}"
    for label, end, n in [
        ("PRO", user.pro_until, user.pro_left),
        ("VIP", user.subscription_until, user.vip_left),
    ]:
        if crud.active(end) and n is not None:
            status += f"\n{label} · осталось {n} до {end:%d.%m.%y}"
    status += "\nPRO и VIP действуют 30 дней. Продление добавляет лимит и срок. VIP включает приоритетный разбор споров. Дополнительные открытия только по вашему выбору."
    if PAYMENTS_TEST_MODE:
        status += "\n🧪 Тестовый режим. Реальных списаний нет."
    await update.message.reply_text(
        f"{status}\n\nВыберите тариф для пополнения:",
        reply_markup=buyer_plans_kb(show_trial=not user.used_trial, vip=vip),
    )


async def buy_plan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    plan_code_str = query.data.split(":")[1]
    plan_code = BuyerPlanCode(plan_code_str)
    plan = BUYER_PLANS[plan_code.value]

    user = await crud.get_user_by_tg_id(update.effective_user.id)

    if user and crud.restricted(user):
        await query.edit_message_text("Подключение тарифов приостановлено до снятия ограничения.")
        return
    if not user or user.role != UserRole.BUYER:
        await query.edit_message_text("Выберите роль перекупщика через /start.")
        return
    if plan_code == BuyerPlanCode.VIP_EXTRA and not crud.active(user.subscription_until):
        await query.edit_message_text("Дополнительное открытие доступно при активном VIP.")
        return
    if plan_code == BuyerPlanCode.TRIAL and user.used_trial:
        await query.edit_message_text("Пробный тариф уже был использован.")
        return

    if PAYMENTS_TEST_MODE:
        key = f"test:{query.message.chat_id}:{query.message.message_id}"
        if not await crud.apply_buyer_plan(user.id, plan_code, external_payment_id=key):
            await query.edit_message_text("Этот выбор тарифа уже обработан. Проверьте баланс.")
            return
        await query.edit_message_text(
            f"🧪 Тестовый режим. Тариф «{plan['title']}» начислен без реальных денег."
        )
        return

    if JUMP_PAYMENT_URL:
        # Ручной режим: байер платит по ссылке Jump Finance, админ подтверждает оплату кнопкой.
        await query.edit_message_text(
            f"Тариф «{plan['title']}» — {plan['price']}₽.\n\n"
            f"1. Оплатите {plan['price']}₽ по ссылке:\n{JUMP_PAYMENT_URL}\n\n"
            f"2. После оплаты нажмите «✅ Я оплатил». Администратор проверит платёж "
            f"и подключит тариф — бот пришлёт сообщение.",
            reply_markup=payment_claim_kb(plan_code.value),
        )
        return

    if not payments.PAYMENTS_ENABLED:
        await query.edit_message_text(
            "Оплата не настроена. Для тестирования включите PAYMENTS_TEST_MODE=true в Variables сервиса бота."
        )
        return

    return_url = f"https://t.me/{BOT_USERNAME}" if BOT_USERNAME else "https://t.me"
    confirmation_url = await payments.create_payment(user.telegram_id, plan_code, return_url)

    await query.edit_message_text(
        f"Тариф «{plan['title']}» — {plan['price']}₽.\n\n"
        f"Оплатите по ссылке ниже. Тариф подключится автоматически в течение пары секунд "
        f"после оплаты — отдельное сообщение пришлёт бот:\n\n{confirmation_url}"
    )


async def payment_claim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Байер нажал «Я оплатил» — отправляем заявку админу на проверку."""
    query = update.callback_query
    await query.answer()
    if PAYMENTS_TEST_MODE or not JUMP_PAYMENT_URL:
        await query.edit_message_text("Эта кнопка оплаты устарела. Откройте «Мой тариф / Баланс».")
        return
    plan_code = BuyerPlanCode(query.data.split(":")[1])
    plan = BUYER_PLANS[plan_code.value]
    user = await crud.get_user_by_tg_id(update.effective_user.id)

    await context.bot.send_message(
        chat_id=ADMIN_CHAT_ID,
        text=(
            f"💳 <b>Заявка на подтверждение оплаты</b>\n"
            f"Байер: @{escape(user.username or user.full_name or '—')} (TG ID {user.telegram_id})\n"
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


async def review_ok(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    deal_id = int(query.data.split(":")[1])
    d = await crud.get_deal(deal_id)
    if (
        d
        and buyer
        and d.buyer_id == buyer.id
        and d.status == DealStatus.SOLD
        and d.needs_proof
        and not d.first_file
    ):
        return await _answer(query, "Сначала приложите скриншот. Если написать нельзя, откройте спор.", True)
    if not buyer or not await crud.mark_deal_success(deal_id, buyer_id=buyer.id):
        await _answer(query, "Сделка закрыта или недоступна для подтверждения. Проверьте историю.", True)
        return
    await _answer(query, "Сделка подтверждена")
    try:
        await query.edit_message_text(f"Спасибо за отзыв! Сделка #{deal_id} закрыта как успешная ✅")
    except TelegramError:
        logger.warning("Не удалось обновить сообщение после закрытия #%s.", deal_id)


async def review_bad_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    deal_id = int(query.data.split(":")[1])
    deal = await crud.get_deal(deal_id)
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    if (
        not buyer
        or not deal
        or deal.buyer_id != buyer.id
        or deal.status != DealStatus.SOLD
        or deal.contact_pending
    ):
        await _answer(query, "Сделка недоступна для нового спора.", True)
        return ConversationHandler.END
    await query.answer()
    context.user_data[UD_DISPUTE_DEAL_ID] = deal_id
    await query.message.reply_text(
        "Выберите причину проблемы с объявлением. Для компенсации нужны описание и файл. Спор откроется после получения файла.",
        reply_markup=dispute_category_kb(deal_id),
    )
    return DISPUTE_CATEGORY


async def dispute_category_chosen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":", 2)
    deal_id = int(parts[1])
    category = parts[2]
    if context.user_data.get(UD_DISPUTE_DEAL_ID) != deal_id:
        await query.message.reply_text("Открыт другой спор. Вернитесь в историю покупок.")
        return DISPUTE_CATEGORY
    if category not in {
        "defect",
        "no_show",
        "price_change",
        "no_answer",
        "fake",
        "already_sold",
        "incorrect",
    }:
        return DISPUTE_CATEGORY
    context.user_data["dispute_category"] = category
    d = await crud.get_deal(deal_id)
    if d and d.needs_proof and not d.first_file:
        from cases import kb

        await query.edit_message_text(
            "Сначала приложите скриншот первого сообщения, затем заново откройте спор. Если написать невозможно, объясните почему. Приложите подтверждение препятствия.",
            reply_markup=kb(
                [
                    ("📎 Приложить переписку", f"first:{deal_id}"),
                    ("Не могу написать продавцу", f"cannot:{deal_id}"),
                ]
            ),
        )
        return "missing_contact"
    await query.edit_message_text(
        "Опишите расхождение с объявлением до 800 символов. Затем приложите фото, скриншот или документ. Сам по себе отказ от покупки не даёт основания для возврата."
    )
    return "case_note"


async def cannot(update, context):
    q = update.callback_query
    await q.answer()
    if context.user_data.get(UD_DISPUTE_DEAL_ID) != int(q.data.split(":")[1]):
        return "missing_contact"
    await q.message.reply_text(
        "Опишите, почему написать невозможно и в чём проблема, до 800 символов. Следующим сообщением отправьте подтверждение."
    )
    context.user_data["cannot"] = True
    return "case_note"


async def describe(update, context):
    note = (update.message.text or "").strip()
    if not 3 <= len(note) <= 800:
        await update.message.reply_text("Нужно описание от 3 до 800 символов.")
        return "case_note"
    context.user_data["dispute_note"] = note
    await update.message.reply_text(
        "Прикрепите фото, скриншот или документ с подтверждением проблемы. Скройте лишние персональные данные."
    )
    return DISPUTE_PROOF


async def dispute_proof_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message.photo and not update.message.document:
        await update.message.reply_text("Пришлите фото, скриншот или документ. Для выхода нажмите /cancel.")
        return DISPUTE_PROOF
    deal_id = context.user_data.pop(UD_DISPUTE_DEAL_ID, None)
    category = context.user_data.pop("dispute_category", "")
    if not deal_id:
        await update.message.reply_text("Откройте сделку в истории покупок.")
        return ConversationHandler.END
    is_photo = bool(update.message.photo)
    proof_file_id = update.message.photo[-1].file_id if is_photo else update.message.document.file_id

    category_labels = {
        "defect": "Дефект устройства",
        "no_show": "Продавец не пришёл",
        "price_change": "Цена изменилась",
        "no_answer": "Продавец не отвечает",
        "fake": "Фейковое объявление",
        "incorrect": "Неверные данные",
        "already_sold": "Телефон уже продан",
    }
    category_label = category_labels.get(category, category)
    note = context.user_data.pop("dispute_note", "")
    reason = f"{category_label}. {note}"
    exception = note if context.user_data.pop("cannot", False) else None

    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    deal = (
        await crud.open_dispute(
            deal_id,
            reason,
            first_exception=exception,
            category=category,
            proof_file_id=proof_file_id,
            buyer_id=buyer.id,
            proof_kind="photo" if is_photo else "document",
        )
        if buyer
        else None
    )
    if not deal:
        await update.message.reply_text("Сделка уже закрыта или спор недоступен. Проверьте историю покупок.")
        return ConversationHandler.END
    try:
        await update.message.reply_text(f"✅ Спор #{deal.id} зарегистрирован. Выбрано «{category_label}».")
    except TelegramError:
        logger.warning("Не доставлена квитанция о споре #%s.", deal.id)
    await notify_dispute(context.bot, deal)
    return ConversationHandler.END


async def notify_dispute(bot, deal):
    import cases

    if not deal.scout_due:
        await cases.invite(bot, deal)
    deal = await crud.get_deal(deal.id)
    if not deal or deal.status != DealStatus.DISPUTE:
        return False
    if not await cases.report(bot, deal):
        return False
    if deal.dispute_proof_file_id:
        fields = dict(
            chat_id=ADMIN_CHAT_ID,
            caption=f"Подтверждение проблемы #{deal.id}",
            reply_markup=admin_dispute_kb(deal.id),
        )
        try:
            if deal.proof_kind == "document":
                await bot.send_document(document=deal.dispute_proof_file_id, **fields)
            else:
                await bot.send_photo(photo=deal.dispute_proof_file_id, **fields)
        except TelegramError:
            logger.warning("Файл спора #%s доступен через карточку.", deal.id)
    return True


async def support_dispute_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "Если есть проблема, откройте «📋 История покупок», выберите сделку и нажмите «❌ Возникла проблема с объявлением».\n\n"
        "Для других вопросов обратитесь к администратору."
    )
    return ConversationHandler.END


dispute_conversation = ConversationHandler(
    entry_points=[CallbackQueryHandler(review_bad_start, pattern=r"^review_bad:")],
    states={
        DISPUTE_CATEGORY: [CallbackQueryHandler(dispute_category_chosen, pattern=r"^dispute_cat:")],
        "missing_contact": [CallbackQueryHandler(cannot, pattern=r"^cannot:\d+$")],
        "case_note": [MessageHandler(filters.TEXT & ~filters.COMMAND, describe)],
        DISPUTE_PROOF: [
            MessageHandler(filters.PHOTO | filters.Document.ALL, dispute_proof_received),
            MessageHandler(filters.TEXT & ~filters.COMMAND, dispute_proof_received),
        ],
    },
    fallbacks=[],
    name="dispute_conversation",
    persistent=False,
)


async def purchase_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buyer = await crud.get_user_by_tg_id(update.effective_user.id)
    if not buyer or update.effective_chat.id != buyer.telegram_id:
        return
    page = 0
    if update.callback_query:
        await update.callback_query.answer()
        page = int(update.callback_query.data.split(":")[1])
    deals = await crud.get_buyer_purchases(buyer.id)
    if not deals:
        await update.effective_message.reply_text("У вас пока нет купленных контактов.")
        return
    page = min(page, (len(deals) - 1) // 8)
    labels = {"sold": "Куплено", "success": "Подтверждено", "dispute": "Спор", "refunded": "Возврат"}
    text = [f"📋 История покупок · {len(deals)} шт.\nКонтакты можно открыть повторно без списания."]
    rows = []
    for deal in deals[page * 8 : page * 8 + 8]:
        status = "Повторите доставку" if deal.contact_pending else labels.get(deal.status.value, "—")
        date = deal.sold_at.strftime("%d.%m.%y") if deal.sold_at else "—"
        text.append(f"#{deal.id} · {deal.model_name or '?'} · {deal.price or 0:.0f}₽ · {date} · {status}")
        if (
            deal.needs_proof
            and not deal.first_file
            and not deal.contact_pending
            and deal.status in (DealStatus.SOLD, DealStatus.SUCCESS, DealStatus.DISPUTE)
        ):
            rows.append(
                [InlineKeyboardButton(f"📎 Первое сообщение #{deal.id}", callback_data=f"first:{deal.id}")]
            )
        if deal.status != DealStatus.REFUNDED:
            rows.append([InlineKeyboardButton(f"☎️ Контакт #{deal.id}", callback_data=f"contact:{deal.id}")])
    nav = []
    if page:
        nav.append(InlineKeyboardButton("⬅️", callback_data=f"history:{page - 1}"))
    if (page + 1) * 8 < len(deals):
        nav.append(InlineKeyboardButton("➡️", callback_data=f"history:{page + 1}"))
    if nav:
        rows.append(nav)
    send = update.callback_query.edit_message_text if update.callback_query else update.message.reply_text
    await send("\n\n".join(text), reply_markup=InlineKeyboardMarkup(rows) if rows else None)


history_callback = CallbackQueryHandler(purchase_history, pattern=r"^history:\d+$")
contact_callback = CallbackQueryHandler(reopen_contact, pattern=r"^contact:\d+$")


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
swipe_buy_confirm_callback = CallbackQueryHandler(
    swipe_buy_confirm, pattern=r"^(?:accept17|swipe_confirm):\d+$"
)
swipe_buy_cancel_callback = CallbackQueryHandler(swipe_buy_cancel, pattern=r"^swipe_cancel:\d+$")
swipe_continue_callback = CallbackQueryHandler(swipe_continue, pattern=r"^swipe_continue$")
review_ok_callback = CallbackQueryHandler(review_ok, pattern=r"^review_ok:")
