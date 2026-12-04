"""
Конфигурация бота. Все значения берутся из переменных окружения.
На Railway — задаются в разделе Variables. Локально — через файл .env.
"""
import os
from dotenv import load_dotenv

load_dotenv()

# Токен бота, выданный @BotFather
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()

# Юзернейм бота без @ (например, MyShopBot) — нужен, чтобы после оплаты
# ЮKassa вернула покупателя обратно в чат с ботом (return_url)
BOT_USERNAME: str = os.getenv("BOT_USERNAME", "").strip().lstrip("@")

# ID закрытого чата/группы админов (число со знаком минус для групп, начинается на -100... для супергрупп)
def _chat_id(name: str) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw or "0")
    except ValueError:
        raise ValueError(f"{name}: нужен числовой Telegram ID, а не имя чата.") from None


ADMIN_CHAT_ID: int = _chat_id("ADMIN_CHAT_ID")

# ID канала "Лента предложений", куда бот публикует одобренные заявки (без контактов)
FEED_CHANNEL_ID: int = _chat_id("FEED_CHANNEL_ID")

# Строка подключения к PostgreSQL (Railway даёт готовую DATABASE_URL)
# Пример: postgresql+asyncpg://user:password@host:port/dbname
def _normalize_database_url(raw: str) -> str:
    """
    Приводит DATABASE_URL к виду, который понимает SQLAlchemy + asyncpg.
    - Railway отдаёт строку вида postgres://...      -> меняем на postgresql+asyncpg://
    - Neon отдаёт строку вида postgresql://...?sslmode=require
      -> меняем на postgresql+asyncpg://..., а sslmode убираем из URL
         (asyncpg не знает параметр sslmode — это синтаксис psycopg2;
         SSL для Neon включаем отдельно через connect_args, см. database/db.py)
    """
    raw = raw.strip()
    if not raw:
        return raw
    if raw.startswith("postgres://"):
        raw = "postgresql+asyncpg://" + raw[len("postgres://"):]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+asyncpg://" + raw[len("postgresql://"):]
    return raw.split("?")[0]  # отбрасываем query-параметры (sslmode и т.п.)


_RAW_DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

# Строка подключения к PostgreSQL (Railway даёт готовую DATABASE_URL,
# для Neon её нужно скопировать из личного кабинета — см. README/чеклист)
DATABASE_URL: str = _normalize_database_url(_RAW_DATABASE_URL)

# Neon (и некоторые другие облачные Postgres) требуют SSL-соединение.
# Определяем это по исходной строке, до того как мы из неё убрали ?sslmode=require.
DATABASE_NEEDS_SSL: bool = "sslmode=require" in _RAW_DATABASE_URL or "neon.tech" in _RAW_DATABASE_URL

# Ключи ЮKassa (берутся в личном кабинете kassa.yandex.ru)
YOOKASSA_SHOP_ID: str = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY: str = os.getenv("YOOKASSA_SECRET_KEY", "")

# --- Бизнес-константы из ТЗ ---

# Ставка скаута за сделку по уровню (в рублях)
SCOUT_RATES = {
    "novice": 175,
    "advanced": 175,
    "pro": 175,
}

# Порог числа успешных сделок для перехода на следующий уровень
SCOUT_LEVEL_THRESHOLDS = {
    "advanced": 10,   # 10 успешных сделок -> Продвинутый
    "pro": 30,        # 30 успешных сделок -> PRO
}

# Тарифы байера: код -> (название, цена в руб., кол-во открытий контактов, срок жизни в днях)
BUYER_PLANS = {
    "trial": {"title": "Пробная", "price": 250, "credits": 1, "ttl_days": None, "one_time_only": True},
    "package": {"title": "Пакет контактов", "price": 500, "credits": 1, "ttl_days": 90, "one_time_only": False},
    "vip": {"title": "VIP-Долгосрок", "price": 20000, "credits": None, "ttl_days": 30, "one_time_only": False},
}

# Через сколько часов после открытия контакта запрашивать отзыв у байера
REVIEW_REQUEST_DELAY_HOURS = 12

# Через сколько часов без ответа байера сделка автопринимается
AUTO_ACCEPT_DELAY_HOURS = 48

# Срок жизни разового пакета (дублируется здесь для job'ов, см. BUYER_PLANS)
PACKAGE_LIFETIME_DAYS = 90

# За сколько дней до окончания подписки/пакета слать напоминание
SUBSCRIPTION_REMINDER_DAYS = (3, 1)

# --- Реферальная система ---
REFERRAL_L1_AMOUNT = 15.0    # ₽ фикс рефералу L1 за каждую сделку его реферала
REFERRAL_L2_AMOUNT = 3.75    # ₽ фикс рефералу L2 за каждую сделку

# --- Налоги ---
NDFL_RATE = 0.13             # НДФЛ 13% — удерживается если скаут НЕ самозанятый

# --- Антифрод байеров (теневой бан) ---
ANTIFRAUD_MIN_DEALS: int = 10          # минимум сделок за период, чтобы проверка вообще включилась
ANTIFRAUD_MAX_CANCEL_RATE: float = 0.5  # порог: строго больше 50% отменённых → теневой бан
ANTIFRAUD_PERIOD_DAYS: int = 30        # окно статистики — последний месяц

# --- Ручная оплата тарифов через Jump Finance (ссылка на оплату из кабинета терминала) ---
# Пока задана — бот показывает байеру эту ссылку, а админ подтверждает оплату кнопкой.
JUMP_PAYMENT_URL: str = os.getenv("JUMP_PAYMENT_URL", "")

# Бесплатные тарифы включаются только явным флагом для тестирования.
PAYMENTS_TEST_MODE: bool = os.getenv("PAYMENTS_TEST_MODE", "false").strip().lower() in ("true", "1", "yes")


def validate_config() -> None:
    missing = [name for name, value in (("BOT_TOKEN", BOT_TOKEN), ("DATABASE_URL", DATABASE_URL), ("ADMIN_CHAT_ID", ADMIN_CHAT_ID)) if not value]
    if missing:
        raise ValueError("Заполните Variables сервиса бота в Railway: " + ", ".join(missing))
    if not DATABASE_URL.startswith("postgresql+asyncpg://"):
        raise ValueError("DATABASE_URL должна содержать адрес PostgreSQL. В Railway выберите ссылку на Postgres.DATABASE_URL.")

# --- Jump Finance (API выплат) ---
JUMP_FINANCE_API_URL: str = os.getenv("JUMP_FINANCE_API_URL", "https://api.jump.finance/v1")
JUMP_FINANCE_API_KEY: str = os.getenv("JUMP_FINANCE_API_KEY", "")
JUMP_FINANCE_PARTNER_ID: str = os.getenv("JUMP_FINANCE_PARTNER_ID", "")
