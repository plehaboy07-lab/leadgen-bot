"""Новые сценарии через настоящий диспетчер: повторные анкеты, профиль и Назад."""
import pytest
from sqlalchemy import select

from database import crud
from database.models import Deal, PaymentType, User, UserRole
from states import UD_DEAL_ID


async def complete_questionnaire(h, model="iPhone 13"):
    deal_id = h.app.user_data[100][UD_DEAL_ID]
    await h.process(h.photo())
    for text in ("Готово", model, "90", "Без дефектов", "Южная", "30000", "Саша", "Завтра 18:00, выход 7", "https://example.com/seller"):
        await h.process(h.message(text))
    return deal_id


@pytest.mark.asyncio
async def test_three_different_submissions_from_menu_and_inline_button(database, app_harness):
    scout, factory = database
    h = app_harness
    await h.process(h.message("📝 Подать заявку"))
    first = await complete_questionnaire(h, "iPhone 13")
    await h.process(h.callback("after_deal:new"))
    second = await complete_questionnaire(h, "iPhone 14")
    await h.process(h.callback("after_deal:menu"))
    await h.process(h.message("📝 Подать заявку"))
    third = await complete_questionnaire(h, "iPhone 15")
    assert len({first, second, third}) == 3
    async with factory() as session:
        deals = list((await session.execute(select(Deal).where(Deal.scout_id == scout.id))).scalars())
    assert len(deals) == 3 and all(d.submitted_at and d.admin_message_id for d in deals)
    assert [d.model_name for d in deals] == ["iPhone 13", "iPhone 14", "iPhone 15"]
    assert (await crud.get_scout_statistics(scout.id))["total"] == 3
    assert UD_DEAL_ID not in h.app.user_data[100]


@pytest.mark.asyncio
async def test_back_edits_previous_answer_without_new_draft(database, app_harness):
    h = app_harness
    await h.process(h.message("📝 Подать заявку"))
    deal_id = h.app.user_data[100][UD_DEAL_ID]
    await h.process(h.photo())
    await h.process(h.message("Готово"))
    await h.process(h.message("iPhone 13"))  # следующий вопрос — аккумулятор
    await h.process(h.message("⬅️ Назад"))
    await h.process(h.message("iPhone 14"))
    assert h.app.user_data[100][UD_DEAL_ID] == deal_id
    assert (await crud.get_deal(deal_id)).model_name == "iPhone 14"
    await h.process(h.message("95"))
    assert (await crud.get_deal(deal_id)).battery_percent == 95


@pytest.mark.asyncio
async def test_start_closes_old_questionnaire_and_next_submission_works(database, app_harness):
    scout, _ = database
    await crud.set_scout_nickname(scout.id, "Скаут")
    h = app_harness
    await h.process(h.message("📝 Подать заявку"))
    old = h.app.user_data[100][UD_DEAL_ID]
    await h.process(h.message("/start"))
    assert await crud.get_deal(old) is None
    assert "Главное меню скаута" in h.outgoing()[-1]["text"]
    await h.process(h.message("📝 Подать заявку"))
    new = await complete_questionnaire(h)
    assert (await crud.get_deal(new)).submitted_at is not None


@pytest.mark.asyncio
async def test_profile_can_reverse_payment_edit_name_but_keeps_moscow(database, app_harness):
    scout, _ = database
    await crud.set_payment_type(scout.id, PaymentType.SELF_EMPLOYED)
    h = app_harness
    await h.process(h.message("✏️ Мой профиль"))
    await h.process(h.callback("profile:payment"))
    await h.process(h.callback("profile_payment:biweekly"))
    await h.process(h.callback("profile:nickname"))
    await h.process(h.message("Новое имя"))
    await h.process(h.callback("profile:city"))
    await h.process(h.callback("profile_city:Казань"))
    saved = await crud.get_user_by_id(scout.id)
    assert saved.payment_type == PaymentType.BIWEEKLY
    assert saved.scout_nickname == "Новое имя" and saved.city == "Москва"
    assert float(saved.balance_available) == 500 and saved.payout_phone is None
    assert all("пришли" not in p["text"].lower() for p in h.outgoing())
    await h.process(h.callback("nav:menu"))
    assert "Главное меню скаута" in h.outgoing()[-1]["text"]


@pytest.mark.asyncio
async def test_profile_back_does_not_save_unentered_name_and_start_is_menu(database, app_harness):
    scout, _ = database
    await crud.set_scout_nickname(scout.id, "Старое имя")
    h = app_harness
    await h.process(h.message("/profile"))
    await h.process(h.callback("profile:nickname"))
    await h.process(h.message("⬅️ Назад"))
    assert "Мой профиль" in h.outgoing()[-1]["text"]
    await h.process(h.message("/start"))
    assert "Главное меню скаута" in h.outgoing()[-1]["text"]
    assert (await crud.get_user_by_id(scout.id)).scout_nickname == "Старое имя"


