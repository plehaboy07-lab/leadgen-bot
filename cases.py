"""Переписка по конкретной покупке. Никаких автоматических решений по содержимому фото."""

import logging
from datetime import timedelta, timezone
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
from telegram.ext import ConversationHandler, CallbackQueryHandler, MessageHandler, filters
from telegram.error import TelegramError
from sqlalchemy import select, func
from config import ADMIN_CHAT_ID, CONTACT_MINUTES, SCOUT_RESPONSE_HOURS
from database import crud
from database.db import get_session
from database.models import Deal, DealStatus as S, User, CaseAttachment
from keyboards import review_request_kb, admin_dispute_kb
from text_utils import send_text_parts

logger = logging.getLogger(__name__)
END = ConversationHandler.END
UPLOAD = "case_upload"
MSK = timezone(timedelta(hours=3))
RESULTS = {
    "sold": "Телефон продан этому покупателю",
    "absent": "Встреча не состоялась",
    "unknown": "Не удалось получить ответ",
    "other": "Другой результат",
}


def clock(t):
    return crud.as_utc(t).astimezone(MSK).strftime("%d.%m %H:%M:%S МСК") if t else "—"


def deadline(d):
    return crud.as_utc(d.sold_at) + timedelta(minutes=CONTACT_MINUTES)


def kb(rows):
    return K([[B(label, callback_data=data)] for label, data in rows])


def instructions(d):
    if not d.needs_proof:
        return f"Имя скаута · {d.scout_name_used or '—'}"
    status = (
        "Скриншот принят."
        if d.first_file
        else "Прикрепите скриншот с адресатом, именем скаута и временем отправки. Лишнее скройте."
    )
    return (
        f"Напишите продавцу от имени скаута до {clock(deadline(d))} (17 минут с получения контакта).\n"
        f"«Здравствуйте! Пишу от имени скаута. Имя в переписке — {d.scout_name_used or 'уточните у скаута'}. Вы договаривались о встрече по {d.model_name or 'телефону'}. Всё в силе?»\n"
        f"{status}\nЕсли написать невозможно, нажмите «Возникла проблема с объявлением»."
    )


def buyer_buttons(d):
    rows = []
    if d.needs_proof and not d.first_file:
        rows.append([B("📎 Скриншот первого сообщения", callback_data=f"first:{d.id}")])
    if d.status == S.SOLD:
        rows.extend(review_request_kb(d.id).inline_keyboard)
    if d.status == S.DISPUTE:
        rows.append([B("📎 Дополнить спор", callback_data=f"extra:{d.id}")])
    return K(rows) if rows else None


def media(msg):
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    if msg.document:
        return "document", msg.document.file_id
    return None, None


def allowed(d, u, action):
    if not d or not u or d.contact_pending:
        return False
    if action == "first":
        return (
            d.needs_proof
            and u.id == d.buyer_id
            and not d.first_file
            and d.status in (S.SOLD, S.SUCCESS, S.DISPUTE)
        )
    if d.status != S.DISPUTE:
        return False
    if action in RESULTS:
        return u.id == d.scout_id and not d.scout_result and (crud.active(d.scout_due) or d.ask_scout)
    if action == "extra":
        return u.id == d.buyer_id or (
            u.id == d.scout_id and (d.ask_scout or (d.scout_result and crud.active(d.scout_due)))
        )
    return False


async def begin(update, context):
    q = update.callback_query
    action, number = q.data.split(":")
    d = await crud.get_deal(int(number))
    u = await crud.get_user_by_tg_id(q.from_user.id)
    if q.message.chat_id != q.from_user.id or not allowed(d, u, action):
        await q.answer("Действие недоступно, срок истёк или ответ уже сохранён.", show_alert=True)
        return END
    await q.answer()
    context.user_data["case_upload"] = (action, d.id)
    if action == "first":
        text = "Отправьте скриншот первого сообщения как фото или изображение. Нужны время, имя скаута и адресат. Скройте лишнее."
    else:
        text = "Пришлите пояснение до 1000 символов, фото или документ с подписью. Скройте лишние данные."
    await q.message.reply_text(f"Заявка #{d.id}. {text} Для выхода /cancel.")
    return UPLOAD


