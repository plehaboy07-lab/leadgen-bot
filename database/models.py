"""
Модели БД согласно разделу 2 ТЗ.

Users          — все участники: скауты, байеры, админы
Deals          — заявки/лиды от скаутов
Transactions   — лог пополнений и выплат
"""

import enum
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


# --------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------


class UserRole(str, enum.Enum):
    SCOUT = "scout"
    BUYER = "buyer"
    ADMIN = "admin"


class ScoutLevel(str, enum.Enum):
    NOVICE = "novice"  # Новичок — 200₽
    ADVANCED = "advanced"  # Продвинутый — 250₽
    PRO = "pro"  # PRO — 300₽


class DealStatus(str, enum.Enum):
    PENDING_MODERATION = "pending_moderation"  # На модерации
    IN_FEED = "in_feed"  # В ленте
    SOLD = "sold"  # Куплен байером (контакт открыт)
    DISPUTE = "dispute"  # Спор
    SUCCESS = "success"  # Успешно (холд разморожен)
    REJECTED = "rejected"  # Отклонена админом
    REFUNDED = "refunded"  # Возврат байеру по итогам спора


class BuyerPlanCode(str, enum.Enum):
    TRIAL = "trial"
    PACKAGE = "package"
    VIP = "vip"
    PRO = "pro"
    VIP_EXTRA = "vip_extra"


class PaymentType(str, enum.Enum):
    BIWEEKLY = "biweekly"  # Выплата 2 раза в месяц
    SELF_EMPLOYED = "self_employed"  # Самозанятость (лояльность + 24/7)


class TransactionType(str, enum.Enum):
    TOPUP = "topup"  # Пополнение байером (покупка пакета/подписки)
    PAYOUT = "payout"  # Выплата скауту
    HOLD = "hold"  # Перевод в холд (после продажи лида)
    RELEASE = "release"  # Разморозка холда -> баланс скаута
    REFUND = "refund"  # Возврат байеру по спору
    DEBIT_CREDIT = "debit_credit"  # Списание 1 открытия с баланса байера


