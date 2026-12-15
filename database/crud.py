"""
CRUD-хелперы. Все хендлеры дёргают эти функции, а не работают с сессией напрямую —
так бизнес-логика (начисления, холды, уровни) живёт в одном месте.
"""
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select, update

from database.db import get_session
from database.models import (
    BuyerPlanCode,
    Deal,
    DealStatus,
    PaymentType,
    ModerationRejectionPrompt,
    ScoutLevel,
    Transaction,
    TransactionType,
    User,
    UserRole,
)
from config import (
    ACTIVE_CITY,
    ANTIFRAUD_MAX_CANCEL_RATE,
    ANTIFRAUD_MIN_DEALS,
    ANTIFRAUD_PERIOD_DAYS,
    BUYER_PLANS,
    SCOUT_LEVEL_THRESHOLDS,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


REJECTION_REASON_MAX_LENGTH = 200


def _validate_rejection_reason(reason: str) -> str:
    reason = reason.strip()
    if not reason:
        raise ValueError("Напишите непустую причину отклонения текстом.")
    if len(reason) > REJECTION_REASON_MAX_LENGTH:
        raise ValueError(f"Причина отказа: максимум {REJECTION_REASON_MAX_LENGTH} символов. Сейчас: {len(reason)}.")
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
    successful = sum(counts.get(status, 0) for status in (
        DealStatus.SOLD, DealStatus.SUCCESS, DealStatus.DISPUTE,
    ))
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
        bonus_pct = get_loyalty_bonus_percent(int(scout.monthly_deals))
        return round(base * (1 + bonus_pct / 100), 2)
    return base


async def set_city(user_id: int, city: str) -> None:
    if city != ACTIVE_CITY:
        raise ValueError("Сейчас платформа работает только в Москве.")
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.city = city
        await session.commit()


import random as _random, string as _string

def _generate_code(user_id: int) -> str:
    suffix = ''.join(_random.choices(_string.ascii_uppercase + _string.digits, k=4))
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


async def set_referrer(user_id: int, referrer_id: int) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        if user.referrer_id:
            return
        referrer = await session.get(User, referrer_id)
        if not referrer:
            return
        user.referrer_id = referrer_id
        if referrer.referrer_id:
            user.grandparent_id = referrer.referrer_id
        await session.commit()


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

async def approve_deal(deal_id: int) -> Deal:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.status != DealStatus.PENDING_MODERATION or not deal.submitted_at:
            raise ValueError("Заявка уже рассмотрена или ещё не отправлена на модерацию.")
        if not is_moscow_deal(deal):
            raise ValueError("Сейчас можно публиковать только объявления Москвы. Проверьте город этой заявки.")
        deal.status = DealStatus.IN_FEED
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


async def create_rejection_prompt(chat_id: int, message_id: int, moderator_id: int,
                                  deal_id: int, source_message_id: int) -> None:
    async with get_session() as session:
        session.add(ModerationRejectionPrompt(chat_id=chat_id, message_id=message_id,
                    moderator_id=moderator_id, deal_id=deal_id, source_message_id=source_message_id))
        await session.commit()


async def get_rejection_prompt(chat_id: int, message_id: int):
    async with get_session() as session:
        return await session.get(ModerationRejectionPrompt, (chat_id, message_id))


async def cancel_rejection_prompt(chat_id: int, message_id: int, moderator_id: int) -> None:
    async with get_session() as session:
        prompt = await session.get(ModerationRejectionPrompt, (chat_id, message_id), with_for_update=True)
        if not prompt or prompt.moderator_id != moderator_id:
            raise ValueError("Ответить должен модератор, который нажал «Отклонить».")
        prompt.closed = True
        await session.commit()


async def reject_deal_from_prompt(chat_id: int, message_id: int, moderator_id: int, reason: str) -> Deal:
    reason = _validate_rejection_reason(reason)
    async with get_session() as session:
        # Сначала читаем идентификатор, затем блокируем заявку. Один порядок
        # блокировок не даёт ответам двух модераторов по одной заявке зависнуть.
        deal_id = (await session.execute(select(ModerationRejectionPrompt.deal_id).where(
            ModerationRejectionPrompt.chat_id == chat_id,
            ModerationRejectionPrompt.message_id == message_id,
        ))).scalar_one_or_none()
        if deal_id is None:
            raise ValueError("Запрос причины не найден. Нажмите «Отклонить» ещё раз.")
        deal = await session.get(Deal, deal_id, with_for_update=True)
        prompt = await session.get(ModerationRejectionPrompt, (chat_id, message_id), with_for_update=True)
        if prompt.moderator_id != moderator_id:
            raise ValueError("Ответить должен модератор, который нажал «Отклонить».")
        if prompt.closed or not deal or deal.status != DealStatus.PENDING_MODERATION or not deal.submitted_at:
            raise ValueError("Запрос уже закрыт или заявка уже рассмотрена.")
        deal.status = DealStatus.REJECTED
        deal.rejection_reason = reason
        await session.execute(update(ModerationRejectionPrompt).where(
            ModerationRejectionPrompt.deal_id == deal_id,
        ).values(closed=True))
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
            raise ValueError("Заявка уже закрыта или куплена. Для купленного контакта используйте разбор спора.")
        deal.status = DealStatus.REJECTED
        deal.rejection_reason = f"Снято администратором {moderator_id}"[:64]
        await session.commit()
        await session.refresh(deal)
        return deal


async def get_manageable_deals(offset: int = 0, limit: int = 11) -> list[Deal]:
    async with get_session() as session:
        return list((await session.execute(select(Deal).where(
            Deal.submitted_at.is_not(None),
            Deal.status.in_([DealStatus.PENDING_MODERATION, DealStatus.IN_FEED]),
        ).order_by(Deal.id.desc()).offset(max(0, offset)).limit(limit))).scalars().all())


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


async def submit_deal(deal_id: int, scout_id: int, seller_contact: str) -> Deal:
    """Окончание анкеты одной транзакцией; повтор не меняет сохранённую заявку."""
    async with get_session() as session:
        deal = await session.get(Deal, deal_id, with_for_update=True)
        if not deal or deal.scout_id != scout_id:
            raise ValueError("Заявка не найдена или принадлежит другому скауту.")
        if deal.submitted_at is not None:
            return deal
        if deal.status != DealStatus.PENDING_MODERATION:
            raise ValueError("Заявка уже закрыта.")
        required = (deal.model_name, deal.photo_file_ids, deal.district, deal.scout_name_used, deal.meeting_time)
        if any(not str(value or "").strip() for value in required) or deal.price is None or deal.battery_percent is None:
            raise ValueError("Анкета заполнена не полностью. Начните новую заявку.")
        contact = seller_contact.strip()
        if not contact or len(contact) > 256:
            raise ValueError("Контакт продавца должен содержать от 1 до 256 символов.")
        user = await session.get(User, scout_id)
        user.city = ACTIVE_CITY
        if not is_moscow_deal(deal):
            deal.district = f"{ACTIVE_CITY}, {deal.district}"
        deal.seller_contact = contact
        deal.submitted_at = utcnow()
        await session.commit()
        await session.refresh(deal)
        return deal


async def get_pending_moderation_notifications(limit: int = 20) -> list[Deal]:
    async with get_session() as session:
        res = await session.execute(
            select(Deal).where(
                Deal.status == DealStatus.PENDING_MODERATION,
                Deal.submitted_at.is_not(None),
                Deal.admin_message_id.is_(None),
            ).order_by(Deal.created_at).limit(limit)
        )
        return list(res.scalars().all())


async def reset_monthly_deals() -> list[int]:
    """Сбрасывает monthly_deals у всех скаутов в начале месяца.
    Возвращает список telegram_id скаутов-самозанятых для уведомления."""
    async with get_session() as session:
        res = await session.execute(select(User).where(User.role == UserRole.SCOUT))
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
            .where(Deal.buyer_id == buyer_id, Deal.status.in_([
                DealStatus.SOLD, DealStatus.SUCCESS, DealStatus.DISPUTE, DealStatus.REFUNDED
            ]))
            .order_by(Deal.sold_at.desc())
        )
        return list(res.scalars().all())