async def receive(update, context):
    msg = update.message
    action, did = context.user_data.get("case_upload", (None, None))
    if not did or msg.chat_id != update.effective_user.id:
        return END
    u = await crud.get_user_by_tg_id(update.effective_user.id)
    kind, file = media(msg)
    note = (msg.caption or msg.text or "").strip()
    if action == "first" and (
        not file or (kind == "document" and not (msg.document.mime_type or "").startswith("image/"))
    ):
        await msg.reply_text("Нужен скриншот как фото или файл изображения.")
        return UPLOAD
    if len(note) > 1000 or not (note or file):
        await msg.reply_text("Пришлите до 1000 символов или одно вложение.")
        return UPLOAD
    async with get_session() as session:
        d = await session.get(Deal, did, with_for_update=True)
        if not allowed(d, u, action):
            await msg.reply_text("Уже принято или недоступно.")
            return END
        side = "buyer" if u.id == d.buyer_id else "scout"
        if action == "first":
            d.first_file = file
            d.first_kind = kind
            d.first_sent_at = crud.utcnow()
        else:
            field = "ask_" + side
            count = await session.scalar(
                select(func.count())
                .select_from(CaseAttachment)
                .where(CaseAttachment.deal_id == did, CaseAttachment.side == side)
            )
            if count >= 5 and not getattr(d, field):
                await msg.reply_text("Уже есть 5 материалов. Дождитесь запроса модератора.")
                return END
            if action in RESULTS:
                d.scout_result = action
                d.scout_statement = note or "См. вложение"
            session.add(CaseAttachment(deal_id=did, side=side, note=note, file_id=file, kind=kind))
            setattr(d, field, False)
        if d.status == S.DISPUTE:
            d.dispute_pending = True
        await session.commit()
    context.user_data.pop("case_upload", None)
    if d.status == S.DISPUTE:
        await report(context.bot, d)
    await msg.reply_text(
        f"✅ Материал по заявке #{did} сохранён."
        + (
            " Поздняя загрузка отмечена. В споре время сообщения проверит администратор."
            if action == "first" and d.first_sent_at > deadline(d)
            else ""
        )
        + ("\nСоответствовала ли информация из объявления действительности?" if d.status == S.SOLD else ""),
        reply_markup=kb([("📎 Дополнить спор", f"extra:{did}")])
        if d.status == S.DISPUTE
        else buyer_buttons(d),
    )
    return END


conversation = ConversationHandler(
    entry_points=[CallbackQueryHandler(begin, pattern=r"^(?:first|sold|absent|unknown|other|extra):\d+$")],
    states={
        UPLOAD: [
            MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.PHOTO | filters.Document.ALL, receive)
        ]
    },
    fallbacks=[],
)


async def invite(bot, d):
    # Не отсчитываем время, пока Telegram не подтвердит доставку.
    async with get_session() as session:
        row = await session.get(Deal, d.id, with_for_update=True)
        if not row or row.status != S.DISPUTE or row.scout_due:
            return False
        scout = await session.get(User, row.scout_id)
        try:
            await bot.send_message(
                chat_id=scout.telegram_id,
                disable_web_page_preview=True,
                text=f"⚠️ Спор #{row.id} · {row.model_name or '—'}\n{row.dispute_reason}\nНачисление приостановлено. У вас 24 часа на ответ. По возможности уточните у продавца результат встречи. Выберите вариант и приложите пояснение или подтверждение. Лишние личные данные скройте.",
                reply_markup=kb([(label, f"{key}:{row.id}") for key, label in RESULTS.items()]),
            )
        except TelegramError:
            logger.warning("Не доставлен запрос скауту #%s", row.id)
            return False
        row.scout_due = crud.utcnow() + timedelta(hours=SCOUT_RESPONSE_HOURS)
        await session.commit()
        return True


async def summary(d):
    u = await crud.get_user_by_id(d.buyer_id)
    scout = await crud.get_user_by_id(d.scout_id)
    stats = await crud.get_scout_statistics(scout.id)
    async with get_session() as session:
        refunds = await session.scalar(
            select(func.count(Deal.id)).where(Deal.buyer_id == u.id, Deal.status == S.REFUNDED)
        )
    first = "нет файла"
    if d.first_file:
        first = f"загружено {clock(d.first_sent_at)}" + (
            " · позже срока, сверьте время на фото" if crud.as_utc(d.first_sent_at) > deadline(d) else ""
        )
    if d.first_exception:
        first += " · заявлена невозможность написать, проверьте объяснение"
    vip = (
        "⭐ VIP · приоритет\n"
        if crud.active(u.subscription_until) or d.credit_source in ("vip", "legacy")
        else ""
    )
    due = clock(d.scout_due) if d.scout_due else f"не доставлен запрос · /cases {d.id} для повтора"
    conflict = (
        "⚠️ Проверьте противоречие с ответом продавца.\n"
        if d.scout_result == "sold" and d.dispute_category in {"no_show", "no_answer", "already_sold", "fake"}
        else ""
    )
    return (
        f"{vip}⚖️ Спор #{d.id} · {d.model_name or '—'} · {d.price} ₽\n{conflict}"
        f"Перекупщик #{u.id} · куплено {u.buyer_total_purchases}, споров {u.buyer_total_disputes}, возвратов {refunds}, подтверждённый обман {u.buyer_strikes or 0}.\n"
        f"Скаут #{scout.id} · подано {stats['total']}, куплено {stats['successful']}, предупреждений {scout.warnings_count}.\n"
        f"Условия · {d.scout_name_used or '—'} · {d.meeting_time or '—'}\n"
        f"Ответ о встрече · {d.meeting_feedback or 'нет ответа'}\n"
        f"Контакт выдан {clock(d.sold_at)}. "
        + (
            f"Написать до {clock(deadline(d))}. Скриншот · {first}"
            if d.needs_proof
            else "Покупка до обновления."
        )
        + f"\nПерекупщик · {d.dispute_reason}\nСкаут · {RESULTS.get(d.scout_result, 'ожидаем ответ')} · {d.scout_statement or '—'}\nСрок ответа · {due}\n"
        f"До ответа скаута или окончания срока рекомендуем дождаться второй версии. Проверяйте имя и время вручную. Отсутствие ответа само по себе не доказывает обман."
    )


