import asyncio
import os
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from telegram import Update
from telegram.error import Forbidden

import jobs
from database import crud, db
from database.models import (
    BuyerPlanCode,
    Deal,
    PaymentType,
    PayoutRequest,
    Transaction,
    TransactionType,
    User,
    UserRole,
)
from database.models import DealStatus as D
from handlers import admin, buyer

pg_only = pytest.mark.skipif(
    not os.getenv("APPLEHUB_TEST_PG_PORT"), reason="requires PostgreSQL locks or DDL"
)


@pytest_asyncio.fixture(autouse=True)
async def actors(database):
    await change(database, 100, balance_available=0, scout_nickname="S")
    await crud.create_user(200, "b", "Buyer")
    await change(database, 200, role=UserRole.BUYER, city="Москва", buyer_credits=2)


async def ad(data, status=D.IN_FEED, **kw):
    owner, factory = data
    opts = dict(
        scout_id=owner.id,
        status=status,
        model_name="Phone",
        battery_percent=88,
        photo_file_ids='["img"]',
        price=25000,
        district="Москва, Арбат",
        meeting_time="Пятница 18:00, м. Арбат, точная встреча",
        seller_contact="private_contact",
        submitted_at=crud.utcnow(),
        scout_name_used="S",
    )
    opts.update(kw)
    async with factory() as s:
        row = Deal(**opts)
        s.add(row)
        await s.commit()
        return row


async def buy(data):
    b = await crud.get_user_by_tg_id(200)
    return await crud.buy_deal_contact((await ad(data)).id, b.id)


async def usr(tg=100):
    return await crud.get_user_by_tg_id(tg)


async def change(data, tg=200, **fields):
    async with data[1]() as s:
        user = await s.scalar(select(User).where(User.telegram_id == tg))
        for k, v in fields.items():
            setattr(user, k, v)
        await s.commit()
        return user


async def test_P01_auto_accept_then_delayed_response(database, app_harness):
    d = await buy(database)
    async with database[1]() as s:
        o = await s.get(Deal, d.id)
        o.sold_at = crud.utcnow() - timedelta(hours=50)
        o.review_requested = True
        await s.commit()
    await jobs.auto_accept_deals(NS(bot=app_harness.app.bot))
    assert (await usr()).balance_available == 175
    await app_harness.process(app_harness.callback(f"review_ok:{d.id}", user_id=200))
    assert (await usr()).balance_available == 175


async def test_P02_photo_dispute_admin_verdict(database, app_harness):
    d = await buy(database)
    h = app_harness
    await h.process(h.callback(f"review_bad:{d.id}", user_id=200))
    await h.process(h.callback(f"dispute_cat:{d.id}:no_show", user_id=200))
    await h.process(h.message("Не пришёл к метро",user_id=200))
    await h.process(h.photo(user_id=200))
    api, body = h.calls[-1]
    assert api == "sendPhoto"
    u = h.callback(f"dispute_refund:{d.id}", user_id=301, chat_id=12345, chat_type="supergroup").to_dict()
    m = u["callback_query"]["message"]
    m.pop("text")
    m.update(caption=body["caption"], photo=[dict(file_id="img", file_unique_id="p", height=400, width=300)])
    await h.app.process_update(Update.de_json(u, h.app.bot))
    assert (await crud.get_deal(d.id)).status == D.REFUNDED
    assert (await usr(200)).buyer_credits == 2
    assert not h.errors, str(h.errors)
    assert any(a == "editMessageCaption" for a, p in h.calls)


async def test_P03_refund_only_once(database):
    d = await buy(database)
    await crud.open_dispute(d.id, "обращение")
    await crud.resolve_dispute_refund_buyer(d.id)
    await crud.resolve_dispute_refund_buyer(d.id)
    assert ((await usr(200)).buyer_credits, (await usr()).warnings_count) == (2, 1)


