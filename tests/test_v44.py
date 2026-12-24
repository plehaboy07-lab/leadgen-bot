from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import os

import pytest
from sqlalchemy import text
from telegram.error import TimedOut
import cases, config, publication
from database import crud, db
from database.models import BuyerPlanCode as P, DealStatus as S, Deal
from tests.test_core import actors, ad, usr, change
from tests.test_freeform_rejection import ask, reply
from tests.test_updates import draft


async def purchase(h, d):
    for action in ("swipe_buy", "accept17"):
        await h.process(h.callback(f"{action}:{d.id}", user_id=200))
    return await crud.get_deal(d.id)


async def proof(h, d, user=200):
    await h.process(h.callback(f"first:{d.id}", user_id=user))
    await h.process(h.photo(user_id=user))


async def dispute(h, d, exception=False):
    for action in [f"review_bad:{d.id}", f"dispute_cat:{d.id}:no_show"] + (
        [f"cannot:{d.id}"] if exception else []
    ):
        await h.process(h.callback(action, user_id=200))
    await h.process(h.message("Встреча не состоялась, адресат недоступен", user_id=200))
    await h.process(h.photo(user_id=200))
    return await crud.get_deal(d.id)


async def mod(h, action, uid=501):
    await h.process(h.callback(action, user_id=uid, chat_id=12345, chat_type="supergroup"))


async def test_auto_publish_and_both_mods(database, app_harness, monkeypatch):
    h = app_harness
    monkeypatch.setattr(config, "AUTO_PUBLISH", True)
    for i in range(2):
        for body in [
            "📝 Подать заявку",
            None,
            "Готово",
            f"iPhone {13 + i} Pro",
            "90",
            "Без дефектов",
            "м. Южная",
            "30000",
            "Саша",
            "12 января, 18:00 у метро",
            f"https://example.com/seller{i}",
        ]:
            await h.process(h.message(body) if body else h.photo())
    ids = await crud.get_feed_deal_ids()
    assert len(ids) == 2
    for i, did in enumerate(ids):
        d = await crud.get_deal(did)
        assert d.status == S.IN_FEED and d.admin_message_id
        p = await ask(h, database[1], did, 501 + i)
        assert p.published
        await reply(h, p, "Нет прав", 999)
        assert (await crud.get_deal(did)).status == S.IN_FEED
        await reply(h, p, "В описании ошибка", 502 - i)
        assert (await crud.get_deal(did)).decided_by == 502 - i
        await reply(h, p, "Другая причина", 501 + i)
        assert (await crud.get_deal(did)).rejection_reason == "В описании ошибка"
    assert not await crud.get_feed_deal_ids()
    assert (
        len([p for p in h.outgoing() if "В описании ошибка" in p["text"] and int(p["chat_id"]) == 100]) == 2
    )


async def test_no_old_or_forged_bypass_and_channel_confirmation(database, app_harness):
    h = app_harness
    d = await ad(database)
    await h.process(h.callback(f"accept17:{d.id}", user_id=200))
    assert (await usr(200)).buyer_credits == 2
    await h.process(h.callback(f"swipe_confirm:{d.id}", user_id=200))
    await h.process(h.callback(f"buy:{d.id}", user_id=200, chat_id=-100000001, chat_type="channel"))
    assert "17 минут" in h.outgoing()[-1]["text"]
    assert not any("private_contact" in p["text"] for p in h.outgoing())
    assert (await usr(200)).buyer_credits == 2
    await h.process(h.callback(f"accept17:{d.id}", user_id=200))
    d = await crud.get_deal(d.id)
    assert d.needs_proof and not d.contact_pending and d.status == S.SOLD
    assert (await usr(200)).buyer_credits == 1
    assert cases.deadline(d) - crud.as_utc(d.sold_at) == timedelta(minutes=17)
    assert any("Саша" in p["text"] or "скаута (S)" in p["text"] for p in h.outgoing())
    await h.process(h.callback(f"contact:{d.id}", user_id=200))
    assert (await crud.get_deal(d.id)).sold_at == d.sold_at
    assert not any("private_contact" in p["text"] and int(p["chat_id"]) != 200 for p in h.outgoing())


