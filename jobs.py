"""
Фоновые задачи (раздел 7 ТЗ), регистрируются в main.py через application.job_queue.

- send_review_requests   — каждый час: запрос отзыва байеру через 12ч после открытия контакта
- auto_accept_deals      — каждый час: автопринятие сделки через 48ч без ответа байера
- check_expirations      — раз в сутки: сгорание пакетов + уведомления о подписке/пакете
"""

import datetime
import logging
import os
from html import escape

from telegram.error import TelegramError
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)


async def _send(bot, **kwargs):
    try:
        await bot.send_message(**kwargs)
        return True
    except TelegramError:
        logger.warning("Сообщение фоновой задачи не доставлено. Остальные получатели обрабатываются.")
        return False


from config import (
    AUTO_ACCEPT_DELAY_HOURS,
    REVIEW_REQUEST_DELAY_HOURS,
    SUBSCRIPTION_REMINDER_DAYS,
)
from database import crud
from database.crud import utcnow
from keyboards import review_request_kb
from moderation import deliver_moderation


async def retry_moderation_notifications(context: ContextTypes.DEFAULT_TYPE) -> None:
    # Аварийное обновление: очередь старых заявок не рассылается при запуске.
    # Восстановление по одной заявке доступно модератору: /moderation ID.
    if os.getenv("MODERATION_AUTORETRY_ENABLED", "false").strip().lower() not in {"1", "true", "yes"}:
        return
    for deal in await crud.get_pending_moderation_notifications():
        await deliver_moderation(context.bot, deal.id)


async def send_review_requests(context: ContextTypes.DEFAULT_TYPE) -> None:
    deals = await crud.get_deals_awaiting_review(REVIEW_REQUEST_DELAY_HOURS)
    for deal in deals:
        buyer = await crud.get_user_by_id(deal.buyer_id)
        if not buyer:
            continue
        if await _send(
            context.bot,
            chat_id=buyer.telegram_id,
            text=f"Заявка #{deal.id} · {deal.model_name}. Соответствовала ли информация из объявления действительности?",
            reply_markup=review_request_kb(deal.id),
        ):
            await crud.mark_review_requested(deal.id)


async def auto_accept_deals(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Если байер проигнорировал запрос отзыва дольше AUTO_ACCEPT_DELAY_HOURS —
    сделка автоматически становится «Успешной», холд скаута размораживается.
    """
    deals = await crud.get_deals_for_auto_accept(AUTO_ACCEPT_DELAY_HOURS)
    for deal in deals:
        updated = await crud.mark_deal_success(deal.id, auto=True)
        if not updated:
            continue
        scout = await crud.get_user_by_id(updated.scout_id)
        await _send(
            context.bot,
            chat_id=scout.telegram_id,
            text=f"✅ Сделка #{updated.id} автоматически подтверждена — холд разморожен на баланс.",
        )


async def check_expirations(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = utcnow()

    # --- Сгорание разовых пакетов через 3 месяца ---
    buyers_pkg = await crud.get_buyers_with_expiring_packages()
    for buyer in buyers_pkg:
        end = crud.as_utc(buyer.package_expires_at)
        if end and end <= now:
            if await crud.expire_package(buyer.id):
                await _send(
                    context.bot, chat_id=buyer.telegram_id, text="Истёк срок действия пакета контактов."
                )
        elif end:
            days_left = (end - now).days
            await _maybe_send_reminder(context, buyer, days_left, kind="package")

    # --- Истечение VIP-подписки через 1 месяц ---
    buyers_vip = await crud.get_buyers_with_expiring_subscription()
    for buyer in buyers_vip:
        end = crud.as_utc(buyer.subscription_until)
        if end and end <= now:
            if await crud.expire_subscription(buyer.id):
                await _send(context.bot, chat_id=buyer.telegram_id, text="Ваша VIP-подписка закончилась.")
        elif end:
            days_left = (end - now).days
            await _maybe_send_reminder(context, buyer, days_left, kind="subscription")


async def _maybe_send_reminder(context, buyer, days_left: int, kind: str) -> None:
    label = "подписка" if kind == "subscription" else "пакет сделок"

    if days_left in SUBSCRIPTION_REMINDER_DAYS:
        which = f"{days_left}d"
        if getattr(buyer, f"reminder_{which}_sent"):
            return
        if await _send(
            context.bot,
            chat_id=buyer.telegram_id,
            text=f"Скоро закончится {label}. Проверьте раздел «Мой тариф / Баланс».",
        ):
            await crud.mark_reminder_sent(buyer.id, which)


async def monthly_reset_deals(context: ContextTypes.DEFAULT_TYPE) -> None:
    """1-го числа каждого месяца сбрасываем monthly_deals у всех скаутов."""
    notified_ids = await crud.reset_monthly_deals()
    for tg_id in notified_ids:
        try:
            await context.bot.send_message(
                chat_id=tg_id,
                text=(
                    "📊 Новый месяц — счётчик сделок обнулён.\n"
                    "Набирайте сделки, чтобы снова повысить бонус лояльности!\n\n"
                    "1–10 сделок → +5%\n"
                    "11–15 → +10%\n"
                    "16–20 → +20%\n"
                    "21–35 → +35%\n"
                    "36+ → +50% 🔥"
                ),
            )
        except Exception:
            pass


async def ping_scouts_about_meetings(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Через 6 часов после продажи лида — пингуем скаута: состоялась ли встреча."""
    from keyboards import scout_meeting_kb

    deals = await crud.get_deals_for_scout_ping(delay_hours=6)
    for deal in deals:
        scout = await crud.get_user_by_id(deal.scout_id)
        if not scout:
            continue
        try:
            await context.bot.send_message(
                chat_id=scout.telegram_id,
                text=(
                    f"⏰ <b>Проверка по заявке #{deal.id}</b>\n\n"
                    f"📱 {escape(deal.model_name or '—')} · {deal.price or 0:.0f}₽\n"
                    f"Прошло ~6 часов с момента продажи контакта.\n\n"
                    "Состоялась ли встреча с продавцом?"
                    + (
                        " По возможности уточните у продавца, состоялась ли покупка именно этим человеком."
                        if deal.spot_check
                        else ""
                    )
                ),
                parse_mode="HTML",
                reply_markup=scout_meeting_kb(deal.id),
            )
            await crud.mark_scout_meeting_pinged(deal.id)
        except Exception:
            pass


def register_jobs(application) -> None:
    jq = application.job_queue
    import cases

    jq.run_repeating(cases.reminders, interval=60, first=15, name="case_reminders")
    jq.run_repeating(retry_moderation_notifications, interval=60, first=10, name="moderation_delivery")
    jq.run_repeating(send_review_requests, interval=60 * 60, first=60)
    jq.run_repeating(auto_accept_deals, interval=60 * 60, first=120)
    jq.run_repeating(check_expirations, interval=24 * 60 * 60, first=180)
    jq.run_repeating(ping_scouts_about_meetings, interval=60 * 60, first=90)
    jq.run_monthly(monthly_reset_deals, when=datetime.time(0, 1), day=1)