async def test_P04_own_listing_not_sold(database):
    d = await ad(database)
    b = await change(database, 100, role=UserRole.BUYER, buyer_credits=1)
    try:
        await crud.buy_deal_contact(d.id, b.id)
    except crud.DealUnavailable:
        pass
    assert (await crud.get_deal(d.id)).status == D.IN_FEED


async def test_P05_fair_disputes(database):
    b = await usr(200)
    for i in range(10):
        await ad(
            database,
            D.REFUNDED if i < 6 else D.SUCCESS,
            sold_at=crud.utcnow(),
            buyer_id=b.id,
            dispute_reason="Подтверждена проблема" if i < 6 else None,
        )
    result = await crud.refresh_buyer_antifraud(b.id)
    assert not result[0], result


async def test_P06_delay_after_approval(database):
    d = await ad(database, D.PENDING_MODERATION, created_at=crud.utcnow() - timedelta(minutes=25))
    await crud.approve_deal(d.id)
    assert d.id not in await crud.get_feed_deal_ids(shadow_banned=True)


async def test_P07_same_delay_for_channel(database, app_harness):
    b = await change(database, is_shadow_banned=True)
    for i in range(10):
        await ad(database, D.DISPUTE, buyer_id=b.id, sold_at=crud.utcnow(), dispute_reason="reason")
    assert (await crud.refresh_buyer_antifraud(b.id))[0]
    d = await ad(database)
    assert d.id not in await crud.get_feed_deal_ids(shadow_banned=True)
    h = app_harness
    await h.process(h.callback(f"buy:{d.id}", user_id=200, chat_id=-100000001, chat_type="channel"))
    assert (await crud.get_deal(d.id)).status == D.IN_FEED


async def test_P08_no_VIP_credit_minted(database):
    await change(database, buyer_credits=0, subscription_until=crud.utcnow() + timedelta(days=5))
    d = await buy(database)
    await crud.open_dispute(d.id, "test")
    await crud.resolve_dispute_refund_buyer(d.id)
    assert (await usr(200)).buyer_credits == 0


async def test_P09_expired_package(database):
    await change(database, package_expires_at=crud.utcnow() - timedelta(hours=1))
    try:
        await buy(database)
    except crud.NotEnoughCredits:
        pass
    assert (await usr(200)).buyer_credits == 2


async def test_P10_extend_active_vip(database):
    until = crud.utcnow() + timedelta(days=15)
    b = await change(database, subscription_until=until)
    b = await crud.apply_buyer_plan(b.id, BuyerPlanCode.VIP)
    assert crud.as_utc(b.subscription_until) == until + timedelta(days=30)


async def test_P11_first_bonus(database):
    await change(database, 100, payment_type=PaymentType.SELF_EMPLOYED)
    d = await buy(database)
    await crud.mark_deal_success(d.id)
    assert (await usr()).balance_available == Decimal("183.75")


async def test_P12_cycle_prevention(database):
    a, b = await usr(), await usr(200)
    await crud.set_referrer(a.id, b.id)
    await crud.set_referrer(b.id, a.id)
    assert (await usr(200)).grandparent_id != b.id


async def test_P13_no_dispute_without_proof(database, app_harness):
    d = await buy(database)
    h = app_harness
    await h.process(h.callback(f"review_bad:{d.id}", user_id=200))
    await h.process(h.callback(f"dispute_cat:{d.id}:defect", user_id=200))
    await h.process(h.message("только текст без документа", user_id=200))
    assert (await crud.get_deal(d.id)).status != D.DISPUTE


async def test_P14_no_reopening_after_success(database):
    d = await buy(database)
    await crud.mark_deal_success(d.id)
    await crud.open_dispute(d.id, "late")
    assert (await crud.get_deal(d.id)).status == D.SUCCESS


