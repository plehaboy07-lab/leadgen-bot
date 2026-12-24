"""
Все клавиатуры в одном месте — проще держать тексты кнопок согласованными с ТЗ.
"""

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from config import ACTIVE_CITY, BUYER_PLANS

# --- Раздел 3: выбор роли ---


def role_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🟢 Я Скаут (Искать)", callback_data="role:scout")],
            [InlineKeyboardButton("🔵 Я Перекупщик (Покупать)", callback_data="role:buyer")],
        ]
    )


# Совместимость со старыми клавиатурами; в новом входе выбора города нет.
AVAILABLE_CITIES = [ACTIVE_CITY]


def city_choice_kb(prefix: str = "city", back: str = "nav:back") -> InlineKeyboardMarkup:
    """Выбор города — показывается и скаутам, и байерам при регистрации."""
    rows = []
    for i in range(0, len(AVAILABLE_CITIES), 2):
        row = [InlineKeyboardButton(AVAILABLE_CITIES[i], callback_data=f"{prefix}:{AVAILABLE_CITIES[i]}")]
        if i + 1 < len(AVAILABLE_CITIES):
            row.append(
                InlineKeyboardButton(
                    AVAILABLE_CITIES[i + 1], callback_data=f"{prefix}:{AVAILABLE_CITIES[i + 1]}"
                )
            )
        rows.append(row)
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=back)])
    return InlineKeyboardMarkup(rows)


def after_deal_kb() -> InlineKeyboardMarkup:
    """Кнопки после успешной подачи заявки скаутом."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 Отправить ещё заявку", callback_data="after_deal:new")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="after_deal:menu")],
        ]
    )


# --- Раздел 4: меню скаута ---


def scout_main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            ["📝 Подать заявку"],
            ["💼 Мой кабинет"],
            ["📊 Моя статистика"],
            ["✏️ Мой профиль"],
            ["👥 Реферальная программа"],
            ["📚 Правила работы"],
            ["🔄 Сменить роль"],
        ],
        resize_keyboard=True,
    )


def offer_kb() -> InlineKeyboardMarkup:
    """Принятие публичной оферты — обязательно перед первым выводом."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Принимаю оферту", callback_data="offer:accept")],
            [InlineKeyboardButton("📄 Читать оферту", url="https://applehub.ru/offer")],
        ]
    )


def scout_meeting_kb(deal_id: int) -> InlineKeyboardMarkup:
    """Пинг скаута о том, состоялась ли встреча с продавцом."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Да, встреча состоялась", callback_data=f"scout_meeting_ok:{deal_id}")],
            [InlineKeyboardButton("❌ Встреча не состоялась", callback_data=f"scout_meeting_fail:{deal_id}")],
        ]
    )


BUYER_PLATFORM_RULES = (
    "📋 <b>Правила платформы AppleHub</b>\n\n"
    "1. <b>Что мы продаём</b>\n"
    "AppleHub — это сервис лидогенерации. Мы продаём информацию: контакт продавца и "
    "время договорённости о встрече. Платформа не является стороной в сделке купли-продажи "
    "телефона — сделка происходит напрямую между байером и продавцом.\n\n"
    "2. <b>Качество лидов</b>\n"
    "Администраторы проверяют объявления и могут снять их из ленты. Скаут несёт ответственность "
    "за достоверность информации в анкете. За фейковые лиды — предупреждение и потеря выплаты.\n\n"
    "3. <b>Связь и споры</b>\n"
    "За 17 минут с получения контакта напишите продавцу от имени скаута. Укажите, кто вас направил. "
    "Прикрепите скриншот с адресатом, именем скаута и временем. Скройте лишние данные. "
    "До подтверждения следующая покупка недоступна. Если написать невозможно, укажите причину и приложите подтверждение в споре. "
    "Оспорить можно недостоверные данные или нарушение договорённости до закрытия сделки. "
    "Отказ от покупки, опоздание или неудачный торг сами по себе не дают права на возврат. "
    "На ответ скаута отводится 24 часа. Решение принимает модератор.\n\n"
    "4. <b>Антифрод</b>\n"
    "Если за 30 дней было от 10 покупок и более половины перешли в спор, "
    "доступ к новым предложениям задерживается на 10 минут. Возвраты в вашу пользу исключаются из числа споров.\n\n"
    "5. <b>Персональные данные</b>\n"
    "Используя платформу, вы соглашаетесь на обработку ваших данных. "
    "Контакты продавцов хранятся только для целей исполнения услуги и "
    "не передаются третьим лицам.\n\n"
    "По всем вопросам — кнопка 🆘 Поддержка / Спор."
)


def payment_type_kb(prefix: str = "payment", back: str = "nav:back") -> InlineKeyboardMarkup:
    """Выбор типа выплат при регистрации скаута."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📅 Выплата 1 раз в месяц", callback_data=f"{prefix}:biweekly")],
            [
                InlineKeyboardButton(
                    "⚡️ Самозанятость — бонус до +50%", callback_data=f"{prefix}:self_employed"
                )
            ],
            [InlineKeyboardButton("⬅️ Назад", callback_data=back)],
        ]
    )


