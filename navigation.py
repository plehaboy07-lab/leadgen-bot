"""Один пользователь — один активный диалог. Меню завершает прежний сценарий."""

import copy
import cases

from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ConversationHandler, MessageHandler, filters

from database import crud
from database.models import UserRole
from handlers import buyer, profile, scout, start
from keyboards import (
    back_menu_kb,
    buyer_main_menu_kb,
    city_choice_kb,
    payment_type_kb,
    role_choice_kb,
    scout_main_menu_kb,
)
from states import *

FLOW_STATE = "navigation_state"


async def clear_flow(context):
    await scout._cancel_current_deal(context)
    scout.clear_payout(context)
    for key in (
        FLOW_STATE,
        UD_DISPUTE_DEAL_ID,
        "dispute_category",
        "case_upload",
        "dispute_note",
        "cannot",
        "last_photo_group",
        "meeting_deal_id",
    ):
        context.user_data.pop(key, None)


async def _answer(update):
    if update.callback_query:
        try:
            await update.callback_query.answer()
        except TelegramError:
            pass


async def main_menu(update, context):
    await _answer(update)
    await clear_flow(context)
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if user and user.role == UserRole.SCOUT:
        markup, text = scout_main_menu_kb(), "Главное меню скаута:"
    elif user and user.role == UserRole.BUYER:
        markup, text = buyer_main_menu_kb(), "Главное меню перекупщика:"
    else:
        return await start.start(update, context)
    await update.effective_message.reply_text(text, reply_markup=markup)
    return ConversationHandler.END


async def start_entry(update, context):
    await clear_flow(context)
    deferred = context.user_data.pop("subscription_deferred_start_args", [])
    if not context.args:
        context.args = deferred
    return await start.start(update, context)


async def choose_role(update, context):
    await _answer(update)
    await clear_flow(context)
    await update.effective_message.reply_text("Выберите вашу роль:", reply_markup=role_choice_kb())
    return ROLE_SELECT


async def back(update, context):
    await _answer(update)
    state = context.user_data.get(FLOW_STATE)
    if state in {PROFILE_NICKNAME, PROFILE_CITY, PROFILE_PAYMENT}:
        return await profile.show_profile(update, context)
    if state == SCOUT_REG_NICKNAME:
        await update.effective_message.reply_text("Выберите тип выплат:", reply_markup=payment_type_kb())
        return PAYMENT_TYPE_SELECT
    if state == PAYMENT_TYPE_SELECT:
        return await choose_role(update, context)
    if state == CITY_SELECT:
        return await choose_role(update, context)
    prompts = {
        DEAL_MODEL: (DEAL_PHOTOS, "Добавьте фото или напишите «Готово». Уже отправленные фото сохранены."),
        DEAL_BATTERY: (DEAL_MODEL, "Укажите точную модель и память."),
        DEAL_DEFECTS: (DEAL_BATTERY, "Укажите состояние аккумулятора в % (0–100)."),
        DEAL_DISTRICT: (DEAL_DEFECTS, "Опишите дефекты и комплектность (до 200 символов)."),
        DEAL_PRICE: (DEAL_DISTRICT, "Укажите метро / район Москвы для встречи."),
        DEAL_SCOUT_NAME: (DEAL_PRICE, "Итоговая цена в рублях:"),
        DEAL_MEETING_TIME: (DEAL_SCOUT_NAME, "Как вы представились продавцу?"),
        DEAL_CONTACT: (DEAL_MEETING_TIME, "Дата, время, место (до 2000 символов)."),
    }
    if state in prompts:
        previous, text = prompts[state]
        await update.effective_message.reply_text(text, reply_markup=back_menu_kb())
        return previous
    if state == PAYOUT_CONFIRM:
        for key in (
            "payout_details",
            "payout_gross",
            "payout_net",
            "payout_tax",
            "payout_key",
            "payout_type",
        ):
            context.user_data.pop(key, None)
        await update.effective_message.reply_text(
            "Укажите актуальный номер для выплаты:", reply_markup=back_menu_kb()
        )
        return PAYOUT_DETAILS
    return await main_menu(update, context)