async def test_P15_other_buyers_get_review_if_one_blocked(database):
    for i in range(2):
        b = await crud.create_user(301 + i, None, "buyer")
        await ad(database, D.SOLD, buyer_id=b.id, sold_at=crud.utcnow() - timedelta(hours=13))
    send = AsyncMock(side_effect=[Forbidden("blocked"), None])
    try:
        await jobs.send_review_requests(NS(bot=NS(send_message=send)))
    except Forbidden:
        pass
    assert send.await_count == 2


async def test_P16_bought_contact_remains_accessible(database, app_harness):
    d = await ad(database)
    h = app_harness
    await h.process(h.message("📱 Лента предложений", user_id=200))
    await h.process(h.callback(f"swipe_buy:{d.id}", user_id=200))
    await h.process(h.callback(f"accept17:{d.id}", user_id=200))
    assert any(
        "private_contact" in p.get("text", "")
        for a, p in h.calls
        if a == "sendMessage" and int(p["chat_id"]) == 200
    )
    await h.process(h.callback("swipe_continue", user_id=200))
    await h.process(h.message("📋 История покупок", user_id=200))
    visible = {}
    for i, (a, p) in enumerate(h.calls):
        if a == "editMessageText":
            visible[p["message_id"]] = p["text"]
        elif a == "sendMessage":
            visible["m" + str(i)] = p["text"]
        elif a == "deleteMessage":
            visible.pop(p["message_id"], None)
    assert any("private_contact" in s for s in visible.values())
    await h.process(h.callback(f"contact:{d.id}", user_id=200))
    assert (
        sum(
            "private_contact" in p.get("text", "")
            for a, p in h.calls
            if a == "sendMessage" and int(p["chat_id"]) == 200
        )
        == 2
    )
    assert (await usr(200)).buyer_credits == 1


async def test_P17_positive_price_and_real_contact_required(database, app_harness):
    h = app_harness
    for v in [
        "📝 Подать заявку",
        None,
        "Готово",
        "Phone",
        "90",
        "все ок",
        "Казань",
        "0",
        "Саша",
        "вчера",
        "-",
    ]:
        await h.process(h.message(v) if v else h.photo())
    assert (await crud.get_scout_statistics(database[0].id))["total"] == 0


async def test_P18_current_limits_of_shadow_ban(database):
    b = await usr(200)
    for i in range(9):
        await ad(database, D.DISPUTE if i < 5 else D.SUCCESS, sold_at=crud.utcnow(), buyer_id=b.id)
    assert (await crud.refresh_buyer_antifraud(b.id)) == (False, 9, 5)
    await ad(database, D.SUCCESS, sold_at=crud.utcnow(), buyer_id=b.id)
    assert (await crud.refresh_buyer_antifraud(b.id)) == (False, 10, 5)
    await ad(database, D.DISPUTE, sold_at=crud.utcnow(), buyer_id=b.id)
    assert (await crud.refresh_buyer_antifraud(b.id)) == (True, 11, 6)
    await ad(database, D.SUCCESS, sold_at=crud.utcnow() - timedelta(days=32), buyer_id=b.id)
    assert (await crud.refresh_buyer_antifraud(b.id)) == (True, 11, 6)


@pg_only
async def test_P19_parallel_purchase_only_once(database):
    b2 = await crud.create_user(300, None, "Buyer 2")
    await change(database, 300, buyer_credits=1, role=UserRole.BUYER)
    d = await ad(database)
    b1 = await usr(200)
    out = await asyncio.gather(*[crud.buy_deal_contact(d.id, b.id) for b in (b1, b2)], return_exceptions=True)
    assert (
        len([r for r in out if isinstance(r, Deal)]) == 1
        and len([r for r in out if isinstance(r, crud.DealUnavailable)]) == 1
    )
    assert (await usr()).balance_hold == 175