async def get_feed_deal_ids(shadow_banned: bool = False) -> list[int]:
    """Список ID заявок для свайп-ленты.
    Теневой бан: показываем объявления старше 10 минут — свежие идут честным байерам."""
    async with get_session() as session:
        q = select(Deal.id).where(Deal.status == DealStatus.IN_FEED, _moscow_filter())
        if shadow_banned:
            cutoff = utcnow() - timedelta(minutes=10)
            q = q.where(Deal.created_at <= cutoff)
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


async def buy_deal_contact(deal_id: int, buyer_id: int) -> Deal:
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
        if not buyer:
            raise DealUnavailable("Сначала зарегистрируйтесь через /start.")

        expires = buyer.subscription_until
        if expires and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        has_vip = expires and expires > utcnow()
        if not has_vip:
            if buyer.buyer_credits <= 0:
                raise NotEnoughCredits()
            buyer.buyer_credits -= 1
            session.add(Transaction(
                user_id=buyer.id, deal_id=deal.id, type=TransactionType.DEBIT_CREDIT,
                amount=0, comment="Списано 1 открытие контакта",
            ))

        deal.status = DealStatus.SOLD
        deal.buyer_id = buyer.id
        deal.sold_at = utcnow()
        buyer.buyer_total_purchases = int(buyer.buyer_total_purchases) + 1

        rate = scout.scout_rate
        scout.balance_hold = float(scout.balance_hold) + rate
        session.add(Transaction(
            user_id=scout.id, deal_id=deal.id, type=TransactionType.HOLD,
            amount=rate, comment="Холд за проданный лид",
        ))

        await session.commit()
        await session.refresh(deal)
        return deal