async def test_proof_gate_ownership_and_repeat(database, app_harness):
    h = app_harness
    d = await purchase(h, await ad(database))
    await proof(h, d, 100)
    assert not (await crud.get_deal(d.id)).first_file
    await h.process(h.callback(f"review_ok:{d.id}", user_id=200))
    assert (await crud.get_deal(d.id)).status == S.SOLD
    second = await ad(database)
    assert (await purchase(h, second)).status == S.IN_FEED
    await proof(h, d)
    file = (await crud.get_deal(d.id)).first_file
    assert file
    await proof(h, d)
    assert (await crud.get_deal(d.id)).first_file == file
    assert (await purchase(h, second)).status == S.SOLD


async def test_both_versions_extra_materials_and_single_refund(database, app_harness):
    h = app_harness
    d = await purchase(h, await ad(database))
    await proof(h, d)
    d = await dispute(h, d)
    assert d.status == S.DISPUTE and d.scout_due and (await usr()).balance_hold == 175
    assert timedelta(hours=23, minutes=59) < crud.as_utc(d.scout_due) - crud.utcnow() <= timedelta(hours=24)
    await h.process(h.callback(f"sold:{d.id}", user_id=200))
    await h.process(h.message("Я скаут", user_id=200))
    assert not (await crud.get_deal(d.id)).scout_result
    await h.process(h.callback(f"sold:{d.id}", user_id=100))
    await h.process(h.message("Продавец подтвердил", user_id=100))
    assert (await crud.get_deal(d.id)).scout_result == "sold"
    await mod(h, f"case:buyer:{d.id}")
    await h.process(h.callback(f"extra:{d.id}", user_id=200))
    await h.process(h.photo(user_id=200))
    await mod(h, f"case:show:{d.id}", 502)
    assert any("противоречие" in p["text"] for p in h.outgoing())
    assert sum(a == "sendPhoto" and int(p["chat_id"]) == 12345 for a, p in h.calls) >= 4
    await mod(h, f"case:seller:{d.id}", 999)
    assert (await crud.get_deal(d.id)).status == S.DISPUTE
    await mod(h, f"case:seller:{d.id}", 502)
    await mod(h, f"dispute_refund:{d.id}")
    assert (await usr(200)).buyer_credits == 2 and (await usr()).warnings_count == 0
    assert (await usr()).balance_hold == 0 and (await crud.get_deal(d.id)).decided_by == 502


async def test_exception_requires_image_no_auto_resolution(database, app_harness):
    h = app_harness
    d = await purchase(h, await ad(database))
    assert not await crud.open_dispute(d.id, "текст", buyer_id=d.buyer_id, proof_file_id="img")
    d = await dispute(h, d, True)
    assert d.status == S.DISPUTE and d.first_exception and d.dispute_proof_file_id
    async with db.get_session() as session:
        row = await session.get(Deal, d.id)
        row.scout_due = crud.utcnow() - timedelta(minutes=1)
        await session.commit()
    for _ in range(2):
        await cases.reminders(NS(bot=h.app.bot))
    assert sum("за 24 часа" in p["text"] for p in h.outgoing()) == 1
    assert (await crud.get_deal(d.id)).status == S.DISPUTE
    await mod(h, f"case:scout:{d.id}")
    await h.process(h.callback(f"extra:{d.id}", user_id=100))
    await h.process(h.message("Уточняю информацию", user_id=100))
    assert not (await crud.get_deal(d.id)).ask_scout


async def test_reminder_once_late_file_not_rejected(database, app_harness):
    h = app_harness
    d = await purchase(h, await ad(database))
    async with db.get_session() as session:
        row = await session.get(Deal, d.id)
        row.sold_at = crud.utcnow() - timedelta(minutes=22)
        await session.commit()
    for _ in range(2):
        await cases.reminders(NS(bot=h.app.bot))
    assert sum("нужно было" in p["text"] for p in h.outgoing()) == 1
    await proof(h, d)
    assert (await crud.get_deal(d.id)).first_file and not (await usr(200)).buyer_strikes