@pg_only
async def test_P20_pg_migrate_repeat(database):
    async with db.engine.begin() as c:
        await c.execute(
            text(
                "ALTER TABLE deals ALTER COLUMN meeting_time TYPE varchar(50), ALTER COLUMN rejection_reason TYPE varchar(64)"
            )
        )
        await c.execute(text("ALTER TABLE users DROP COLUMN scout_nickname"))
        await c.execute(text("ALTER TABLE deals DROP COLUMN submitted_at"))
    await db.init_db()
    await db.init_db()
    s = await usr()
    d = await ad(database, D.PENDING_MODERATION, meeting_time="А" * 2000)
    await crud.reject_deal(d.id, "Б" * 200)
    assert (await crud.get_deal(d.id)).rejection_reason == "Б" * 200 and s.id == database[0].id


async def test_P21_wrong_role_purchase(database):
    b = await change(database, role=UserRole.SCOUT)
    d = await ad(database)
    try:
        await crud.buy_deal_contact(d.id, b.id)
    except crud.DealUnavailable:
        pass
    assert (await crud.get_deal(d.id)).status == D.IN_FEED


async def test_P22_no_access_on_zero_credits(database):
    b = await change(database, buyer_credits=0)
    d = await ad(database)
    try:
        await crud.buy_deal_contact(d.id, b.id)
    except crud.NotEnoughCredits:
        pass
    assert (await crud.get_deal(d.id)).status == D.IN_FEED
    assert (await usr()).balance_hold == 0


async def test_P23_only_one_manual_processing_per_payment(database):
    b = await usr(200)
    for i in range(2):
        await crud.apply_buyer_plan(b.id, BuyerPlanCode.PACKAGE, "synthetic_order")
    assert (await usr(200)).buyer_credits == 3


async def test_P24_no_second_trial_through_menu(database, app_harness):
    h = app_harness
    for i in range(2):
        await h.process(h.callback("plan:trial", user_id=200))
    assert (await usr(200)).buyer_credits == 3 and (await usr(200)).used_trial


async def test_P25_contact_delivery_failure_recovery(database):
    d = await ad(database)
    query = NS(answer=AsyncMock(), data="buy:" + str(d.id))
    bot = NS(send_message=AsyncMock(side_effect=Forbidden("unavailable")))
    try:
        await buyer._purchase(NS(callback_query=query, effective_user=NS(id=200)), NS(bot=bot))
    except Forbidden:
        pass
    state = ((await usr(200)).buyer_credits, (await crud.get_deal(d.id)).status, (await usr()).balance_hold)
    assert state == (2, D.IN_FEED, 0), state


async def test_P26_open_dispute_skips_autoaccept(database):
    d = await ad(database, D.DISPUTE, buyer_id=(await usr(200)).id, sold_at=crud.utcnow() - timedelta(days=4))
    await jobs.auto_accept_deals(NS(bot=NS(send_message=AsyncMock())))
    assert (await crud.get_deal(d.id)).status == D.DISPUTE and (await usr()).balance_available == 0


async def test_P27_no_duplicate_listing_in_active_feed(database):
    ids = []
    for i in range(2):
        d = await crud.create_deal_draft(database[0].id)
        await crud.update_deal_field(
            d.id,
            model_name="Phone",
            battery_percent=88,
            photo_file_ids='["img"]',
            price=25000,
            district="Арбат",
            meeting_time="Пятница 18:00",
            scout_name_used="S",
        )
        await crud.submit_deal(d.id, d.scout_id, "https://example.com/seller")
        try:
            await crud.approve_deal(d.id)
        except crud.DuplicateListing:
            assert i == 1 and (await crud.get_deal(d.id)).status == D.PENDING_MODERATION
        ids.append(d.id)
    assert len(set(ids) & set(await crud.get_feed_deal_ids())) == 1