# --------------------------------------------------------------------------
# Отзыв байера / разморозка холда (раздел 5-6 ТЗ)
# --------------------------------------------------------------------------

async def _release_hold_and_reward(session, deal: Deal, scout: User) -> None:
    from config import REFERRAL_L1_AMOUNT, REFERRAL_L2_AMOUNT
    rate = calc_effective_rate(scout)
    scout.balance_hold = max(0.0, float(scout.balance_hold) - float(scout.scout_rate))
    scout.balance_available = float(scout.balance_available) + rate
    scout.scout_rating += 1
    scout.monthly_deals = int(scout.monthly_deals) + 1

    new_level = scout.scout_level
    if scout.scout_rating >= SCOUT_LEVEL_THRESHOLDS["pro"]:
        new_level = ScoutLevel.PRO
    elif scout.scout_rating >= SCOUT_LEVEL_THRESHOLDS["advanced"]:
        new_level = ScoutLevel.ADVANCED
    scout.scout_level = new_level

    deal.status = DealStatus.SUCCESS
    session.add(Transaction(
        user_id=scout.id, deal_id=deal.id, type=TransactionType.RELEASE,
        amount=rate, comment=f"Выплата за сделку ({rate}₽)",
    ))

    # Реферал L1 — тот кто пригласил скаута
    if scout.referrer_id:
        referrer = await session.get(User, scout.referrer_id)
        if referrer:
            referrer.balance_available = float(referrer.balance_available) + REFERRAL_L1_AMOUNT
            referrer.referral_earnings = float(referrer.referral_earnings or 0) + REFERRAL_L1_AMOUNT
            session.add(Transaction(
                user_id=referrer.id, deal_id=deal.id, type=TransactionType.RELEASE,
                amount=REFERRAL_L1_AMOUNT,
                comment=f"Реф. бонус L1 со скаута @{scout.username or scout.id}",
            ))

    # Реферал L2 — дедушка (тот кто пригласил L1)
    if scout.grandparent_id:
        grandparent = await session.get(User, scout.grandparent_id)
        if grandparent:
            grandparent.balance_available = float(grandparent.balance_available) + REFERRAL_L2_AMOUNT
            grandparent.referral_earnings = float(grandparent.referral_earnings or 0) + REFERRAL_L2_AMOUNT
            session.add(Transaction(
                user_id=grandparent.id, deal_id=deal.id, type=TransactionType.RELEASE,
                amount=REFERRAL_L2_AMOUNT,
                comment=f"Реф. бонус L2 со скаута @{scout.username or scout.id}",
            ))