async def report(bot, d):
    try:
        await send_text_parts(bot, ADMIN_CHAT_ID, await summary(d), reply_markup=admin_dispute_kb(d.id))
        await crud.notification_sent(d.id, "dispute")
        return True
    except TelegramError:
        logger.warning("Не доставлена карточка спора #%s", d.id)
        return False


async def files(bot, d):
    async with get_session() as session:
        parts = list(
            await session.scalars(
                select(CaseAttachment).where(CaseAttachment.deal_id == d.id).order_by(CaseAttachment.id)
            )
        )
    items = [
        ("Первое сообщение", d.first_kind, d.first_file),
        ("Доказательство проблемы", d.proof_kind, d.dispute_proof_file_id),
    ]
    for p in parts:
        items.append(
            (("Скаут" if p.side == "scout" else "Перекупщик") + " · " + (p.note or ""), p.kind, p.file_id)
        )
    for label, kind, file in items:
        try:
            await bot.send_message(
                chat_id=ADMIN_CHAT_ID, text=f"#{d.id} · {label}", disable_web_page_preview=True
            )
            if file:
                if kind == "document":
                    await bot.send_document(chat_id=ADMIN_CHAT_ID, document=file)
                else:
                    await bot.send_photo(chat_id=ADMIN_CHAT_ID, photo=file)
            elif kind is None and label in ("Первое сообщение", "Доказательство проблемы"):
                await bot.send_message(chat_id=ADMIN_CHAT_ID, text="Нет вложения.")
        except TelegramError:
            await bot.send_message(
                chat_id=ADMIN_CHAT_ID, text="Не удалось показать файл. Запросите повторно."
            )


async def manage(update, context):
    from handlers import admin

    q = update.callback_query
    if not ADMIN_CHAT_ID or q.message.chat_id != ADMIN_CHAT_ID:
        return
    _, action, number = q.data.split(":")
    d = await crud.get_deal(int(number))
    if not d or not d.buyer_id:
        return await q.answer("Нет сделки.")
    if action in ("block", "unblock"):
        async with get_session() as session:
            user = await session.get(User, d.buyer_id, with_for_update=True)
            if (user.buyer_strikes or 0) < 3 or d.verdict != "fraud":
                return await q.answer("Нет оснований.")
            user.buyer_blocked = action == "block"
            if not user.buyer_blocked:
                user.suspended_until = None
            await session.commit()
        await q.answer()
        await q.edit_message_reply_markup(
            reply_markup=kb([("Снять ограничение", f"case:unblock:{d.id}")]) if user.buyer_blocked else None
        )
        await admin._notify(
            context.bot,
            user.telegram_id,
            "Новые покупки заблокированы администратором. История и споры доступны."
            if user.buyer_blocked
            else "Ограничение снято.",
        )
        return
    if d.status != S.DISPUTE:
        return await q.answer("Спор уже закрыт.")
    if action == "seller":
        return await admin._resolve(update, context, refund=True, warn=False)
    if action == "confirm":
        started = context.chat_data.pop(f"fraud:{d.id}", None)
        if not started or crud.utcnow() - started > timedelta(minutes=10):
            return await q.answer("Начните подтверждение заново в карточке спора.", show_alert=True)
        return await admin._resolve(update, context, refund=False, fraud=True)
    await q.answer()
    if action == "fraud":
        context.chat_data[f"fraud:{d.id}"] = crud.utcnow()
        return await q.message.reply_text(
            f"Спор #{d.id}. Только при доказанном обмане. Отказать в возврате, выплатить скауту и записать нарушение?",
            reply_markup=kb([("Подтверждаю обман", f"case:confirm:{d.id}")]),
        )
    if action == "show":
        await files(context.bot, d)
        return await report(context.bot, d)
    if action in ("buyer", "scout"):
        async with get_session() as session:
            row = await session.get(Deal, d.id, with_for_update=True)
            if row.status != S.DISPUTE:
                return
            if getattr(row, "ask_" + action):
                return await q.message.reply_text("Запрос уже отправлен. Ожидается ответ.")
            user = await session.get(User, getattr(row, action + "_id"))
            try:
                await context.bot.send_message(
                    chat_id=user.telegram_id,
                    text=f"Добавьте пояснение или доказательство по спору #{row.id}.",
                    reply_markup=kb([("Дополнить спор", f"extra:{row.id}")]),
                )
            except TelegramError:
                return await q.message.reply_text("Не удалось доставить запрос.")
            setattr(row, "ask_" + action, True)
            await session.commit()
        return await q.message.reply_text(f"Дополнение по спору #{d.id} запрошено.")