async def test_P28_meeting_feedback_delivered_or_saved(database, app_harness):
    d = await buy(database)
    h = app_harness
    await h.process(h.callback(f"scout_meeting_fail:{d.id}"))
    await h.process(h.message("Уточнение о встрече"))
    saved = await crud.get_deal(d.id)
    assert any(
        "Уточнение о встрече" in p.get("text", "") for p in h.outgoing()
    ) or "Уточнение о встрече" in str(saved.__dict__)


async def test_P29_monthly_reset_after_role_switch(database):
    await change(database, 100, role=UserRole.BUYER, monthly_deals=35)
    await crud.reset_monthly_deals()
    assert (await usr()).monthly_deals == 0


async def test_P30_autoaccept_without_prompt(database):
    d = await ad(
        database,
        D.SOLD,
        buyer_id=(await usr(200)).id,
        sold_at=crud.utcnow() - timedelta(hours=52),
        review_requested=False,
    )
    await change(database, 100, balance_hold=175)
    await jobs.auto_accept_deals(NS(bot=NS(send_message=AsyncMock())))
    assert (await crud.get_deal(d.id)).status == D.SOLD


async def test_P31_enforce_offer_before_withdrawal(database, app_harness):
    await change(database, 100, balance_available=100, offer_accepted=False)
    await app_harness.process(app_harness.callback("payout:request"))
    assert "оферту" in app_harness.outgoing()[-1]["text"]
    assert (await usr()).balance_available == 100


async def test_P32_manual_amount_fixed_at_request(database, monkeypatch):
    sc = await change(database, 100, balance_available=175)
    order = await crud.create_payout_request(sc.id, 175, sc.payment_type)
    await change(database, 100, balance_available=350)
    query = NS(
        answer=AsyncMock(),
        data="payout_done:" + str(sc.id),
        message=NS(text="Запрошено 175", chat_id=12345),
        edit_message_text=AsyncMock(),
    )
    await admin.payout_done(NS(callback_query=query), NS(bot=NS(send_message=AsyncMock())))
    assert (await usr()).balance_available == 350
    monkeypatch.setattr(admin, "PAYMENTS_TEST_MODE", False)
    query.data = f"payout_settle:{order.id}"
    for i in range(2):
        await admin.payout_done(NS(callback_query=query), NS(bot=NS(send_message=AsyncMock())))
    assert (await usr()).balance_available == 175


@pg_only
async def test_two_review_clicks_and_timer_make_only_one_payment(database):
    d = await buy(database)
    await crud.mark_review_requested(d.id)
    out = await asyncio.gather(
        crud.mark_deal_success(d.id, buyer_id=d.buyer_id),
        crud.mark_deal_success(d.id, buyer_id=d.buyer_id),
        crud.mark_deal_success(d.id, auto=True),
    )
    assert sum(x is not None for x in out) == 1
    assert (await usr()).balance_available == 175
    assert (await usr()).balance_hold == 0
    async with database[1]() as s:
        assert (
            await s.scalar(
                select(func.count(Transaction.id)).where(
                    Transaction.type == TransactionType.RELEASE, Transaction.deal_id == d.id
                )
            )
            == 1
        )


@pg_only
async def test_two_admin_decisions_cannot_both_win(database):
    d = await buy(database)
    await crud.open_dispute(d.id, "test")
    out = await asyncio.gather(
        crud.resolve_dispute_refund_buyer(d.id), crud.resolve_dispute_reject_buyer(d.id)
    )
    assert sum(x is not None for x in out) == 1
    merchant, client = await usr(), await usr(200)
    assert merchant.balance_hold == 0
    assert (merchant.balance_available, merchant.warnings_count, client.buyer_credits) in [
        (0, 1, 2),
        (175, 0, 1),
    ]


@pg_only
async def test_concurrent_plan_receipt(database):
    b = await usr(200)
    results = await asyncio.gather(
        *(crud.apply_buyer_plan(b.id, BuyerPlanCode.PACKAGE, "one_bill") for _ in range(3))
    )
    assert sum(x is not None for x in results) == 1
    assert (await usr(200)).buyer_credits == 3