def scout_cabinet_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("💸 Запросить выплату", callback_data="payout:request")],
        ]
    )


def payout_confirm_kb(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Подтвердить", callback_data=f"payout:confirm:{key}")],
            [InlineKeyboardButton("❌ Отмена", callback_data=f"payout:cancel:{key}")],
        ]
    )


# --- Раздел 5: меню байера ---


def buyer_main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            ["📱 Лента предложений"],
            ["💳 Мой тариф / Баланс"],
            ["✏️ Мой профиль"],
            ["📋 История покупок"],
            ["📜 Правила платформы"],
            ["🆘 Поддержка / Спор"],
            ["🔄 Сменить роль"],
        ],
        resize_keyboard=True,
    )


def buyer_plans_kb(show_trial: bool, vip=False):
    rows = []
    for code in ("trial", "package", "pro", "vip", "vip_extra"):
        if (code == "trial" and not show_trial) or (code == "vip_extra" and not vip):
            continue
        p = BUYER_PLANS[code]
        label = {
            "trial": "Пробный · 1 раз",
            "package": "1 контакт / 90 дней",
            "vip_extra": "Доп. VIP · 1 / 90 дней",
        }.get(code, p["title"])
        rows.append([InlineKeyboardButton(f"{label} · {p['price']} ₽", callback_data=f"plan:{code}")])
    return InlineKeyboardMarkup(rows)


def open_contact_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔓 Условия покупки контакта", callback_data=f"buy:{deal_id}")],
        ]
    )


def swipe_kb(deal_id: int) -> InlineKeyboardMarkup:
    """Карточка в ленте: 👍 слева, 👎 справа."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("👍 Хочу купить", callback_data=f"swipe_buy:{deal_id}"),
                InlineKeyboardButton("👎 Дальше", callback_data=f"swipe_skip:{deal_id}"),
            ]
        ]
    )


def swipe_confirm_kb(deal_id: int) -> InlineKeyboardMarkup:
    """Подтверждение покупки — чтобы избежать случайного списания."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Принимаю условия · купить", callback_data=f"accept17:{deal_id}")],
            [
                InlineKeyboardButton(
                    "❌ Отмена — вернуться к карточке", callback_data=f"swipe_cancel:{deal_id}"
                )
            ],
        ]
    )


