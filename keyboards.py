"""
Все клавиатуры в одном месте — проще держать тексты кнопок согласованными с ТЗ.
"""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from config import BUYER_PLANS

# --- Раздел 3: выбор роли ---

def role_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🟢 Я Скаут (Искать)", callback_data="role:scout")],
        [InlineKeyboardButton("🔵 Я Перекупщик (Покупать)", callback_data="role:buyer")],
    ])


# Города с наибольшим объёмом рынка б/у смартфонов по данным Авито Q1 2026
# Топ по росту ресейла: Ставрополь +23%, Ярославль +10%, Москва +9%, Уфа +6%, Ростов +6%
# Топ по размеру рынка: Москва, СПб, Екатеринбург, Новосибирск, Казань
AVAILABLE_CITIES = [
    "Москва", "Санкт-Петербург", "Екатеринбург", "Новосибирск",
    "Казань", "Уфа", "Ростов-на-Дону", "Краснодар",
    "Пермь", "Челябинск", "Ставрополь", "Нижний Новгород",
    "Самара", "Ярославль", "Воронеж",
]


def city_choice_kb(prefix: str = "city", back: str = "nav:back") -> InlineKeyboardMarkup:
    """Выбор города — показывается и скаутам, и байерам при регистрации."""
    rows = []
    for i in range(0, len(AVAILABLE_CITIES), 2):
        row = [InlineKeyboardButton(AVAILABLE_CITIES[i], callback_data=f"{prefix}:{AVAILABLE_CITIES[i]}")]
        if i + 1 < len(AVAILABLE_CITIES):
            row.append(InlineKeyboardButton(AVAILABLE_CITIES[i + 1], callback_data=f"{prefix}:{AVAILABLE_CITIES[i + 1]}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=back)])
    return InlineKeyboardMarkup(rows)


def after_deal_kb() -> InlineKeyboardMarkup:
    """Кнопки после успешной подачи заявки скаутом."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📝 Отправить ещё заявку", callback_data="after_deal:new")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="after_deal:menu")],
    ])


# --- Раздел 4: меню скаута ---

def scout_main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["📝 Подать заявку"], ["💼 Мой кабинет"], ["📊 Моя статистика"], ["✏️ Мой профиль"], ["👥 Реферальная программа"], ["📚 Правила работы"], ["🔄 Сменить роль"]],
        resize_keyboard=True,
    )


def offer_kb() -> InlineKeyboardMarkup:
    """Принятие публичной оферты — обязательно перед первым выводом."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Принимаю оферту", callback_data="offer:accept")],
        [InlineKeyboardButton("📄 Читать оферту", url="https://applehub.ru/offer")],
    ])


def scout_meeting_kb(deal_id: int) -> InlineKeyboardMarkup:
    """Пинг скаута о том, состоялась ли встреча с продавцом."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Да, встреча состоялась", callback_data=f"scout_meeting_ok:{deal_id}")],
        [InlineKeyboardButton("❌ Встреча не состоялась", callback_data=f"scout_meeting_fail:{deal_id}")],
    ])


BUYER_PLATFORM_RULES = (
    "📋 <b>Правила платформы AppleHub</b>\n\n"
    "1. <b>Что мы продаём</b>\n"
    "AppleHub — это сервис лидогенерации. Мы продаём информацию: контакт продавца и "
    "время договорённости о встрече. Платформа не является стороной в сделке купли-продажи "
    "телефона — сделка происходит напрямую между байером и продавцом.\n\n"
    "2. <b>Качество лидов</b>\n"
    "Все заявки проходят модерацию перед публикацией. Скаут несёт ответственность "
    "за достоверность информации в анкете. За фейковые лиды — предупреждение и потеря выплаты.\n\n"
    "3. <b>Споры</b>\n"
    "При возникновении проблем — только через кнопку «❌ Проблема с лидом» с обязательным "
    "доказательством (фото, скриншот переписки). Спор без доказательства автоматически "
    "признаётся успешной сделкой.\n\n"
    "4. <b>Антифрод</b>\n"
    "Платформа отслеживает процент отменённых сделок. При превышении 50% отказов "
    "активируется теневой бан — задержка показа свежих объявлений.\n\n"
    "5. <b>Персональные данные</b>\n"
    "Используя платформу, вы соглашаетесь на обработку ваших данных. "
    "Контакты продавцов хранятся только для целей исполнения услуги и "
    "не передаются третьим лицам.\n\n"
    "По всем вопросам — кнопка 🆘 Поддержка / Спор."
)


def payment_type_kb(prefix: str = "payment", back: str = "nav:back") -> InlineKeyboardMarkup:
    """Выбор типа выплат при регистрации скаута."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Выплата 1 раз в месяц", callback_data=f"{prefix}:biweekly")],
        [InlineKeyboardButton("⚡️ Самозанятость — бонус до +50%", callback_data=f"{prefix}:self_employed")],
        [InlineKeyboardButton("⬅️ Назад", callback_data=back)],
    ])


def scout_cabinet_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💸 Запросить выплату", callback_data="payout:request")],
    ])


def payout_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Подтвердить", callback_data="payout:confirm")],
        [InlineKeyboardButton("❌ Отмена", callback_data="payout:cancel")],
    ])


# --- Раздел 5: меню байера ---

def buyer_main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["📱 Лента предложений"], ["💳 Мой тариф / Баланс"], ["✏️ Мой профиль"], ["📋 История покупок"], ["📜 Правила платформы"], ["🆘 Поддержка / Спор"], ["🔄 Сменить роль"]],
        resize_keyboard=True,
    )