async def mark_deal_success(deal_id: int) -> Deal:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        scout = await session.get(User, deal.scout_id)
        await _release_hold_and_reward(session, deal, scout)
        await session.commit()
        await session.refresh(deal)
        return deal


async def _recalc_shadow_ban(session, buyer: User) -> tuple[int, int]:
    """
    Антифрод: считает сделки байера за последние ANTIFRAUD_PERIOD_DAYS дней (по дате покупки)
    и выставляет/снимает is_shadow_banned. Возвращает (сделок, отменённых).
    Отменённая сделка — по ней был открыт спор (в т.ч. уже закрытый админом).
    Бан включается только когда сделок >= ANTIFRAUD_MIN_DEALS и доля отменённых > порога;
    когда условие перестаёт выполняться (старые сделки выпали из окна) — бан снимается.
    """
    since = utcnow() - timedelta(days=ANTIFRAUD_PERIOD_DAYS)
    base = (Deal.buyer_id == buyer.id, Deal.sold_at >= since)
    total = (await session.execute(
        select(func.count(Deal.id)).where(*base)
    )).scalar_one()
    cancelled = (await session.execute(
        select(func.count(Deal.id)).where(
            *base,
            or_(
                Deal.status.in_([DealStatus.DISPUTE, DealStatus.REFUNDED]),
                Deal.dispute_reason.is_not(None),
            ),
        )
    )).scalar_one()
    buyer.is_shadow_banned = bool(
        total >= ANTIFRAUD_MIN_DEALS and cancelled / total > ANTIFRAUD_MAX_CANCEL_RATE
    )
    return int(total), int(cancelled)


async def refresh_buyer_antifraud(buyer_id: int) -> tuple[bool, int, int]:
    """Пересчитывает теневой бан байера. Возвращает (бан, сделок за месяц, отменённых за месяц)."""
    async with get_session() as session:
        buyer = await session.get(User, buyer_id)
        total, cancelled = await _recalc_shadow_ban(session, buyer)
        await session.commit()
        return buyer.is_shadow_banned, total, cancelled


async def open_dispute(deal_id: int, reason: str, category: str = "", proof_file_id: str = "") -> Deal:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        deal.status = DealStatus.DISPUTE
        deal.dispute_reason = reason
        if category:
            deal.dispute_category = category
        if proof_file_id:
            deal.dispute_proof_file_id = proof_file_id
        # Увеличиваем счётчик споров у байера
        if deal.buyer_id:
            buyer = await session.get(User, deal.buyer_id)
            buyer.buyer_total_disputes = int(buyer.buyer_total_disputes) + 1
            await session.flush()  # чтобы спор попал в выборку антифрода
            await _recalc_shadow_ban(session, buyer)
        await session.commit()
        await session.refresh(deal)
        return deal


async def resolve_dispute_refund_buyer(deal_id: int) -> Deal:
    """Возврат байеру: лимит/деньги возвращаются, холд скаута сгорает, скауту — предупреждение."""
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        buyer = await session.get(User, deal.buyer_id)
        scout = await session.get(User, deal.scout_id)

        rate = scout.scout_rate
        scout.balance_hold = max(0.0, float(scout.balance_hold) - rate)
        scout.warnings_count += 1

        buyer.buyer_credits += 1  # возвращаем открытие
        deal.status = DealStatus.REFUNDED

        session.add(Transaction(
            user_id=buyer.id, deal_id=deal.id, type=TransactionType.REFUND,
            amount=rate, comment="Возврат байеру по итогам спора",
        ))
        await session.commit()
        await session.refresh(deal)
        return deal


async def resolve_dispute_reject_buyer(deal_id: int) -> Deal:
    """Лид был верным: байер лишается лимита (уже списан), скауту начисляются деньги."""
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        scout = await session.get(User, deal.scout_id)
        await _release_hold_and_reward(session, deal, scout)
        await session.commit()
        await session.refresh(deal)
        return deal


# --------------------------------------------------------------------------
# Тарифы байера (раздел 5 ТЗ)
# --------------------------------------------------------------------------