@pg_only
async def test_concurrent_payout_request_and_confirm(database):
    sc = await change(database, 100, balance_available=175)
    results = await asyncio.gather(
        *(crud.create_payout_request(sc.id, 175, sc.payment_type) for _ in range(2)), return_exceptions=True
    )
    (order,) = [x for x in results if isinstance(x, PayoutRequest)]
    assert sum(isinstance(x, ValueError) for x in results) == 1
    await change(database, 100, balance_available=350)
    result = await asyncio.gather(*(crud.finish_payout(order.id) for _ in range(2)))
    assert sum(x is not None for x in result) == 1 and (await usr()).balance_available == 175


@pg_only
async def test_update_v42_live_tables_and_legacy_refund(database):
    d = await buy(database)
    await crud.open_dispute(d.id, "test")
    async with db.engine.begin() as conn:
        for column in (
            "approved_at",
            "review_requested_at",
            "spent_credit",
            "contact_pending",
            "proof_kind",
            "dispute_pending",
            "meeting_feedback",
            "meeting_pending",
        ):
            await conn.execute(text(f"ALTER TABLE deals DROP COLUMN {column}"))
        for table in ("plan_receipts", "payout_requests"):
            await conn.execute(text(f"DROP TABLE {table}"))
    await db.init_db()
    await db.init_db()
    assert (await crud.get_deal(d.id)).status == D.DISPUTE
    assert len(await crud.pending_notifications()) == 0
    assert await crud.resolve_dispute_refund_buyer(d.id)
    assert (await usr(200)).buyer_credits == 2


async def test_unauthorized_review_and_dispute_decision(database, app_harness):
    d = await buy(database)
    h = app_harness
    await h.process(h.callback(f"review_ok:{d.id}", user_id=100))
    assert (await crud.get_deal(d.id)).status == D.SOLD
    await crud.open_dispute(d.id, "test")
    await h.process(h.callback(f"dispute_refund:{d.id}", user_id=200))
    await h.process(h.callback(f"dispute_reject:{d.id}", user_id=100))
    assert (await crud.get_deal(d.id)).status == D.DISPUTE


async def test_timeout_keeps_owner_and_recovery_does_not_spend_twice(database, app_harness):
    from telegram.error import TimedOut

    d = await ad(database)
    query = NS(answer=AsyncMock(), data=f"buy:{d.id}")
    bot = NS(send_message=AsyncMock(side_effect=TimedOut()))
    await buyer._purchase(NS(callback_query=query, effective_user=NS(id=200)), NS(bot=bot))
    assert (await crud.get_deal(d.id)).contact_pending
    assert (await usr(200)).buyer_credits == 1
    assert not await crud.mark_deal_success(d.id)
    h = app_harness
    await h.process(h.callback(f"contact:{d.id}", user_id=100))
    assert not any("private_contact" in x.get("text", "") for x in h.outgoing())
    await h.process(h.callback(f"contact:{d.id}", user_id=200))
    assert not (await crud.get_deal(d.id)).contact_pending
    assert (await usr(200)).buyer_credits == 1
    assert await crud.open_dispute(d.id,"Не удалось написать",first_exception="Нет адресата",proof_file_id="img",buyer_id=(await usr(200)).id)
    assert await crud.resolve_dispute_refund_buyer(d.id)
    h.calls.clear()
    await h.process(h.callback(f"contact:{d.id}", user_id=200))
    assert not any("private_contact" in x.get("text", "") for x in h.outgoing())