def swipe_next_kb() -> InlineKeyboardMarkup:
    """Кнопка продолжить после успешной покупки контакта в ленте."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("➡️ Следующее предложение", callback_data="swipe_continue"),
            ]
        ]
    )


def review_request_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Да, информация достоверна", callback_data=f"review_ok:{deal_id}")],
            [
                InlineKeyboardButton(
                    "❌ Возникла проблема с объявлением", callback_data=f"review_bad:{deal_id}"
                )
            ],
        ]
    )


def dispute_category_kb(deal_id: int) -> InlineKeyboardMarkup:
    """Выбор категории проблемы — обязателен для подачи спора."""
    categories = [
        ("📱 Дефект устройства", "defect"),
        ("🚫 Продавец не пришёл", "no_show"),
        ("💰 Цена изменилась", "price_change"),
        ("📵 Продавец не отвечает", "no_answer"),
        ("🤥 Фейковое объявление", "fake"),
        ("📋 Неверные данные", "incorrect"),
        ("📦 Телефон уже продан", "already_sold"),
    ]
    rows = [
        [InlineKeyboardButton(label, callback_data=f"dispute_cat:{deal_id}:{code}")]
        for label, code in categories
    ]
    return InlineKeyboardMarkup(rows)


# --- Раздел 6: модерация и арбитраж (админ-чат) ---


def admin_moderation_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Одобрить (В ленту)", callback_data=f"mod_approve:{deal_id}")],
            [InlineKeyboardButton("❌ Отклонить", callback_data=f"mod_reject:{deal_id}")],
            [InlineKeyboardButton("🗑 Отменить заявку", callback_data=f"ad:withdraw:{deal_id}")],
        ]
    )


def admin_dispute_kb(deal_id: int):
    buttons = [
        ("📂 Обе версии и файлы", "case:show"),
        ("💬 Запросить у перекупщика", "case:buyer"),
        ("💬 Запросить у скаута", "case:scout"),
        ("↩️ Возврат · нарушение скаута", "dispute_refund"),
        ("↩️ Возврат · причина у продавца", "case:seller"),
        ("✅ Лид верный · отказ в возврате", "dispute_reject"),
        ("⚠️ Подтвердить обман перекупщика…", "case:fraud"),
    ]
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=f"{key}:{deal_id}")] for label, key in buttons]
    )


def admin_payout_kb(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Перевод проверен", callback_data=f"payout_settle:{order_id}")],
            [InlineKeyboardButton("❌ Сверено, перевода нет", callback_data=f"payout_cancel:{order_id}")],
        ]
    )


def payment_claim_kb(plan_code: str) -> InlineKeyboardMarkup:
    """Кнопка байера «Я оплатил» — отправляет заявку на подтверждение админу."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Я оплатил", callback_data=f"paid:{plan_code}")],
        ]
    )


def admin_payment_kb(buyer_id: int, plan_code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Оплата пришла", callback_data=f"pay_ok:{buyer_id}:{plan_code}")],
            [InlineKeyboardButton("❌ Оплаты нет", callback_data=f"pay_no:{buyer_id}:{plan_code}")],
        ]
    )


def back_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([["⬅️ Назад"], ["🏠 Главное меню"]], resize_keyboard=True)


def profile_kb(is_scout: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("✏️ Изменить никнейм", callback_data="profile:nickname")]]
    if is_scout:
        rows.append([InlineKeyboardButton("💳 Изменить тип выплат", callback_data="profile:payment")])
    rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="nav:menu")])
    return InlineKeyboardMarkup(rows)


def admin_withdraw_kb(deal_id: int, confirm: bool = False) -> InlineKeyboardMarkup:
    if confirm:
        return InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ Подтвердить снятие", callback_data=f"ad:confirm:{deal_id}")],
                [InlineKeyboardButton("⬅️ Назад", callback_data=f"ad:view:{deal_id}")],
            ]
        )
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("❌ Отклонить с причиной", callback_data=f"mod_reject:{deal_id}")],
            [InlineKeyboardButton("🗑 Снять объявление", callback_data=f"ad:withdraw:{deal_id}")],
            [InlineKeyboardButton("📋 Все объявления", callback_data="ads:page:0")],
        ]
    )