def buyer_plans_kb(show_trial: bool) -> InlineKeyboardMarkup:
    rows = []
    if show_trial:
        p = BUYER_PLANS["trial"]
        rows.append([InlineKeyboardButton(
            f"{p['title']} ({p['price']}₽ / {p['credits']} контакт)", callback_data="plan:trial"
        )])
    p = BUYER_PLANS["package"]
    rows.append([InlineKeyboardButton(
        f"{p['title']} ({p['price']}₽ / 1 шт.)", callback_data="plan:package"
    )])
    p = BUYER_PLANS["vip"]
    rows.append([InlineKeyboardButton(
        f"{p['title']} ({p['price']}₽ / 1 месяц)", callback_data="plan:vip"
    )])
    return InlineKeyboardMarkup(rows)


def open_contact_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔓 Открыть контакт (Спишется 1 сделка)", callback_data=f"buy:{deal_id}")],
    ])


def swipe_kb(deal_id: int) -> InlineKeyboardMarkup:
    """Карточка в ленте: 👍 слева, 👎 справа."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("👍 Хочу купить", callback_data=f"swipe_buy:{deal_id}"),
        InlineKeyboardButton("👎 Дальше", callback_data=f"swipe_skip:{deal_id}"),
    ]])


def swipe_confirm_kb(deal_id: int) -> InlineKeyboardMarkup:
    """Подтверждение покупки — чтобы избежать случайного списания."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Подтвердить покупку", callback_data=f"swipe_confirm:{deal_id}")],
        [InlineKeyboardButton("❌ Отмена — вернуться к карточке", callback_data=f"swipe_cancel:{deal_id}")],
    ])


def swipe_next_kb() -> InlineKeyboardMarkup:
    """Кнопка продолжить после успешной покупки контакта в ленте."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("➡️ Следующее предложение", callback_data="swipe_continue"),
    ]])


def review_request_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Да, всё супер", callback_data=f"review_ok:{deal_id}")],
        [InlineKeyboardButton("❌ Проблема с лидом", callback_data=f"review_bad:{deal_id}")],
    ])


def dispute_category_kb(deal_id: int) -> InlineKeyboardMarkup:
    """Выбор категории проблемы — обязателен для подачи спора."""
    categories = [
        ("📱 Дефект устройства", "defect"),
        ("🚫 Продавец не пришёл", "no_show"),
        ("💰 Цена изменилась", "price_change"),
        ("📵 Продавец не отвечает", "no_answer"),
        ("🤥 Фейковое объявление", "fake"),
        ("📦 Телефон уже продан", "already_sold"),
    ]
    rows = [[InlineKeyboardButton(label, callback_data=f"dispute_cat:{deal_id}:{code}")]
            for label, code in categories]
    return InlineKeyboardMarkup(rows)


# --- Раздел 6: модерация и арбитраж (админ-чат) ---

def admin_moderation_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Одобрить (В ленту)", callback_data=f"mod_approve:{deal_id}")],
        [InlineKeyboardButton("❌ Отклонить", callback_data=f"mod_reject:{deal_id}")],
        [InlineKeyboardButton("🗑 Отменить заявку", callback_data=f"ad:withdraw:{deal_id}")],
    ])


def admin_reject_reason_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Дорого", callback_data=f"reason:{deal_id}:Дорого")],
        [InlineKeyboardButton("Фейк", callback_data=f"reason:{deal_id}:Фейк")],
        [InlineKeyboardButton("Мало инфы", callback_data=f"reason:{deal_id}:Мало инфы")],
    ])


def admin_dispute_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Возврат Байеру", callback_data=f"dispute_refund:{deal_id}")],
        [InlineKeyboardButton("Отказать Байеру (Лид верный)", callback_data=f"dispute_reject:{deal_id}")],
    ])


def admin_payout_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Выплачено", callback_data=f"payout_done:{user_id}")],
    ])


def payment_claim_kb(plan_code: str) -> InlineKeyboardMarkup:
    """Кнопка байера «Я оплатил» — отправляет заявку на подтверждение админу."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Я оплатил", callback_data=f"paid:{plan_code}")],
    ])


def admin_payment_kb(buyer_id: int, plan_code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Оплата пришла", callback_data=f"pay_ok:{buyer_id}:{plan_code}")],
        [InlineKeyboardButton("❌ Оплаты нет", callback_data=f"pay_no:{buyer_id}:{plan_code}")],
    ])


def back_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([["⬅️ Назад"], ["🏠 Главное меню"]], resize_keyboard=True)


def profile_kb(is_scout: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("✏️ Изменить никнейм", callback_data="profile:nickname")],
            [InlineKeyboardButton("📍 Изменить город", callback_data="profile:city")]]
    if is_scout:
        rows.append([InlineKeyboardButton("💳 Изменить тип выплат", callback_data="profile:payment")])
    rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="nav:menu")])
    return InlineKeyboardMarkup(rows)


def admin_withdraw_kb(deal_id: int, confirm: bool = False) -> InlineKeyboardMarkup:
    if confirm:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Подтвердить снятие", callback_data=f"ad:confirm:{deal_id}")],
            [InlineKeyboardButton("⬅️ Назад", callback_data=f"ad:view:{deal_id}")],
        ])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🗑 Снять объявление", callback_data=f"ad:withdraw:{deal_id}")],
        [InlineKeyboardButton("📋 Все объявления", callback_data="ads:page:0")],
    ])