async def test_sanctions_are_explicit_and_idempotent(database, app_harness):
    h = app_harness
    u = await change(database, buyer_credits=10)
    for i in range(1, 4):
        d = await ad(database, S.DISPUTE, buyer_id=u.id, sold_at=crud.utcnow())
        await mod(h, f"case:fraud:{d.id}")
        assert ((await usr(200)).buyer_strikes or 0) == i - 1
        await mod(h, f"case:confirm:{d.id}", 502)
        await mod(h, f"case:confirm:{d.id}")
        user = await usr(200)
        assert user.buyer_strikes == i
        if i == 2:
            assert crud.active(user.suspended_until)
            with pytest.raises(crud.DealUnavailable):
                await crud.buy_deal_contact((await ad(database)).id, u.id)
    assert not user.buyer_blocked
    await mod(h, f"case:block:{d.id}")
    assert (await usr(200)).buyer_blocked
    await mod(h, f"case:unblock:{d.id}", 502)
    assert not crud.restricted(await usr(200))


@pytest.mark.parametrize("plan,amount,field", [(P.PRO, 20, "pro_left"), (P.VIP, 50, "vip_left")])
async def test_capped_plans_refund_and_extension(database, plan, amount, field):
    user = await change(database, buyer_credits=0)
    assert not await crud.apply_buyer_plan(user.id, P.VIP_EXTRA)
    first = await crud.apply_buyer_plan(user.id, plan, "order")
    assert getattr(first, field) == amount
    assert not await crud.apply_buyer_plan(user.id, plan, "order")
    d = await crud.buy_deal_contact((await ad(database)).id, user.id)
    assert getattr(await usr(200), field) == amount - 1
    await crud.open_dispute(d.id, "Ошибочные данные")
    await crud.resolve_dispute_refund_buyer(d.id)
    assert getattr(await usr(200), field) == amount
    next_plan = await crud.apply_buyer_plan(user.id, plan, "order2")
    assert getattr(next_plan, field) == amount * 2
    await change(database, **{field: 0})
    with pytest.raises(crud.NotEnoughCredits):
        await crud.buy_deal_contact((await ad(database)).id, user.id)
    if plan == P.VIP:
        extra = await crud.apply_buyer_plan(user.id, P.VIP_EXTRA)
        assert extra.buyer_credits == 1
        assert (await crud.buy_deal_contact((await ad(database)).id, user.id)).credit_source == "regular"


async def test_immediate_publish_duplicate_and_channel_pause(database, monkeypatch):
    scout, _ = database
    one = await crud.submit_deal((await draft(scout)).id, scout.id, "seller", publish=True)
    two = await crud.submit_deal((await draft(scout)).id, scout.id, "seller", publish=True)
    assert one.status == S.IN_FEED and two.status == S.PENDING_MODERATION
    bot = NS(send_message=AsyncMock(side_effect=TimedOut()))
    monkeypatch.setattr(publication, "FEED_CHANNEL_ID", -999)
    for _ in range(2):
        assert not await publication.publish(bot, one.id)
    assert bot.send_message.await_count == 1 and one.id in await crud.get_feed_deal_ids()
    bot.send_message = AsyncMock(return_value=NS(message_id=98))
    assert await publication.publish(bot, one.id, manual=True)
    assert await publication.publish(bot, one.id, manual=True)
    assert bot.send_message.await_count == 1