async def command(update, context):
    if not ADMIN_CHAT_ID or update.effective_chat.id != ADMIN_CHAT_ID:
        return
    reply = update.effective_message.reply_text
    if not context.args:
        async with get_session() as session:
            rows = list(
                await session.scalars(
                    select(Deal)
                    .join(User, User.id == Deal.buyer_id)
                    .where(Deal.status == S.DISPUTE)
                    .order_by((User.subscription_until > crud.utcnow()).desc().nulls_last(), Deal.id)
                    .limit(30)
                )
            )
        return await reply(
            "\n".join(
                f"#{d.id} · /cases {d.id} · {RESULTS.get(d.scout_result, 'ждём ответ') if d.scout_result or crud.active(d.scout_due) else 'срок истёк' if d.scout_due else 'запрос не доставлен'}"
                for d in rows
            )
            or "Открытых споров нет."
        )
    if (
        len(context.args) != 1
        or not context.args[0].isascii()
        or not context.args[0].isdigit()
        or len(context.args[0]) > 9
    ):
        return await reply("Используйте /cases или /cases 123.")
    d = await crud.get_deal(int(context.args[0]))
    if d and d.verdict == "fraud":
        u = await crud.get_user_by_id(d.buyer_id)
        if (u.buyer_strikes or 0) >= 3:
            return await reply(
                f"Перекупщик #{u.id} · нарушений {u.buyer_strikes}",
                reply_markup=kb(
                    [
                        ("Разблокировать", f"case:unblock:{d.id}")
                        if u.buyer_blocked
                        else ("Заблокировать", f"case:block:{d.id}")
                    ]
                ),
            )
    if not d or d.status != S.DISPUTE:
        return await reply("Открытый спор не найден.")
    if not d.scout_due:
        await invite(context.bot, d)
    await report(context.bot, await crud.get_deal(d.id))


async def reminders(context):
    now = crud.utcnow()
    async with get_session() as session:
        ids = list(
            await session.scalars(
                select(Deal.id)
                .where(
                    (
                        (Deal.status == S.SOLD)
                        & (Deal.needs_proof.is_(True))
                        & (Deal.contact_pending.is_(False))
                        & (Deal.first_file.is_(None))
                        & (Deal.contact_reminded.is_not(True))
                        & (Deal.sold_at <= now - timedelta(minutes=12))
                    )
                    | (
                        (Deal.status == S.DISPUTE)
                        & (Deal.scout_due <= now)
                        & (Deal.scout_result.is_(None))
                        & (Deal.scout_reminded.is_not(True))
                    )
                )
                .limit(50)
            )
        )
    for did in ids:
        async with get_session() as session:
            d = await session.get(Deal, did, with_for_update=True)
            if d.status == S.SOLD and not d.contact_reminded and not d.first_file:
                u = await session.get(User, d.buyer_id)
                d.contact_reminded = True
                target = u.telegram_id
                text = (
                    f"#{d.id} · Написать продавцу от имени скаута нужно было до {clock(deadline(d))}. Загрузите скриншот."
                    if now > deadline(d)
                    else f"#{d.id} · Напишите продавцу от имени скаута до {clock(deadline(d))}. Загрузите скриншот."
                )
                buttons = buyer_buttons(d)
            elif d.status == S.DISPUTE and d.scout_due and not d.scout_reminded and not d.scout_result:
                d.scout_reminded = True
                target = ADMIN_CHAT_ID
                text = f"Спор #{d.id} · за 24 часа скаут не ответил. Нужна проверка. /cases {d.id}"
                buttons = admin_dispute_kb(d.id)
            else:
                continue
            await session.commit()
        try:
            await context.bot.send_message(chat_id=target, text=text, reply_markup=buttons)
        except TelegramError:
            logger.warning("Напоминание по #%s недоступно.", did)
