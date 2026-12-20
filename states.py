"""
python-telegram-bot не имеет встроенного FSM как aiogram — роль состояний
играют целочисленные константы ConversationHandler.states + context.user_data
как хранилище промежуточных ответов.
"""

# --- Регистрация скаута ---
SCOUT_REG_NICKNAME, SCOUT_REG_PHONE = range(2)

# --- Выбор города (скаут и байер при регистрации) ---
CITY_SELECT = 5

# --- Выбор типа выплат (только скауты) ---
PAYMENT_TYPE_SELECT = 6

# --- Анкета лида (раздел 4 ТЗ, шаги 1-9) ---
(
    DEAL_PHOTOS,
    DEAL_MODEL,
    DEAL_BATTERY,
    DEAL_DEFECTS,
    DEAL_DISTRICT,
    DEAL_PRICE,
    DEAL_SCOUT_NAME,
    DEAL_MEETING_TIME,
    DEAL_CONTACT,
) = range(10, 19)

# --- Запрос выплаты скаутом ---
PAYOUT_CONFIRM = 20
PAYOUT_DETAILS = 21

# --- Спор байера: категория и доказательство ---
DISPUTE_REASON = 30
DISPUTE_CATEGORY = 31
DISPUTE_PROOF = 32

# --- Модерация: причина отказа (вводит админ) ---
ADMIN_REJECT_REASON = 40

PROFILE_NICKNAME, PROFILE_CITY, PROFILE_PAYMENT, PROFILE_MENU = range(50, 54)
ROLE_SELECT = 4

# Ключи context.user_data, используемые во время заполнения анкеты
UD_DEAL_ID = "current_deal_id"
UD_REJECT_DEAL_ID = "reject_deal_id"
UD_DISPUTE_DEAL_ID = "dispute_deal_id"
MEETING_NOTE = 33