MENU_ACTIONS = {
    "💼 Мой кабинет": scout.scout_cabinet,
    "📚 Правила работы": scout.rules,
    "👥 Реферальная программа": scout.referral_program,
    "📱 Лента предложений": buyer.feed_start,
    "💳 Мой тариф / Баланс": buyer.my_plan,
    "📋 История покупок": buyer.purchase_history,
    "📜 Правила платформы": buyer.platform_rules,
    "🆘 Поддержка / Спор": buyer.support_dispute_entry,
}


async def menu_action(update, context):
    user = await crud.get_user_by_tg_id(update.effective_user.id)
    if not user or not user.role:
        return await start_entry(update, context)
    await main_menu(update, context)
    await MENU_ACTIONS[update.message.text](update, context)
    return ConversationHandler.END


def track(callback, interrupt=False):
    async def wrapped(update, context):
        if interrupt:
            await clear_flow(context)
        state = await callback(update, context)
        if state == ConversationHandler.END:
            context.user_data.pop(FLOW_STATE, None)
        elif state is not None:
            context.user_data[FLOW_STATE] = state
        return state

    return wrapped


def clone(handler, interrupt=False):
    cloned = copy.copy(handler)
    cloned.callback = track(handler.callback, interrupt)
    return cloned


def build_user_conversation():
    # Сохраняем обработчики анкеты/выплаты, объединяя их состояния в один FSM.
    states = {}
    for original in (
        start.registration_conversation,
        scout.deal_conversation,
        scout.payout_conversation,
        buyer.dispute_conversation,
        cases.conversation,
    ):
        for state, handlers in original.states.items():
            if state in states:
                raise RuntimeError("Пересекаются состояния диалогов")
            states[state] = [clone(handler) for handler in handlers]
    states[ROLE_SELECT] = [CallbackQueryHandler(track(start.role_chosen), pattern=r"^role:")]
    states.update(
        {
            MEETING_NOTE: [MessageHandler(scout.INPUT_TEXT, track(scout.meeting_note))],
            PROFILE_MENU: [
                CallbackQueryHandler(track(profile.edit_field), pattern=r"^profile:(nickname|city|payment)$")
            ],
            PROFILE_NICKNAME: [MessageHandler(scout.INPUT_TEXT, track(profile.save_nickname))],
            PROFILE_CITY: [CallbackQueryHandler(track(profile.save_city), pattern=r"^profile_city:")],
            PROFILE_PAYMENT: [
                CallbackQueryHandler(track(profile.save_payment), pattern=r"^profile_payment:")
            ],
        }
    )
    entry = [
        CallbackQueryHandler(track(scout.scout_meeting_fail, True), pattern=r"^scout_meeting_fail:\d+$"),
        CommandHandler("start", track(start_entry)),
        CommandHandler("menu", track(main_menu)),
        CommandHandler("cancel", track(main_menu)),
        CommandHandler("back", track(back)),
        MessageHandler(filters.Regex(r"^🏠 Главное меню$"), track(main_menu)),
        MessageHandler(filters.Regex(r"^⬅️ Назад$"), track(back)),
        CallbackQueryHandler(track(main_menu), pattern=r"^(nav:menu|after_deal:menu)$"),
        CallbackQueryHandler(track(back), pattern=r"^nav:back$"),
        MessageHandler(filters.Regex(r"^🔄 Сменить роль$"), track(choose_role)),
        MessageHandler(filters.Regex(r"^✏️ Мой профиль$"), track(profile.show_profile, True)),
        CommandHandler("profile", track(profile.show_profile, True)),
        CallbackQueryHandler(track(profile.show_profile, True), pattern=r"^profile:menu$"),
        CallbackQueryHandler(track(profile.edit_field, True), pattern=r"^profile:(nickname|city|payment)$"),
        CallbackQueryHandler(track(scout.deal_start, True), pattern=r"^after_deal:new$"),
        MessageHandler(filters.Regex("^(" + "|".join(MENU_ACTIONS) + ")$"), track(menu_action)),
    ]
    entry += [
        clone(handler, True)
        for original in (
            start.registration_conversation,
            scout.deal_conversation,
            scout.payout_conversation,
            buyer.dispute_conversation,
            cases.conversation,
        )
        for handler in original.entry_points
    ]
    return ConversationHandler(
        entry_points=entry,
        states=states,
        fallbacks=[],
        allow_reentry=True,
        name="user_conversation_v4",
        persistent=False,
    )