# --------------------------------------------------------------------------
# User
# --------------------------------------------------------------------------


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    role: Mapped[UserRole | None] = mapped_column(Enum(UserRole), nullable=True)

    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    scout_nickname: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payout_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    city: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payment_type: Mapped[PaymentType | None] = mapped_column(Enum(PaymentType), nullable=True)

    # --- Поля скаута ---
    scout_level: Mapped[ScoutLevel] = mapped_column(Enum(ScoutLevel), default=ScoutLevel.NOVICE)
    scout_rating: Mapped[int] = mapped_column(Integer, default=0)  # всего успешных сделок
    monthly_deals: Mapped[int] = mapped_column(Integer, default=0)  # сделок в текущем месяце (для лояльности)
    balance_available: Mapped[float] = mapped_column(Numeric(10, 2), default=0)
    balance_hold: Mapped[float] = mapped_column(Numeric(10, 2), default=0)
    warnings_count: Mapped[int] = mapped_column(Integer, default=0)

    # --- Поля байера ---
    pro_left: Mapped[int | None] = mapped_column(Integer)
    vip_left: Mapped[int | None] = mapped_column(Integer)
    buyer_strikes: Mapped[int | None] = mapped_column(Integer)
    pro_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    legacy_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspended_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    buyer_blocked: Mapped[bool | None] = mapped_column(Boolean)

    buyer_credits: Mapped[int] = mapped_column(Integer, default=0)  # доступно открытий
    buyer_plan: Mapped[BuyerPlanCode | None] = mapped_column(Enum(BuyerPlanCode), nullable=True)
    subscription_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    package_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_trial: Mapped[bool] = mapped_column(Boolean, default=False)
    reminder_3d_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    reminder_1d_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    buyer_total_purchases: Mapped[int] = mapped_column(Integer, default=0)  # всего покупок
    buyer_total_disputes: Mapped[int] = mapped_column(Integer, default=0)  # всего споров
    is_shadow_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    referrer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    grandparent_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    referral_code: Mapped[str | None] = mapped_column(String(16), unique=True, nullable=True)
    referral_earnings: Mapped[float] = mapped_column(Numeric(10, 2), default=0)
    offer_accepted: Mapped[bool] = mapped_column(Boolean, default=False)
    inn: Mapped[str | None] = mapped_column(String(12), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    deals_as_scout: Mapped[list["Deal"]] = relationship(
        "Deal", foreign_keys="Deal.scout_id", back_populates="scout"
    )
    deals_as_buyer: Mapped[list["Deal"]] = relationship(
        "Deal", foreign_keys="Deal.buyer_id", back_populates="buyer"
    )

    @property
    def scout_rate(self) -> int:
        from config import SCOUT_RATES

        return SCOUT_RATES[self.scout_level.value]


# --------------------------------------------------------------------------
# Deal
# --------------------------------------------------------------------------


class Deal(Base):
    __tablename__ = "deals"

    id: Mapped[int] = mapped_column(primary_key=True)
    scout_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    buyer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)

    status: Mapped[DealStatus] = mapped_column(Enum(DealStatus), default=DealStatus.PENDING_MODERATION)

    # --- Анкета (см. сценарий подачи заявки, пункты 1-7 ТЗ) ---
    photo_file_ids: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON-список file_id, до 3 фото
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    battery_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    defects_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    district: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    seller_contact: Mapped[str | None] = mapped_column(String(256), nullable=True)
    scout_name_used: Mapped[str | None] = mapped_column(String(64), nullable=True)  # имя скаута при общении
    meeting_time: Mapped[str | None] = mapped_column(Text, nullable=True)  # до 2000 символов в анкете
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispute_category: Mapped[str | None] = mapped_column(String(64), nullable=True)  # категория проблемы
    dispute_proof_file_id: Mapped[str | None] = mapped_column(
        String(256), nullable=True
    )  # доказательство  # скрыто до покупки

    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    dispute_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    feed_message_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )  # id сообщения в канале-ленте
    admin_message_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )  # id сообщения в админ-чате

    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    review_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    contact_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    spent_credit: Mapped[bool | None] = mapped_column(Boolean)
    proof_kind: Mapped[str | None] = mapped_column(String(12))
    dispute_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    meeting_feedback: Mapped[str | None] = mapped_column(Text)
    meeting_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    credit_source: Mapped[str | None] = mapped_column(Text)
    first_file: Mapped[str | None] = mapped_column(Text)
    first_kind: Mapped[str | None] = mapped_column(Text)
    first_exception: Mapped[str | None] = mapped_column(Text)
    scout_result: Mapped[str | None] = mapped_column(Text)
    scout_statement: Mapped[str | None] = mapped_column(Text)
    verdict: Mapped[str | None] = mapped_column(Text)
    channel_state: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[int | None] = mapped_column(BigInteger)
    needs_proof: Mapped[bool | None] = mapped_column(Boolean)
    contact_reminded: Mapped[bool | None] = mapped_column(Boolean)
    scout_reminded: Mapped[bool | None] = mapped_column(Boolean)
    ask_buyer: Mapped[bool | None] = mapped_column(Boolean)
    ask_scout: Mapped[bool | None] = mapped_column(Boolean)
    spot_check: Mapped[bool | None] = mapped_column(Boolean)
    first_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scout_due: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    channel_attempt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispute_started: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    review_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    scout_meeting_pinged: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    scout: Mapped["User"] = relationship("User", foreign_keys=[scout_id], back_populates="deals_as_scout")
    buyer: Mapped["User | None"] = relationship(
        "User", foreign_keys=[buyer_id], back_populates="deals_as_buyer"
    )


# --------------------------------------------------------------------------
# Transaction
# --------------------------------------------------------------------------


class ModerationRejectionPrompt(Base):
    """Запрос причины в группе. Инициатор и автор решения могут различаться."""

    __tablename__ = "moderation_rejection_prompts"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    moderator_id: Mapped[int] = mapped_column(BigInteger, index=True)
    deal_id: Mapped[int] = mapped_column(ForeignKey("deals.id"), index=True)
    published: Mapped[bool | None] = mapped_column(Boolean)
    source_message_id: Mapped[int] = mapped_column(BigInteger)
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    deal_id: Mapped[int | None] = mapped_column(ForeignKey("deals.id"), nullable=True)

    type: Mapped[TransactionType] = mapped_column(Enum(TransactionType))
    amount: Mapped[float] = mapped_column(Numeric(10, 2), default=0)
    comment: Mapped[str | None] = mapped_column(String(256), nullable=True)

    # ID платежа в ЮKassa — нужен, чтобы не зачислить один и тот же платёж дважды,
    # если вебхук придёт повторно (ЮKassa может слать уведомление больше одного раза)
    external_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PlanReceipt(Base):
    """Отдельный ключ защищает новые операции, даже если раньше в журнале были повторы."""

    __tablename__ = "plan_receipts"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PayoutRequest(Base):
    __tablename__ = "payout_requests"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    amount: Mapped[float] = mapped_column(Numeric(10, 2))
    state: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CaseAttachment(Base):
    __tablename__ = "case_attachments"
    id: Mapped[int] = mapped_column(primary_key=True)
    deal_id: Mapped[int] = mapped_column(ForeignKey("deals.id"), index=True)
    side: Mapped[str] = mapped_column(String(12))
    note: Mapped[str | None] = mapped_column(Text)
    file_id: Mapped[str | None] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(String(12))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