async def apply_buyer_plan(
    buyer_id: int, plan_code: BuyerPlanCode, external_payment_id: str | None = None
) -> User:
    plan = BUYER_PLANS[plan_code.value]
    async with get_session() as session:
        buyer = await session.get(User, buyer_id)
        buyer.buyer_plan = plan_code

        if plan_code == BuyerPlanCode.VIP:
            buyer.subscription_until = utcnow() + timedelta(days=plan["ttl_days"])
            buyer.reminder_3d_sent = False
            buyer.reminder_1d_sent = False
        else:
            buyer.buyer_credits += plan["credits"]
            if plan["ttl_days"]:
                buyer.package_expires_at = utcnow() + timedelta(days=plan["ttl_days"])
            if plan_code == BuyerPlanCode.TRIAL:
                buyer.used_trial = True

        session.add(Transaction(
            user_id=buyer.id, type=TransactionType.TOPUP,
            amount=plan["price"], comment=f"Покупка тарифа: {plan['title']}",
            external_payment_id=external_payment_id,
        ))
        await session.commit()
        await session.refresh(buyer)
        return buyer


async def is_payment_processed(external_payment_id: str) -> bool:
    """Защита от повторного зачисления, если ЮKassa пришлёт один и тот же вебхук дважды."""
    async with get_session() as session:
        res = await session.execute(
            select(Transaction).where(Transaction.external_payment_id == external_payment_id)
        )
        return res.scalar_one_or_none() is not None


# --------------------------------------------------------------------------
# Выплаты скауту (раздел 6 ТЗ)
# --------------------------------------------------------------------------

async def mark_payout_done(user_id: int, amount: float | None = None) -> User:
    async with get_session() as session:
        user = await session.get(User, user_id, with_for_update=True)
        available = float(user.balance_available)
        amount = available if amount is None else amount
        if amount <= 0 or amount > available:
            raise ValueError("Сумма выплаты недоступна.")
        user.balance_available = round(available - amount, 2)
        session.add(Transaction(
            user_id=user.id, type=TransactionType.PAYOUT,
            amount=amount, comment="Выплата произведена",
        ))
        await session.commit()
        await session.refresh(user)
        return user


# --------------------------------------------------------------------------
# Запросы для фоновых задач (раздел 7 ТЗ)
# --------------------------------------------------------------------------

async def get_deals_for_scout_ping(delay_hours: int = 6) -> list[Deal]:
    """Сделки проданные 6-8 часов назад — пора пингануть скаута о встрече."""
    from datetime import timedelta
    now = utcnow()
    window_start = now - timedelta(hours=delay_hours + 2)
    window_end = now - timedelta(hours=delay_hours)
    async with get_session() as session:
        res = await session.execute(
            select(Deal).where(
                Deal.status == DealStatus.SOLD,
                Deal.scout_meeting_pinged == False,  # noqa: E712
                Deal.sold_at >= window_start,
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
                Deal.sold_at <= cutoff,
            )
        )
        return list(res.scalars().all())


async def mark_review_requested(deal_id: int) -> None:
    async with get_session() as session:
        deal = await session.get(Deal, deal_id)
        deal.review_requested = True
        await session.commit()


async def get_deals_for_auto_accept(delay_hours: int) -> list[Deal]:
    cutoff = utcnow() - timedelta(hours=delay_hours)
    async with get_session() as session:
        res = await session.execute(
            select(Deal).where(
                Deal.status == DealStatus.SOLD,
                Deal.sold_at <= cutoff,
            )
        )
        return list(res.scalars().all())


async def get_buyers_with_expiring_packages() -> list[User]:
    async with get_session() as session:
        res = await session.execute(
            select(User).where(User.package_expires_at.is_not(None))
        )
        return list(res.scalars().all())


async def get_buyers_with_expiring_subscription() -> list[User]:
    async with get_session() as session:
        res = await session.execute(
            select(User).where(User.subscription_until.is_not(None))
        )
        return list(res.scalars().all())


async def expire_package(user_id: int) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.buyer_credits = 0
        user.package_expires_at = None
        await session.commit()


async def expire_subscription(user_id: int) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        user.subscription_until = None
        user.buyer_plan = None
        await session.commit()


async def mark_reminder_sent(user_id: int, which: str) -> None:
    async with get_session() as session:
        user = await session.get(User, user_id)
        setattr(user, f"reminder_{which}_sent", True)
        await session.commit()