@pytest.mark.skipif(not os.getenv("APPLEHUB_TEST_PG_PORT"), reason="PostgreSQL enum")
async def test_old_vip_migration(database):
    u = await change(database, subscription_until=crud.utcnow() + timedelta(days=5))
    async with db.engine.begin() as conn:
        await conn.execute(text("ALTER TABLE users DROP COLUMN vip_left, DROP COLUMN legacy_until"))
        await conn.execute(text("ALTER TABLE moderation_rejection_prompts DROP COLUMN published"))
        await conn.execute(text("ALTER TYPE buyerplancode RENAME TO oldplan"))
        await conn.execute(text("CREATE TYPE buyerplancode AS ENUM ('TRIAL','PACKAGE','VIP')"))
        await conn.execute(
            text(
                "ALTER TABLE users ALTER COLUMN buyer_plan TYPE buyerplancode USING buyer_plan::text::buyerplancode"
            )
        )
    # Имитируем новый процесс после обновления с прежней версии PostgreSQL enum.
    await db.engine.dispose()
    await db.init_db()
    await db.init_db()
    assert crud.unlimited(await usr(200))
    assert await crud.apply_buyer_plan(u.id, P.PRO)
    assert (await crud.buy_deal_contact((await ad(database)).id, u.id)).credit_source == "legacy"


async def test_realistic_admin_id_and_disabled_anon(database, app_harness, monkeypatch):
    h = app_harness
    uid = 7_654_321_000
    monkeypatch.setattr(config, "ADMIN_USER_IDS", {uid, 501})
    d = await ad(database)
    p = await ask(h, database[1], d.id)
    await reply(h, p, "Не совпадает район", uid)
    assert (await crud.get_deal(d.id)).decided_by == uid


async def test_group_roles_without_ids(database, monkeypatch):
    from subscription import require_subscription
    from telegram.ext import ApplicationHandlerStop

    monkeypatch.setattr(config, "ADMIN_USER_IDS", set())
    for status in ("administrator", "creator", "member"):
        user = NS(id=405, is_bot=False)
        chat = NS(id=12345, type="supergroup")
        q = NS(data="case:show:9", answer=AsyncMock())
        ctx = NS(bot=NS(get_chat_member=AsyncMock(return_value=NS(status=status))))
        ev = NS(callback_query=q, effective_chat=chat, effective_user=user, message=None)
        if status == "member":
            with pytest.raises(ApplicationHandlerStop):
                await require_subscription(ev, ctx)
        else:
            await require_subscription(ev, ctx)
        ctx.bot.get_chat_member.assert_awaited_once_with(chat_id=12345, user_id=405)


async def test_undelivered_scout_invitation_does_not_start_clock(database):
    d = await ad(database, S.DISPUTE, buyer_id=(await usr(200)).id, sold_at=crud.utcnow())
    assert not await cases.invite(NS(send_message=AsyncMock(side_effect=TimedOut())), d)
    assert not (await crud.get_deal(d.id)).scout_due
    bot = NS(send_message=AsyncMock())
    assert await cases.invite(bot, d)
    assert not await cases.invite(bot, d)
    assert bot.send_message.await_count == 1


async def test_failed_delivery_restores_pro_not_regular(database):
    u = await crud.apply_buyer_plan((await usr(200)).id, P.PRO)
    d = await crud.buy_deal_contact((await ad(database)).id, u.id, pending_delivery=True)
    assert await crud.finish_contact_delivery(d.id, u.id, rejected=True)
    assert (await usr(200)).pro_left == 20 and (await usr(200)).buyer_credits == 2
    assert (await crud.get_deal(d.id)).status == S.IN_FEED


async def test_pro_vip_and_legacy_expiry(database):
    now = crud.utcnow()
    u = await change(database, subscription_until=now + timedelta(days=1))
    u = await crud.apply_buyer_plan(u.id, P.VIP)
    assert crud.unlimited(u) and u.vip_left == 50
    u = await change(database, legacy_until=now - timedelta(seconds=1))
    assert not crud.unlimited(u)
    await crud.apply_buyer_plan(u.id, P.PRO)
    d = await crud.buy_deal_contact((await ad(database)).id, u.id)
    assert d.credit_source == "pro"
    await change(database, pro_until=now - timedelta(seconds=1))
    d = await crud.buy_deal_contact((await ad(database)).id, u.id)
    assert d.credit_source == "vip" and (await usr(200)).vip_left == 49