async def test_document_dispute_and_explicit_redelivery(database, app_harness):
    h = app_harness
    d = await buy(database)
    deal = await crud.open_dispute(
        d.id, "test", proof_file_id="document001", proof_kind="document", buyer_id=d.buyer_id
    )
    bot = NS(send_message=AsyncMock(side_effect=Forbidden("no group")),send_document=AsyncMock(side_effect=Forbidden("no group")))
    assert not await buyer.notify_dispute(bot, deal)
    assert (await crud.get_deal(d.id)).dispute_pending
    h.unavailable = True
    for _ in range(2):
        await h.process(h.message(f"/issues dispute {d.id}", chat_id=12345, chat_type="supergroup"))
    assert sum(a == "sendDocument" for a, p in h.calls) == 1
    assert not (await crud.get_deal(d.id)).dispute_pending


async def test_stale_payout_key_does_not_submit_new_amount(database, app_harness):
    await change(database, 100, balance_available=175)
    h = app_harness
    await h.process(h.callback("payout:request"))
    await h.process(h.message("ТЕСТ"))
    first = h.app.user_data[100]["payout_key"]
    await h.process(h.message("⬅️ Назад"))
    await h.process(h.message("ТЕСТ"))
    second = h.app.user_data[100]["payout_key"]
    assert first != second
    await h.process(h.callback("payout:confirm:" + first))
    assert not any(int(x["chat_id"]) == 12345 for x in h.outgoing())
    await h.process(h.callback("payout:confirm:" + second))
    assert sum(int(x["chat_id"]) == 12345 for x in h.outgoing()) == 1
    assert (await usr()).balance_available == 175 and not (await usr()).payout_phone


async def test_recently_delivered_late_review_not_closed(database):
    d = await ad(database, D.SOLD, buyer_id=(await usr(200)).id, sold_at=crud.utcnow() - timedelta(days=3))
    await crud.mark_review_requested(d.id)
    assert not await crud.get_deals_for_auto_accept(48)


@pytest.mark.parametrize(
    "old,expected",
    [(0, "183.75"), (9, "183.75"), (10, "192.50"), (15, "210.00"), (20, "236.25"), (35, "262.50")],
)
async def test_exact_bonus_threshold(database, old, expected):
    await change(database, 100, monthly_deals=old, payment_type=PaymentType.SELF_EMPLOYED)
    d = await buy(database)
    await crud.mark_deal_success(d.id)
    assert (await usr()).balance_available == Decimal(expected)


async def test_new_package_does_not_revive_expired_credits(database):
    b = await change(database, buyer_credits=3, package_expires_at=crud.utcnow() - timedelta(hours=1))
    await crud.apply_buyer_plan(b.id, BuyerPlanCode.PACKAGE)
    await crud.expire_package(b.id)
    assert (await usr(200)).buyer_credits == 1


async def test_three_party_referral_loop_not_possible(database):
    a, b, c = await usr(), await usr(200), await crud.create_user(300, None, "C")
    assert await crud.set_referrer(a.id, b.id)
    assert await crud.set_referrer(b.id, c.id)
    assert not await crud.set_referrer(c.id, a.id)
    assert not (await usr(300)).referrer_id


async def test_bad_city_price_and_phone_rejected_independently(database, app_harness):
    from navigation import FLOW_STATE
    from states import DEAL_CONTACT, DEAL_DISTRICT, DEAL_PRICE

    h = app_harness
    for v in ["📝 Подать заявку", None, "Готово", "iPhone 14", "90", "все ок", "Казань"]:
        await h.process(h.message(v) if v else h.photo())
    assert h.app.user_data[100][FLOW_STATE] == DEAL_DISTRICT
    for v in ["Южная", "0"]:
        await h.process(h.message(v))
    assert h.app.user_data[100][FLOW_STATE] == DEAL_PRICE
    for v in ["10000", "Саша", "завтра 18:00", "-"]:
        await h.process(h.message(v))
    assert h.app.user_data[100][FLOW_STATE] == DEAL_CONTACT
    assert (await crud.get_scout_statistics(database[0].id))["total"] == 0
    await h.process(h.message("https://example.com/seller"))
    assert (await crud.get_scout_statistics(database[0].id))["total"] == 1
