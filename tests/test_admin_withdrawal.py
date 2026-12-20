from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden

from database import crud
from database.models import DealStatus, User, UserRole
from handlers import admin, buyer
from tests.test_updates import context, draft, update


async def submitted(user):
    deal = await draft(user)
    return await crud.submit_deal(deal.id, user.id, "secret_seller")


@pytest.mark.asyncio
async def test_cancel_pending_request_keeps_history_but_stops_queue(database):
    scout, _ = database
    deal = await submitted(scout)
    await crud.withdraw_deal(deal.id, 555)
    saved = await crud.get_deal(deal.id)
    assert saved.status == DealStatus.REJECTED and "555" in saved.rejection_reason
    assert await crud.get_pending_moderation_notifications() == []
    assert (await crud.get_scout_statistics(scout.id))["total"] == 1


@pytest.mark.asyncio
async def test_withdrawn_feed_listing_cannot_be_bought_or_approved_again(database):
    scout, factory = database
    deal = await submitted(scout)
    await crud.approve_deal(deal.id)
    purchaser = await crud.create_user(200, "buyer", "Buyer")
    async with factory() as session:
        b = await session.get(User, purchaser.id)
        b.buyer_credits = 5
        await session.commit()
    await crud.withdraw_deal(deal.id, 555)
    assert await crud.get_feed_deal_ids() == []
    with pytest.raises(crud.DealUnavailable):
        await crud.buy_deal_contact(deal.id, purchaser.id)
    with pytest.raises(ValueError):
        await crud.approve_deal(deal.id)
    assert (await crud.get_user_by_id(purchaser.id)).buyer_credits == 5
    assert float((await crud.get_user_by_id(scout.id)).balance_hold) == 0


@pytest.mark.asyncio
async def test_bought_listing_cannot_be_cancelled_by_withdrawal(database):
    scout, factory = database
    deal = await submitted(scout)
    await crud.approve_deal(deal.id)
    b = await crud.create_user(200, "buyer", "Buyer")
    async with factory() as session:
        user = await session.get(User, b.id)
        user.role = UserRole.BUYER
        user.buyer_credits = 1
        await session.commit()
    await crud.buy_deal_contact(deal.id, b.id)
    with pytest.raises(ValueError, match="куплена"):
        await crud.withdraw_deal(deal.id, 555)
    assert (await crud.get_deal(deal.id)).status == DealStatus.SOLD
    with pytest.raises(crud.DealUnavailable):
        await crud.buy_deal_contact(deal.id, b.id)


@pytest.mark.asyncio
async def test_admin_withdraw_requires_confirmation_and_removes_channel_post(database, monkeypatch):
    scout, _ = database
    deal = await submitted(scout)
    await crud.approve_deal(deal.id)
    await crud.set_feed_message_id(deal.id, 777)
    monkeypatch.setattr(admin, "FEED_CHANNEL_ID", -100999)
    u, c = update(data=f"ad:withdraw:{deal.id}", chat_id=12345), context()
    c.bot.delete_message = AsyncMock()
    await admin.manage_ad(u, c)
    assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED
    u.callback_query.data = f"ad:confirm:{deal.id}"
    await admin.manage_ad(u, c)
    assert (await crud.get_deal(deal.id)).status == DealStatus.REJECTED
    c.bot.delete_message.assert_awaited_once_with(chat_id=-100999, message_id=777)


@pytest.mark.asyncio
async def test_failed_channel_removal_still_blocks_purchase_and_reports_it(database, monkeypatch):
    scout, _ = database
    deal = await submitted(scout)
    await crud.approve_deal(deal.id)
    await crud.set_feed_message_id(deal.id, 777)
    monkeypatch.setattr(admin, "FEED_CHANNEL_ID", -100999)
    u, c = update(data=f"ad:confirm:{deal.id}", chat_id=12345), context()
    c.bot.delete_message = AsyncMock(side_effect=Forbidden("no rights"))
    c.bot.edit_message_text = AsyncMock(side_effect=Forbidden("no rights"))
    await admin.manage_ad(u, c)
    assert (await crud.get_deal(deal.id)).status == DealStatus.REJECTED
    assert "вручную" in u.callback_query.edit_message_text.await_args.args[0]


@pytest.mark.asyncio
async def test_withdrawal_callbacks_in_other_chat_do_not_change_listing(database):
    scout, _ = database
    deal = await submitted(scout)
    u, c = update(data=f"ad:confirm:{deal.id}", chat_id=999), context()
    await admin.manage_ad(u, c)
    assert (await crud.get_deal(deal.id)).status == DealStatus.PENDING_MODERATION


@pytest.mark.asyncio
@pytest.mark.parametrize("handler,prefix", [(buyer.buy_contact, "buy"), (buyer.swipe_buy_confirm, "swipe_confirm")])
async def test_stale_buy_buttons_report_unavailable_without_charge(database, handler, prefix):
    scout, _ = database
    deal = await submitted(scout)
    await crud.withdraw_deal(deal.id, 555)
    u, c = update(data=f"{prefix}:{deal.id}"), context()
    await handler(u, c)
    assert "снято" in u.callback_query.answer.await_args.args[0]
    assert float((await crud.get_user_by_id(scout.id)).balance_available) == 500


@pytest.mark.asyncio
async def test_ads_management_is_available_in_admin_group_without_subscription(database, app_harness):
    scout, _ = database
    deal = await submitted(scout)
    h = app_harness
    h.unavailable = True
    await h.process(h.message("/ads", chat_id=12345, chat_type="supergroup"))
    assert "Управление объявлениями" in h.outgoing()[-1]["text"]
    await h.process(h.callback(f"ad:confirm:{deal.id}", chat_id=12345, chat_type="supergroup"))
    assert (await crud.get_deal(deal.id)).status == DealStatus.REJECTED
    assert not any(name == "getChatMember" for name, _ in h.calls)
