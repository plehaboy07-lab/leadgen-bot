"""
CRUD-хелперы. Все хендлеры дёргают эти функции, а не работают с сессией напрямую —
так бизнес-логика (начисления, холды, уровни) живёт в одном месте.
"""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select, text, update

from config import (
    ACTIVE_CITY,
    ANTIFRAUD_MAX_CANCEL_RATE,
    ANTIFRAUD_MIN_DEALS,
    ANTIFRAUD_PERIOD_DAYS,
    BUYER_PLANS,
    SCOUT_LEVEL_THRESHOLDS,
)
from database.db import get_session
from database.models import (
    BuyerPlanCode,
    Deal,
    DealStatus,
    ModerationRejectionPrompt,
    PaymentType,
    PayoutRequest,
    PlanReceipt,
    ScoutLevel,
    Transaction,
    TransactionType,
    User,
    UserRole,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


REJECTION_REASON_MAX_LENGTH = 200


def _validate_rejection_reason(reason: str) -> str:
    reason = reason.strip()
    if not reason:
        raise ValueError("Напишите непустую причину отклонения текстом.")
    if len(reason) > REJECTION_REASON_MAX_LENGTH:
        raise ValueError(
            f"Причина отказа: максимум {REJECTION_REASON_MAX_LENGTH} символов. Сейчас: {len(reason)}."
        )
    return reason


def is_moscow_deal(deal: Deal) -> bool:
    """Город берётся из сохранённого при отправке префикса, а не из текущего профиля."""
    district = (deal.district or "").strip().casefold()
    city = ACTIVE_CITY.casefold()
    return district == city or district.startswith(city + ",")


def _moscow_filter():
    district = func.trim(Deal.district)
    return or_(district.ilike(ACTIVE_CITY), district.ilike(ACTIVE_CITY + ",%"))


# --------------------------------------------------------------------------
# Users
# --------------------------------------------------------------------------


async def get_user_by_tg_id(telegram_id: int) -> User | None:
    async with get_session() as session:
        res = await session.execute(select(User).where(User.telegram_id == telegram_id))
        return res.scalar_one_or_none()


async def get_scout_statistics(scout_id: int) -> dict:
    """За всё время: только завершённые анкеты конкретного скаута.

    Для статистики покупка контакта считается успехом сразу, включая открытый
    спор, пока не оформлен возврат. Расчёт выплат и уровней остаётся прежним.
    """
    async with get_session() as session:
        result = await session.execute(
            select(Deal.status, func.count(Deal.id))
            .where(Deal.scout_id == scout_id, Deal.submitted_at.is_not(None))
            .group_by(Deal.status)
        )
        counts = dict(result.all())
    total = sum(counts.values())
    successful = sum(
        counts.get(status, 0)
        for status in (
            DealStatus.SOLD,
            DealStatus.SUCCESS,
            DealStatus.DISPUTE,
        )
    )
    return {
        "total": total,
        "successful": successful,
        "pending": counts.get(DealStatus.PENDING_MODERATION, 0),
        "awaiting_purchase": counts.get(DealStatus.IN_FEED, 0),
        "success_rate": round(successful * 100 / total, 1) if total else 0.0,
    }


async def create_user(telegram_id: int, username: str | None, full_name: str | None) -> User:
    async with get_session() as session:
        user = User(telegram_id=telegram_id, username=username, full_name=full_name)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def set_role(user_id: int, role: UserRole) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.role = role
        await session.commit()


async def set_payout_phone(user_id: int, phone: str) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.payout_phone = phone
        await session.commit()


async def set_scout_nickname(user_id: int, nickname: str) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.scout_nickname = nickname
        await session.commit()


async def set_payment_type(user_id: int, payment_type: PaymentType) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.payment_type = payment_type
        await session.commit()


def get_loyalty_bonus_percent(monthly_deals: int) -> int:
    """Возвращает % бонуса лояльности для самозанятого скаута по числу сделок за месяц."""
    if monthly_deals >= 36:
        return 50
    elif monthly_deals >= 21:
        return 35
    elif monthly_deals >= 16:
        return 20
    elif monthly_deals >= 11:
        return 10
    elif monthly_deals >= 1:
        return 5
    return 0


def calc_effective_rate(scout: User) -> float:
    """Считает эффективную ставку с учётом бонуса лояльности (если самозанятый)."""
    base = float(scout.scout_rate)
    if scout.payment_type == PaymentType.SELF_EMPLOYED:
        bonus_pct = get_loyalty_bonus_percent(int(scout.monthly_deals) + 1)
        return round(base * (1 + bonus_pct / 100), 2)
    return base


async def set_city(user_id: int, city: str) -> None:
    if city != ACTIVE_CITY:
        raise ValueError("Сейчас платформа работает только в Москве.")
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.city = city
        await session.commit()


import random as _random
import string as _string


def _generate_code(user_id: int) -> str:
    suffix = "".join(_random.choices(_string.ascii_uppercase + _string.digits, k=4))
    return f"{user_id}{suffix}"


async def ensure_referral_code(user_id: int) -> str:
    async with get_session() as session:
        user = await session.get(User, user_id)
        if not user.referral_code:
            user.referral_code = _generate_code(user_id)
            await session.commit()
        return user.referral_code


async def get_user_by_referral_code(code: str) -> User | None:
    async with get_session() as session:
        res = await session.execute(select(User).where(User.referral_code == code))
        return res.scalar_one_or_none()


async def set_referrer(user_id: int, referrer_id: int) -> bool:
    if user_id == referrer_id:
        return False
    async with get_session() as session:
        # Две одновременные регистрации не должны замкнуть цепочку.
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(text("SELECT pg_advisory_xact_lock(2026122001)"))
        user = await session.get(User, user_id, with_for_update=True)
        if not user or user.referrer_id:
            return False
        seen = {user_id}
        uid = referrer_id
        while uid is not None:
            if uid in seen:
                return False
            seen.add(uid)
            parent = await session.get(User, uid)
            if not parent:
                return False
            if uid == referrer_id:
                user.grandparent_id = parent.referrer_id
            uid = parent.referrer_id
        user.referrer_id = referrer_id
        await session.commit()
        return True


async def accept_offer(user_id: int) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.offer_accepted = True
        await session.commit()


async def set_inn(user_id: int, inn: str) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.inn = inn
        await session.commit()


async def get_referral_stats(user_id: int) -> dict:
    async with get_session() as session:
        res_l1 = await session.execute(
            select(User).where(User.referrer_id == user_id, User.role == UserRole.SCOUT)
        )
        refs_l1 = list(res_l1.scalars().all())
        res_l2 = await session.execute(
            select(User).where(User.grandparent_id == user_id, User.role == UserRole.SCOUT)
        )
        refs_l2 = list(res_l2.scalars().all())
        user = await session.get(User, user_id)
        return {
            "l1_count": len(refs_l1),
            "l2_count": len(refs_l2),
            "total_earnings": float(user.referral_earnings or 0),
            "referral_code": user.referral_code,
        }


async def get_user_by_id(user_id: int) -> User | None:
    async with get_session() as session:
        return await session.get(User, user_id)


# --------------------------------------------------------------------------
# Deals — подача заявки скаутом
# --------------------------------------------------------------------------


async def create_deal_draft(scout_id: int) -> Deal:
    async with get_session() as session:
        deal = Deal(scout_id=scout_id, status=DealStatus.PENDING_MODERATION)
        session.add(deal)
        await session.commit()
        await session.refresh(deal)
        return deal


async def update_deal_field(deal_id: int, **fields) -> Deal:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.submitted_at is not None:
            raise ValueError("Заявка уже отправлена или недоступна для изменения.")
        for key, value in fields.items():
            setattr(deal, key, value)
        await session.commit()
        await session.refresh(deal)
        return deal


async def append_deal_photo(deal_id: int, file_id: str) -> list[str]:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        photos = json.loads(deal.photo_file_ids) if deal.photo_file_ids else []
        photos.append(file_id)
        deal.photo_file_ids = json.dumps(photos)
        await session.commit()
        return photos


async def get_deal(deal_id: int) -> Deal | None:
    async with get_session() as session:
        return await session.get(Deal, deal_id)


async def set_admin_message_id(deal_id: int, message_id: int) -> None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        deal.admin_message_id = message_id
        await session.commit()


# --------------------------------------------------------------------------
# Deals — модерация (раздел 6 ТЗ)
# --------------------------------------------------------------------------


async def _publish(session, deal):
    # Повторный клик и две копии у одного автора сериализуются.
    await session.get(User, deal.scout_id, with_for_update=True)
    same = await session.scalar(
        select(Deal.id)
        .where(
            Deal.scout_id == deal.scout_id,
            Deal.status == DealStatus.IN_FEED,
            Deal.seller_contact == deal.seller_contact,
            Deal.model_name == deal.model_name,
            Deal.battery_percent == deal.battery_percent,
            Deal.price == deal.price,
            Deal.district == deal.district,
            Deal.meeting_time == deal.meeting_time,
            Deal.photo_file_ids == deal.photo_file_ids,
            Deal.defects_description == deal.defects_description,
        )
        .limit(1)
    )
    if same:
        raise DuplicateListing(
            f"Точная копия заявки #{same} уже в ленте. Заявка #{deal.id} оставлена на проверке."
        )
    deal.approved_at = utcnow()
    deal.channel_state = "queued"
    deal.status = DealStatus.IN_FEED


async def approve_deal(deal_id: int) -> Deal:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.status != DealStatus.PENDING_MODERATION or not deal.submitted_at:
            raise ValueError("Заявка уже рассмотрена или ещё не отправлена на модерацию.")
        if not is_moscow_deal(deal):
            raise ValueError(
                "Сейчас можно публиковать только объявления Москвы. Проверьте город этой заявки."
            )
        await _publish(session, deal)
        await session.commit()
        await session.refresh(deal)
        return deal


async def reject_deal(deal_id: int, reason: str) -> Deal:
    reason = _validate_rejection_reason(reason)
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.status != DealStatus.PENDING_MODERATION or not deal.submitted_at:
            raise ValueError("Заявка уже рассмотрена или ещё не отправлена на модерацию.")
        deal.status = DealStatus.REJECTED
        deal.rejection_reason = reason
        await session.commit()
        await session.refresh(deal)
        return deal


async def create_rejection_prompt(
    chat_id: int, message_id: int, moderator_id: int, deal_id: int, source_message_id: int, published=False
) -> None:
    async with get_session() as session:
        session.add(
            ModerationRejectionPrompt(
                chat_id=chat_id,
                message_id=message_id,
                moderator_id=moderator_id,
                deal_id=deal_id,
                source_message_id=source_message_id,
                published=published,
            )
        )
        await session.commit()


async def get_rejection_prompt(chat_id: int, message_id: int):
    async with get_session() as session:
        return await session.get(ModerationRejectionPrompt, (chat_id, message_id))


async def cancel_rejection_prompt(chat_id: int, message_id: int, moderator_id: int) -> None:
    async with get_session() as session:
        prompt = await session.get(ModerationRejectionPrompt, (chat_id, message_id), with_for_update=True)
        if not prompt or prompt.closed:
            return
        prompt.closed = True
        await session.commit()


async def reject_deal_from_prompt(chat_id: int, message_id: int, moderator_id: int, reason: str) -> Deal:
    reason = _validate_rejection_reason(reason)
    async with get_session() as session:
        # Сначала читаем идентификатор, затем блокируем заявку. Один порядок
        # блокировок не даёт ответам двух модераторов по одной заявке зависнуть.
        deal_id = (
            await session.execute(
                select(ModerationRejectionPrompt.deal_id).where(
                    ModerationRejectionPrompt.chat_id == chat_id,
                    ModerationRejectionPrompt.message_id == message_id,
                )
            )
        ).scalar_one_or_none()
        if deal_id is None:
            raise ValueError("Запрос причины не найден. Нажмите «Отклонить» ещё раз.")
        deal = await session.get(Deal, deal_id, with_for_update=True)
        prompt = await session.get(ModerationRejectionPrompt, (chat_id, message_id), with_for_update=True)
        expected = DealStatus.IN_FEED if prompt.published else DealStatus.PENDING_MODERATION
        if prompt.closed or not deal or deal.status != expected or not deal.submitted_at:
            raise ValueError("Запрос уже закрыт или заявка уже рассмотрена.")
        deal.status = DealStatus.REJECTED
        deal.rejection_reason = reason
        deal.decided_by = moderator_id
        await session.execute(
            update(ModerationRejectionPrompt)
            .where(
                ModerationRejectionPrompt.deal_id == deal_id,
            )
            .values(closed=True)
        )
        await session.commit()
        await session.refresh(deal)
        return deal


async def withdraw_deal(deal_id: int, moderator_id: int) -> Deal:
    """Снимает только ещё не купленную заявку. История сохраняется."""
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or not deal.submitted_at:
            raise ValueError("Заявка не найдена или ещё не отправлена.")
        if deal.status not in {DealStatus.PENDING_MODERATION, DealStatus.IN_FEED}:
            raise ValueError(
                "Заявка уже закрыта или куплена. Для купленного контакта используйте разбор спора."
            )
        deal.status = DealStatus.REJECTED
        deal.decided_by = moderator_id
        deal.rejection_reason = f"Снято администратором {moderator_id}"[:64]
        await session.commit()
        await session.refresh(deal)
        return deal


async def get_manageable_deals(offset: int = 0, limit: int = 11) -> list[Deal]:
    async with get_session() as session:
        return list(
            (
                await session.execute(
                    select(Deal)
                    .where(
                        Deal.submitted_at.is_not(None),
                        Deal.status.in_([DealStatus.PENDING_MODERATION, DealStatus.IN_FEED]),
                    )
                    .order_by(Deal.id.desc())
                    .offset(max(0, offset))
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )


async def set_feed_message_id(deal_id: int, message_id: int) -> None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        deal.feed_message_id = message_id
        await session.commit()


async def delete_deal(deal_id: int) -> None:
    """Удаляет незавершённый черновик заявки (только PENDING_MODERATION)."""
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        if deal and deal.status == DealStatus.PENDING_MODERATION and deal.submitted_at is None:
            await session.delete(deal)
            await session.commit()


async def submit_deal(deal_id: int, scout_id: int, seller_contact: str, *, publish=False) -> Deal:
    """Окончание анкеты одной транзакцией; повтор не меняет сохранённую заявку."""
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.scout_id != scout_id:
            raise ValueError("Заявка не найдена или принадлежит другому скауту.")
        if deal.submitted_at is not None:
            return deal
        if deal.status != DealStatus.PENDING_MODERATION:
            raise ValueError("Заявка уже закрыта.")
        required = (
            deal.model_name,
            deal.photo_file_ids,
            deal.district,
            deal.scout_name_used,
            deal.meeting_time,
        )
        if (
            any(not str(value or "").strip() for value in required)
            or deal.price is None
            or deal.battery_percent is None
        ):
            raise ValueError("Анкета заполнена не полностью. Начните новую заявку.")
        if deal.price <= 0:
            raise ValueError("Цена должна быть больше нуля. Вернитесь к шагу ввода цены.")
        contact = seller_contact.strip()
        if not contact or len(contact) > 256:
            raise ValueError("Контакт продавца должен содержать от 1 до 256 символов.")
        user = await session.get(User, scout_id)
        user.city = ACTIVE_CITY
        if not is_moscow_deal(deal):
            deal.district = f"{ACTIVE_CITY}, {deal.district}"
        deal.seller_contact = contact
        deal.submitted_at = utcnow()
        if publish:
            try:
                await _publish(session, deal)
            except DuplicateListing:
                pass  # Точное совпадение остаётся на ручной проверке.
        await session.commit()
        await session.refresh(deal)
        return deal


async def get_pending_moderation_notifications(limit: int = 20) -> list[Deal]:
    async with get_session() as session:
        res = await session.execute(
            select(Deal)
            .where(
                Deal.status == DealStatus.PENDING_MODERATION,
                Deal.submitted_at.is_not(None),
                Deal.admin_message_id.is_(None),
            )
            .order_by(Deal.created_at)
            .limit(limit)
        )
        return list(res.scalars().all())


async def reset_monthly_deals() -> list[int]:
    """Сбрасывает monthly_deals у всех скаутов в начале месяца.
    Возвращает список telegram_id скаутов-самозанятых для уведомления."""
    async with get_session() as session:
        res = await session.execute(
            select(User).where(User.monthly_deals > 0).order_by(User.id).with_for_update()
        )
        scouts = list(res.scalars().all())
        notified = []
        for s in scouts:
            if int(s.monthly_deals) > 0 and s.payment_type == PaymentType.SELF_EMPLOYED:
                notified.append(s.telegram_id)
            s.monthly_deals = 0
        await session.commit()
        return notified


async def get_all_scouts() -> list[User]:
    async with get_session() as session:
        res = await session.execute(select(User).where(User.role == UserRole.SCOUT))
        return list(res.scalars().all())


async def get_buyer_purchases(buyer_id: int) -> list[Deal]:
    """Все заявки, которые купил конкретный байер (контакт уже открыт)."""
    async with get_session() as session:
        res = await session.execute(
            select(Deal)
            .where(
                Deal.buyer_id == buyer_id,
                Deal.status.in_(
                    [DealStatus.SOLD, DealStatus.SUCCESS, DealStatus.DISPUTE, DealStatus.REFUNDED]
                ),
            )
            .order_by(Deal.sold_at.desc())
        )
        return list(res.scalars().all())


async def get_feed_deal_ids(shadow_banned: bool = False, buyer_id: int | None = None) -> list[int]:
    """Список ID заявок для свайп-ленты.
    Теневой бан: показываем объявления старше 10 минут — свежие идут честным байерам."""
    async with get_session() as session:
        q = select(Deal.id).where(Deal.status == DealStatus.IN_FEED, _moscow_filter())
        if buyer_id is not None:
            q = q.where(Deal.scout_id != buyer_id)
        if shadow_banned:
            cutoff = utcnow() - timedelta(minutes=10)
            q = q.where(func.coalesce(Deal.approved_at, Deal.created_at) <= cutoff)
        q = q.order_by(Deal.created_at.asc())
        res = await session.execute(q)
        return [row[0] for row in res.all()]


# --------------------------------------------------------------------------
# Покупка контакта байером (раздел 5 ТЗ)
# --------------------------------------------------------------------------


class NotEnoughCredits(Exception):
    pass


class DealUnavailable(ValueError):
    pass


class DuplicateListing(ValueError):
    pass


def as_utc(value):
    return value.replace(tzinfo=timezone.utc) if value and not value.tzinfo else value


def active(until):
    return bool(until and as_utc(until) > utcnow())


def unlimited(user):
    return active(user.legacy_until) or (user.vip_left is None and active(user.subscription_until))


def restricted(user):
    return bool(user.buyer_blocked or active(user.suspended_until))


def return_opening(user, deal):
    if deal.credit_source == "vip" and active(user.subscription_until):
        user.vip_left = (user.vip_left or 0) + 1
    elif deal.credit_source == "pro" and active(user.pro_until):
        user.pro_left = (user.pro_left or 0) + 1
    elif deal.spent_credit:
        _return_credit(user)


async def buy_deal_contact(deal_id: int, buyer_id: int, *, pending_delivery=False) -> Deal:
    """
    Списывает 1 открытие с баланса байера, переводит деньги скаута в холд,
    открывает контакт продавца. Бросает NotEnoughCredits, если открытий нет.
    """
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.status != DealStatus.IN_FEED:
            raise DealUnavailable("Объявление снято или контакт уже куплен.")
        if not is_moscow_deal(deal):
            raise DealUnavailable("Сейчас доступны только объявления Москвы.")
        # Общий порядок блокировок пользователей предотвращает взаимную блокировку
        # при одновременных покупках двух участников друг у друга.
        locked_users = {}
        for uid in sorted({buyer_id, deal.scout_id}):
            locked_users[uid] = await session.get(User, uid, with_for_update=True)
        buyer, scout = locked_users[buyer_id], locked_users[deal.scout_id]
        if not buyer or buyer.role != UserRole.BUYER:
            raise DealUnavailable("Для покупки выберите роль перекупщика через /start.")
        if buyer_id == deal.scout_id:
            raise DealUnavailable("Свою заявку купить нельзя.")
        now = utcnow()
        if buyer.is_shadow_banned and as_utc(deal.approved_at or deal.created_at) > now - timedelta(
            minutes=10
        ):
            await _recalc_shadow_ban(session, buyer)
            if buyer.is_shadow_banned:
                raise DealUnavailable("Это предложение пока недоступно.")
        if restricted(buyer):
            raise DealUnavailable("Новые покупки ограничены. История и споры доступны.")
        if pending_delivery:
            missing = await session.scalar(
                select(Deal.id)
                .where(
                    Deal.buyer_id == buyer_id,
                    Deal.needs_proof.is_(True),
                    Deal.status.in_([DealStatus.SOLD, DealStatus.SUCCESS]),
                    Deal.first_file.is_(None),
                    Deal.first_exception.is_(None),
                )
                .limit(1)
            )
            if missing:
                raise DealUnavailable(
                    f"Сначала приложите скриншот первого сообщения по #{missing} через историю покупок."
                )
        deal.contact_pending = pending_delivery
        deal.needs_proof = pending_delivery
        deal.contact_reminded = False
        import secrets

        deal.spot_check = secrets.randbelow(10) == 0
        if unlimited(buyer):
            source = "legacy"
        else:
            pools = [
                (as_utc(end), code, field)
                for code, field, end in [
                    ("pro", "pro_left", buyer.pro_until),
                    ("vip", "vip_left", buyer.subscription_until),
                ]
                if active(end) and (getattr(buyer, field) or 0) > 0
            ]
            if pools:
                _, source, field = min(pools)
                setattr(buyer, field, getattr(buyer, field) - 1)
            else:
                _clear_expired_credits(buyer)
                if buyer.buyer_credits <= 0:
                    raise NotEnoughCredits()
                buyer.buyer_credits -= 1
                source = "regular"
            session.add(
                Transaction(
                    user_id=buyer.id,
                    deal_id=deal.id,
                    type=TransactionType.DEBIT_CREDIT,
                    amount=0,
                    comment=f"Списано 1 открытие · {source}",
                )
            )
        deal.credit_source = source
        deal.spent_credit = source != "legacy"

        deal.status = DealStatus.SOLD
        deal.buyer_id = buyer.id
        deal.sold_at = utcnow()
        buyer.buyer_total_purchases = int(buyer.buyer_total_purchases) + 1

        rate = scout.scout_rate
        scout.balance_hold += rate
        session.add(
            Transaction(
                user_id=scout.id,
                deal_id=deal.id,
                type=TransactionType.HOLD,
                amount=rate,
                comment="Холд за проданный лид",
            )
        )

        await session.commit()
        await session.refresh(deal)
        return deal


# --------------------------------------------------------------------------
# Отзыв байера / разморозка холда (раздел 5-6 ТЗ)
# --------------------------------------------------------------------------


async def _release_hold_and_reward(session, deal: Deal, scout: User) -> None:
    from config import REFERRAL_L1_AMOUNT, REFERRAL_L2_AMOUNT

    rate = calc_effective_rate(scout)
    scout.balance_hold = max(0, scout.balance_hold - scout.scout_rate)
    scout.balance_available += Decimal(str(rate))
    scout.scout_rating += 1
    scout.monthly_deals = int(scout.monthly_deals) + 1

    new_level = scout.scout_level
    if scout.scout_rating >= SCOUT_LEVEL_THRESHOLDS["pro"]:
        new_level = ScoutLevel.PRO
    elif scout.scout_rating >= SCOUT_LEVEL_THRESHOLDS["advanced"]:
        new_level = ScoutLevel.ADVANCED
    scout.scout_level = new_level

    deal.status = DealStatus.SUCCESS
    session.add(
        Transaction(
            user_id=scout.id,
            deal_id=deal.id,
            type=TransactionType.RELEASE,
            amount=rate,
            comment=f"Выплата за сделку ({rate}₽)",
        )
    )

    # Реферал L1 — тот кто пригласил скаута
    if scout.referrer_id and scout.referrer_id != scout.id:
        referrer = await session.get(User, scout.referrer_id, with_for_update=True)
        if referrer:
            referrer.balance_available += Decimal(str(REFERRAL_L1_AMOUNT))
            referrer.referral_earnings += Decimal(str(REFERRAL_L1_AMOUNT))
            session.add(
                Transaction(
                    user_id=referrer.id,
                    deal_id=deal.id,
                    type=TransactionType.RELEASE,
                    amount=REFERRAL_L1_AMOUNT,
                    comment=f"Реф. бонус L1 со скаута @{scout.username or scout.id}",
                )
            )

    # Реферал L2 — дедушка (тот кто пригласил L1)
    if scout.grandparent_id and scout.grandparent_id not in {scout.id, scout.referrer_id}:
        grandparent = await session.get(User, scout.grandparent_id, with_for_update=True)
        if grandparent:
            grandparent.balance_available += Decimal(str(REFERRAL_L2_AMOUNT))
            grandparent.referral_earnings += Decimal(str(REFERRAL_L2_AMOUNT))
            session.add(
                Transaction(
                    user_id=grandparent.id,
                    deal_id=deal.id,
                    type=TransactionType.RELEASE,
                    amount=REFERRAL_L2_AMOUNT,
                    comment=f"Реф. бонус L2 со скаута @{scout.username or scout.id}",
                )
            )


async def mark_deal_success(deal_id: int, *, buyer_id=None, auto=False) -> Deal | None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if (
            not deal
            or deal.status != DealStatus.SOLD
            or deal.contact_pending
            or (buyer_id is not None and deal.buyer_id != buyer_id)
            or (buyer_id is not None and deal.needs_proof and not deal.first_file)
            or (auto and not deal.review_requested)
        ):
            return None
        scout = await session.get(User, deal.scout_id, with_for_update=True)
        await _release_hold_and_reward(session, deal, scout)
        await session.commit()
        return deal


async def _recalc_shadow_ban(session, buyer: User) -> tuple[int, int]:
    """
    Антифрод: считает сделки байера за последние ANTIFRAUD_PERIOD_DAYS дней (по дате покупки)
    и выставляет/снимает is_shadow_banned. Возвращает (сделок, отменённых).
    Возвраты, решённые в пользу покупателя, в число спорных покупок не входят.
    Бан включается только когда сделок >= ANTIFRAUD_MIN_DEALS и доля отменённых > порога;
    когда условие перестаёт выполняться (старые сделки выпали из окна) — бан снимается.
    """
    since = utcnow() - timedelta(days=ANTIFRAUD_PERIOD_DAYS)
    base = (Deal.buyer_id == buyer.id, Deal.sold_at >= since)
    total = (await session.execute(select(func.count(Deal.id)).where(*base))).scalar_one()
    cancelled = (
        await session.execute(
            select(func.count(Deal.id)).where(
                *base,
                Deal.status != DealStatus.REFUNDED,
                or_(Deal.status == DealStatus.DISPUTE, Deal.dispute_reason.is_not(None)),
            )
        )
    ).scalar_one()
    buyer.is_shadow_banned = bool(
        total >= ANTIFRAUD_MIN_DEALS and cancelled / total > ANTIFRAUD_MAX_CANCEL_RATE
    )
    return int(total), int(cancelled)


async def refresh_buyer_antifraud(buyer_id: int) -> tuple[bool, int, int]:
    """Пересчитывает теневой бан байера. Возвращает (бан, сделок за месяц, отменённых за месяц)."""
    async with get_session() as session:
        buyer = await session.get(User, buyer_id, with_for_update=True)
        total, cancelled = await _recalc_shadow_ban(session, buyer)
        await session.commit()
        return buyer.is_shadow_banned, total, cancelled


async def open_dispute(
    deal_id: int,
    reason: str,
    category: str = "",
    proof_file_id: str = "",
    *,
    buyer_id=None,
    proof_kind="photo",
    first_exception=None,
) -> Deal | None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.status != DealStatus.SOLD or deal.contact_pending:
            return None
        if buyer_id is not None and (
            buyer_id != deal.buyer_id or not proof_file_id or len(proof_file_id) > 256
        ):
            return None
        if first_exception:
            deal.first_exception = first_exception
        if deal.needs_proof and (
            not (deal.first_file or deal.first_exception) or not reason.strip() or not proof_file_id
        ):
            return None
        deal.dispute_started = utcnow()
        deal.dispute_pending = bool(proof_file_id)
        deal.proof_kind = proof_kind
        deal.status = DealStatus.DISPUTE
        deal.dispute_reason = reason
        if category:
            deal.dispute_category = category
        if proof_file_id:
            deal.dispute_proof_file_id = proof_file_id
        # Увеличиваем счётчик споров у байера
        if deal.buyer_id:
            buyer = await session.get(User, deal.buyer_id, with_for_update=True)
            buyer.buyer_total_disputes = int(buyer.buyer_total_disputes) + 1
            await session.flush()  # чтобы спор попал в выборку антифрода
            await _recalc_shadow_ban(session, buyer)
        await session.commit()
        await session.refresh(deal)
        return deal


async def resolve_dispute_refund_buyer(deal_id: int, *, warn=True, moderator=None) -> Deal | None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.status != DealStatus.DISPUTE:
            return None
        locked = {
            uid: await session.get(User, uid, with_for_update=True)
            for uid in sorted({deal.buyer_id, deal.scout_id})
        }
        buyer, scout = locked[deal.buyer_id], locked[deal.scout_id]
        scout.balance_hold = max(0, scout.balance_hold - scout.scout_rate)
        deal.verdict = "scout" if warn else "seller"
        deal.decided_by = moderator
        if warn:
            scout.warnings_count += 1
        # Для прежних покупок восстановить способ списания по журналу.
        if deal.spent_credit is None:
            debit = await session.scalar(
                select(Transaction.id)
                .where(
                    Transaction.deal_id == deal.id,
                    Transaction.user_id == buyer.id,
                    Transaction.type == TransactionType.DEBIT_CREDIT,
                )
                .limit(1)
            )
            deal.spent_credit = debit is not None
        if deal.spent_credit:
            return_opening(buyer, deal)
        deal.status = DealStatus.REFUNDED
        deal.dispute_pending = False
        session.add(
            Transaction(
                user_id=buyer.id,
                deal_id=deal.id,
                type=TransactionType.REFUND,
                amount=0,
                comment="Возвращено открытие" if deal.spent_credit else "Спор по VIP без списания открытия",
            )
        )
        await session.flush()
        await _recalc_shadow_ban(session, buyer)
        await session.commit()
        return deal


async def resolve_dispute_reject_buyer(deal_id: int, *, fraud=False, moderator=None) -> Deal | None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.status != DealStatus.DISPUTE:
            return None
        deal.dispute_pending = False
        deal.verdict = "fraud" if fraud else "valid"
        deal.decided_by = moderator
        users = {
            uid: await session.get(User, uid, with_for_update=True)
            for uid in sorted({deal.scout_id, deal.buyer_id})
        }
        scout = users[deal.scout_id]
        if fraud:
            buyer = users[deal.buyer_id]
            buyer.buyer_strikes = (buyer.buyer_strikes or 0) + 1
            if buyer.buyer_strikes == 2:
                buyer.suspended_until = utcnow() + timedelta(days=7)
        await _release_hold_and_reward(session, deal, scout)
        await session.commit()
        return deal


# --------------------------------------------------------------------------
# Тарифы байера (раздел 5 ТЗ)
# --------------------------------------------------------------------------


async def apply_buyer_plan(
    buyer_id: int, plan_code: BuyerPlanCode, external_payment_id: str | None = None
) -> User | None:
    plan = BUYER_PLANS[plan_code.value]
    async with get_session() as session:
        if external_payment_id:
            if session.get_bind().dialect.name == "postgresql":
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(20261220,hashtext(:key))"),
                    {"key": external_payment_id},
                )
            if await session.get(PlanReceipt, external_payment_id) or await session.scalar(
                select(Transaction.id).where(Transaction.external_payment_id == external_payment_id).limit(1)
            ):
                return None
        buyer = await session.get(User, buyer_id, with_for_update=True)
        if not buyer or (plan_code == BuyerPlanCode.TRIAL and buyer.used_trial):
            return None
        if external_payment_id:
            session.add(PlanReceipt(key=external_payment_id, user_id=buyer_id))
        if plan_code == BuyerPlanCode.VIP_EXTRA and not active(buyer.subscription_until):
            return None
        buyer.buyer_plan = plan_code
        now = utcnow()

        if plan_code == BuyerPlanCode.PRO:
            buyer.pro_left = ((buyer.pro_left or 0) if active(buyer.pro_until) else 0) + plan["credits"]
            buyer.pro_until = max(now, as_utc(buyer.pro_until) or now) + timedelta(days=plan["ttl_days"])
        elif plan_code == BuyerPlanCode.VIP:
            if buyer.vip_left is None and active(buyer.subscription_until):
                buyer.legacy_until = buyer.subscription_until
            buyer.vip_left = ((buyer.vip_left or 0) if active(buyer.subscription_until) else 0) + plan[
                "credits"
            ]
            buyer.subscription_until = max(as_utc(buyer.subscription_until) or now, now) + timedelta(
                days=plan["ttl_days"]
            )
            buyer.reminder_3d_sent = False
            buyer.reminder_1d_sent = False
        else:
            _clear_expired_credits(buyer)
            buyer.buyer_credits += plan["credits"]
            if plan["ttl_days"]:
                buyer.package_expires_at = utcnow() + timedelta(days=plan["ttl_days"])
            if plan_code == BuyerPlanCode.TRIAL:
                buyer.used_trial = True

        session.add(
            Transaction(
                user_id=buyer.id,
                type=TransactionType.TOPUP,
                amount=plan["price"],
                comment=f"Покупка тарифа: {plan['title']}",
                external_payment_id=external_payment_id,
            )
        )
        await session.commit()
        await session.refresh(buyer)
        return buyer


async def is_payment_processed(external_payment_id: str) -> bool:
    """Защита от повторного зачисления, если ЮKassa пришлёт один и тот же вебхук дважды."""
    async with get_session() as session:
        res = await session.execute(
            select(Transaction).where(Transaction.external_payment_id == external_payment_id).limit(1)
        )
        return res.scalar_one_or_none() is not None


# --------------------------------------------------------------------------
# Выплаты скауту (раздел 6 ТЗ)
# --------------------------------------------------------------------------


async def create_payout_request(user_id: int, amount, payment_type) -> PayoutRequest:
    async with get_session() as session:
        user = await session.get(User, user_id, with_for_update=True)
        amount = Decimal(str(amount))
        if (
            not user
            or not user.offer_accepted
            or user.role != UserRole.SCOUT
            or amount <= 0
            or amount > user.balance_available
            or user.payment_type != payment_type
        ):
            raise ValueError("Данные изменились. Создайте заявку заново в кабинете.")
        old = await session.scalar(
            select(PayoutRequest).where(PayoutRequest.user_id == user_id, PayoutRequest.state == "pending")
        )
        if old:
            raise ValueError(f"Выплата №{old.id} ожидает сверки. Обратитесь к администратору.")
        order = PayoutRequest(user_id=user_id, amount=amount)
        session.add(order)
        await session.commit()
        return order


async def pending_payouts():
    async with get_session() as session:
        return list(
            (
                await session.scalars(
                    select(PayoutRequest)
                    .where(PayoutRequest.state == "pending")
                    .order_by(PayoutRequest.id)
                    .limit(20)
                )
            ).all()
        )


async def finish_payout(request_id: int, *, cancel=False):
    """Одновременно может существовать только один открытый запрос пользователя."""
    async with get_session() as session:
        order = await session.get(PayoutRequest, request_id, with_for_update=True)
        if not order or order.state != "pending":
            return None
        user = await session.get(User, order.user_id, with_for_update=True)
        if cancel:
            order.state = "cancelled"
        else:
            if user.balance_available < order.amount:
                raise ValueError("Баланс изменился, нужна ручная сверка.")
            user.balance_available -= order.amount
            session.add(
                Transaction(
                    user_id=user.id,
                    type=TransactionType.PAYOUT,
                    amount=order.amount,
                    comment=f"Выплата №{order.id}",
                )
            )
            order.state = "paid"
        await session.commit()
        return user, order


# --------------------------------------------------------------------------
# Запросы для фоновых задач (раздел 7 ТЗ)
# --------------------------------------------------------------------------


async def get_deals_for_scout_ping(delay_hours: int = 6) -> list[Deal]:
    """Сделки проданные 6-8 часов назад — пора пингануть скаута о встрече."""
    from datetime import timedelta

    now = utcnow()
    window_end = now - timedelta(hours=delay_hours)
    async with get_session() as session:
        res = await session.execute(
            select(Deal).where(
                Deal.status == DealStatus.SOLD,
                Deal.scout_meeting_pinged == False,  # noqa: E712
                Deal.contact_pending.is_(False),
                Deal.sold_at <= window_end,
            )
        )
        return list(res.scalars().all())


async def mark_scout_meeting_pinged(deal_id: int) -> None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        deal.scout_meeting_pinged = True
        await session.commit()


async def get_deals_awaiting_review(delay_hours: int) -> list[Deal]:
    cutoff = utcnow() - timedelta(hours=delay_hours)
    async with get_session() as session:
        res = await session.execute(
            select(Deal).where(
                Deal.status == DealStatus.SOLD,
                Deal.review_requested == False,  # noqa: E712
                Deal.contact_pending.is_(False),
                Deal.sold_at <= cutoff,
            )
        )
        return list(res.scalars().all())


async def mark_review_requested(deal_id: int) -> None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if deal and deal.status == DealStatus.SOLD and not deal.review_requested:
            deal.review_requested = True
            deal.review_requested_at = utcnow()
            await session.commit()


async def get_deals_for_auto_accept(delay_hours: int) -> list[Deal]:
    from config import REVIEW_REQUEST_DELAY_HOURS

    cutoff = utcnow() - timedelta(hours=delay_hours)
    # При задержке доставки дать покупателю столько же времени, сколько при обычном запросе.
    review_cutoff = utcnow() - timedelta(hours=max(0, delay_hours - REVIEW_REQUEST_DELAY_HOURS))
    async with get_session() as session:
        res = await session.execute(
            select(Deal).where(
                Deal.status == DealStatus.SOLD,
                Deal.contact_pending.is_(False),
                Deal.review_requested.is_(True),
                or_(Deal.review_requested_at.is_(None), Deal.review_requested_at <= review_cutoff),
                Deal.sold_at <= cutoff,
            )
        )
        return list(res.scalars().all())


async def get_buyers_with_expiring_packages() -> list[User]:
    async with get_session() as session:
        res = await session.execute(select(User).where(User.package_expires_at.is_not(None)))
        return list(res.scalars().all())


async def get_buyers_with_expiring_subscription() -> list[User]:
    async with get_session() as session:
        res = await session.execute(select(User).where(User.subscription_until.is_not(None)))
        return list(res.scalars().all())


def _clear_expired_credits(user):
    if user.package_expires_at and as_utc(user.package_expires_at) <= utcnow():
        user.buyer_credits = 0
        user.package_expires_at = None
        return True
    return False


def _return_credit(user):
    _clear_expired_credits(user)
    user.buyer_credits += 1


async def expire_package(user_id: int):
    async with get_session() as session:
        user = await session.get(User, user_id, with_for_update=True)
        expired = _clear_expired_credits(user)
        await session.commit()
        return expired


async def expire_subscription(user_id: int):
    async with get_session() as session:
        user = await session.get(User, user_id, with_for_update=True)
        if not user.subscription_until or as_utc(user.subscription_until) > utcnow():
            return False
        user.subscription_until = None
        user.vip_left = 0
        if user.buyer_plan == BuyerPlanCode.VIP:
            user.buyer_plan = None
        await session.commit()
        return True


async def mark_reminder_sent(user_id: int, which: str) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        setattr(user, f"reminder_{which}_sent", True)
        await session.commit()


async def finish_contact_delivery(deal_id, buyer_id, *, rejected=False):
    """При однозначном отказе Telegram снимаем резерв. При таймауте остаётся доступ из истории."""
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if (
            not deal
            or deal.buyer_id != buyer_id
            or not deal.contact_pending
            or deal.status != DealStatus.SOLD
        ):
            return False
        deal.contact_pending = False
        if rejected:
            users = {
                uid: await session.get(User, uid, with_for_update=True)
                for uid in sorted({buyer_id, deal.scout_id})
            }
            buyer, scout = users[buyer_id], users[deal.scout_id]
            if deal.spent_credit:
                return_opening(buyer, deal)
            buyer.buyer_total_purchases -= 1
            scout.balance_hold = max(0, scout.balance_hold - scout.scout_rate)
            session.add_all(
                [
                    Transaction(
                        user_id=buyer.id,
                        deal_id=deal_id,
                        type=TransactionType.REFUND,
                        amount=0,
                        comment="Отмена из-за отказа Telegram",
                    ),
                    Transaction(
                        user_id=scout.id,
                        deal_id=deal_id,
                        type=TransactionType.HOLD,
                        amount=-scout.scout_rate,
                        comment="Отмена резерва при отказе Telegram",
                    ),
                ]
            )
            deal.needs_proof = False
            deal.credit_source = None
            deal.buyer_id = deal.spent_credit = deal.sold_at = None
            deal.status = DealStatus.IN_FEED
        else:
            deal.sold_at = utcnow()
        await session.commit()
        return True


async def save_meeting_feedback(deal_id, scout_id, note):
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.scout_id != scout_id or not deal.buyer_id or deal.meeting_feedback:
            return False
        deal.meeting_feedback = note
        deal.meeting_pending = True
        await session.commit()
        return True


async def pending_notifications():
    async with get_session() as session:
        return list(
            await session.scalars(
                select(Deal)
                .where(
                    or_(
                        Deal.dispute_pending.is_(True),
                        Deal.meeting_pending.is_(True),
                        Deal.contact_pending.is_(True),
                        (Deal.status == DealStatus.SOLD)
                        & Deal.review_requested.is_(False)
                        & (Deal.sold_at < utcnow() - timedelta(hours=48)),
                    )
                )
                .order_by(Deal.id)
                .limit(25)
            )
        )


async def notification_sent(deal_id, kind):
    column = {"meeting": Deal.meeting_pending, "dispute": Deal.dispute_pending}[kind]
    async with get_session() as session:
        await session.execute(update(Deal).where(Deal.id == deal_id).values({column: False}))
        await session.commit()
