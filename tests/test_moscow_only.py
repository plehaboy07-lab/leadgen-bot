import pytest

from database import crud
from database.models import Deal, DealStatus, User, UserRole
from handlers import buyer, start
from keyboards import profile_kb
from tests.test_profile_and_repeated_deals import complete_questionnaire
from tests.test_updates import context, draft, update


@pytest.mark.asyncio
async def test_registration_skips_city_and_assigns_moscow(database, app_harness):
    scout, factory = database
    async with factory() as session:
        stored = await session.get(User, scout.id)
        stored.role = stored.city = stored.payment_type = None
        await session.commit()
    h = app_harness
    await h.process(h.message("/start"))
    await h.process(h.callback("role:scout"))
    assert "Выберите, как хотите получать оплату" in h.calls[-1][1].get("text", "")
    assert (await crud.get_user_by_id(scout.id)).city == "Москва"
    assert not any("В каком городе" in p.get("text", "") for _, p in h.calls)
    await h.process(h.callback("payment:biweekly"))
    await h.process(h.message("Скаут Москвы"))
    assert "Регистрация завершена" in h.outgoing()[-1]["text"]


@pytest.mark.asyncio
async def test_existing_foreign_profile_becomes_moscow_without_relabelling_old_listing(database, app_harness):
    scout, factory = database
    async with factory() as session:
        stored = await session.get(User, scout.id)
        stored.city = "Казань"  # Существующие данные предыдущей версии.
        stored.scout_nickname = "Скаут"
        old = Deal(scout_id=scout.id, status=DealStatus.IN_FEED, district="Казань, центр", submitted_at=crud.utcnow())
        session.add(old)
        await session.commit()
    h = app_harness
    await h.process(h.message("/start"))
    assert (await crud.get_user_by_id(scout.id)).city == "Москва"
    assert (await crud.get_deal(old.id)).district == "Казань, центр"
    assert old.id not in await crud.get_feed_deal_ids()
    await h.process(h.message("📝 Подать заявку"))
    new_id = await complete_questionnaire(h)
    assert (await crud.get_deal(new_id)).district.startswith("Москва,")


@pytest.mark.asyncio
async def test_profile_has_no_city_picker_and_old_city_button_cannot_change_city(database, app_harness):
    h = app_harness
    await h.process(h.message("/profile"))
    buttons = [b.callback_data for row in profile_kb(True).inline_keyboard for b in row]
    assert "profile:city" not in buttons
    await h.process(h.callback("profile:city"))
    await h.process(h.callback("profile_city:Казань"))
    assert (await crud.get_user_by_tg_id(100)).city == "Москва"
    with pytest.raises(ValueError, match="Москве"):
        await crud.set_city(1, "Казань")


@pytest.mark.asyncio
async def test_legacy_registration_city_callback_is_clamped_to_moscow(database):
    scout, _ = database
    u, c = update(data="city:Казань"), context()
    c.user_data["pending_role"] = "buyer"
    await start.city_chosen(u, c)
    assert (await crud.get_user_by_id(scout.id)).city == "Москва"


@pytest.mark.asyncio
async def test_feed_filters_legacy_other_city_and_unknown_city_without_deleting_history(database):
    scout, factory = database
    async with factory() as session:
        rows = [Deal(scout_id=scout.id, status=DealStatus.IN_FEED, submitted_at=crud.utcnow(), district=area)
                for area in ("Москва, Арбат", "Казань, центр", "м. Южная")]
        session.add_all(rows)
        await session.commit()
    assert await crud.get_feed_deal_ids() == [rows[0].id]
    assert (await crud.get_deal(rows[1].id)).district == "Казань, центр"
    assert (await crud.get_deal(rows[2].id)).district == "м. Южная"


@pytest.mark.asyncio
async def test_cached_non_moscow_card_is_skipped(database):
    scout, factory = database
    async with factory() as session:
        other = Deal(scout_id=scout.id, status=DealStatus.IN_FEED, district="Казань, центр", submitted_at=crud.utcnow())
        city = Deal(scout_id=scout.id, status=DealStatus.IN_FEED, district="Москва, Арбат", submitted_at=crud.utcnow())
        session.add_all([other, city])
        await session.commit()
    c = context()
    c.user_data[buyer.UD_FEED_QUEUE] = [other.id, city.id]
    c.user_data[buyer.UD_FEED_POS] = 0
    assert (await buyer._next_available_deal(c)).id == city.id


@pytest.mark.asyncio
async def test_non_moscow_cannot_be_approved_or_bought_using_old_buttons(database):
    scout, factory = database
    purchaser = await crud.create_user(200, "buyer", "Buyer")
    async with factory() as session:
        b = await session.get(User, purchaser.id)
        b.buyer_credits = 5
        pending = Deal(scout_id=scout.id, status=DealStatus.PENDING_MODERATION, district="Казань, центр", submitted_at=crud.utcnow())
        live = Deal(scout_id=scout.id, status=DealStatus.IN_FEED, district="Казань, центр", submitted_at=crud.utcnow())
        session.add_all([pending, live])
        await session.commit()
    with pytest.raises(ValueError, match="Москвы"):
        await crud.approve_deal(pending.id)
    with pytest.raises(crud.DealUnavailable, match="Москвы"):
        await crud.buy_deal_contact(live.id, purchaser.id)
    assert (await crud.get_user_by_id(purchaser.id)).buyer_credits == 5


@pytest.mark.asyncio
async def test_submitted_deal_uses_moscow_even_if_old_profile_still_has_other_city(database):
    scout, factory = database
    async with factory() as session:
        stored = await session.get(User, scout.id)
        stored.city = "Казань"
        await session.commit()
    deal = await draft(scout)
    saved = await crud.submit_deal(deal.id, scout.id, "seller")
    assert saved.district == "Москва, м. Южная"
    assert (await crud.get_user_by_id(scout.id)).city == "Москва"


@pytest.mark.asyncio
async def test_cancelling_old_purchase_confirmation_does_not_redisplay_other_city(database, app_harness):
    scout, factory = database
    async with factory() as session:
        deal = Deal(scout_id=scout.id, status=DealStatus.IN_FEED, model_name="Объявление Казани",
                    district="Казань, центр", submitted_at=crud.utcnow())
        session.add(deal)
        await session.commit()
    h = app_harness
    await h.process(h.callback(f"swipe_cancel:{deal.id}"))
    texts = "\n".join(p.get("text", "") for _, p in h.calls)
    assert "Объявление Казани" not in texts
    assert "Это все предложения" in texts