@pytest.mark.asyncio
async def test_profile_switch_abandons_payout_and_old_confirmation_cannot_submit(database, app_harness):
    h = app_harness
    await h.process(h.callback("payout:request"))
    await h.process(h.message("89991234567"))
    assert "payout_details" in h.app.user_data[100]
    await h.process(h.message("/profile"))
    assert "payout_details" not in h.app.user_data[100]
    before = len(h.calls)
    await h.process(h.callback("payout:confirm"))
    assert not any(name == "sendMessage" and int(p["chat_id"]) == 12345 for name, p in h.calls[before:])


@pytest.mark.asyncio
async def test_registration_can_go_back_and_select_other_payment_type(database, app_harness):
    scout, factory = database
    async with factory() as session:
        saved = await session.get(User, scout.id)
        saved.role = saved.city = saved.payment_type = None
        await session.commit()
    h = app_harness
    await h.process(h.message("/start"))
    await h.process(h.callback("role:scout"))
    await h.process(h.callback("city:Москва"))
    await h.process(h.callback("payment:self_employed"))
    await h.process(h.message("⬅️ Назад"))
    await h.process(h.callback("payment:biweekly"))
    await h.process(h.message("Скаут"))
    saved = await crud.get_user_by_id(scout.id)
    assert saved.payment_type == PaymentType.BIWEEKLY and saved.scout_nickname == "Скаут"
    assert "Регистрация завершена" in h.outgoing()[-1]["text"]
    assert not any("ИНН" in p["text"] for p in h.outgoing())


@pytest.mark.asyncio
async def test_switching_role_clears_profile_input(database, app_harness):
    h = app_harness
    await h.process(h.message("/profile"))
    await h.process(h.callback("profile:nickname"))
    await h.process(h.message("🔄 Сменить роль"))
    await h.process(h.callback("role:buyer"))
    assert (await crud.get_user_by_tg_id(100)).role == UserRole.BUYER
    await h.process(h.message("📱 Лента предложений"))
    assert (await crud.get_user_by_tg_id(100)).scout_nickname is None


@pytest.mark.asyncio
async def test_old_buyer_city_buttons_keep_moscow_and_buyer_role(database, app_harness):
    scout, _ = database
    await crud.set_role(scout.id, UserRole.BUYER)
    h = app_harness
    await h.process(h.message("/profile"))
    await h.process(h.callback("profile:city"))
    await h.process(h.callback("profile_city:Казань"))
    await h.process(h.message("🏠 Главное меню"))
    assert (await crud.get_user_by_id(scout.id)).role == UserRole.BUYER
    assert "Главное меню перекупщика" in h.outgoing()[-1]["text"]


@pytest.mark.asyncio
async def test_back_from_payout_confirmation_requires_new_details(database, app_harness):
    h = app_harness
    await h.process(h.callback("payout:request"))
    await h.process(h.message("89991234567"))
    await h.process(h.message("⬅️ Назад"))
    assert "payout_details" not in h.app.user_data[100]
    before = len(h.calls)
    await h.process(h.callback("payout:confirm"))
    assert not any(name == "sendMessage" and int(p["chat_id"]) == 12345 for name, p in h.calls[before:])
    await h.process(h.message("89997654321"))
    await h.process(h.callback("payout:confirm:" + h.app.user_data[100]["payout_key"]))
    admin_text = "\n".join(p.get("text", "") for name, p in h.calls
                            if name == "sendMessage" and int(p["chat_id"]) == 12345)
    assert "ТЕСТОВАЯ" in admin_text and "89997654321" not in admin_text and "89991234567" not in admin_text


@pytest.mark.asyncio
async def test_oversized_model_is_explained_and_corrected_in_same_questionnaire(database, app_harness):
    h = app_harness
    await h.process(h.message("📝 Подать заявку"))
    deal_id = h.app.user_data[100][UD_DEAL_ID]
    await h.process(h.photo())
    await h.process(h.message("Готово"))
    await h.process(h.message("я" * 129))
    assert "128" in h.outgoing()[-1]["text"]
    assert (await crud.get_deal(deal_id)).model_name is None
    await h.process(h.message("iPhone 15"))
    assert (await crud.get_deal(deal_id)).model_name == "iPhone 15"


@pytest.mark.asyncio
async def test_start_after_subscription_recovery_really_closes_previous_input(database, app_harness):
    from subscription import CHECK_SUBSCRIPTION
    scout, _ = database
    await crud.set_scout_nickname(scout.id, "Скаут")
    h = app_harness
    await h.process(h.message("📝 Подать заявку"))
    old = h.app.user_data[100][UD_DEAL_ID]
    h.status = "left"
    await h.process(h.message("/start"))
    h.status = "member"
    await h.process(h.callback(CHECK_SUBSCRIPTION))
    assert "Отправьте /start" in h.outgoing()[-1]["text"]
    await h.process(h.message("/start"))
    assert await crud.get_deal(old) is None
    assert "Главное меню скаута" in h.outgoing()[-1]["text"]
