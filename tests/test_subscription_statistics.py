"""Доступ и статистика: настоящий диспетчер PTB + SQLAlchemy, Telegram без сети."""
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from telegram import Update
from telegram.request import HTTPXRequest

from database import crud
from database.models import Deal, DealStatus, User, UserRole
from states import UD_DEAL_ID
from subscription import CHECK_SUBSCRIPTION, is_subscribed


@pytest_asyncio.fixture
async def app_harness(database, monkeypatch):
    class Harness:
        status = "member"
        unavailable = False
        malformed_response = False
        calls = None
        errors = None

        def message(self, text, user_id=100, chat_id=None, chat_type="private", reply_to_id=None):
            self.counter += 1
            msg = {"message_id": self.counter, "date": 1700000000,
                   "from": {"id": user_id, "first_name": "User", "is_bot": False},
                   "chat": {"id": chat_id if chat_id is not None else user_id, "type": chat_type}, "text": text}
            if text.startswith("/"):
                msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
            if reply_to_id is not None:
                msg["reply_to_message"] = {"message_id": reply_to_id, "date": 1700000000,
                    "from": self.bot_user, "chat": msg["chat"], "text": "Запрос причины"}
            return Update.de_json({"update_id": self.counter, "message": msg}, self.app.bot)

        def callback(self, data, user_id=100, chat_id=None, chat_type="private"):
            self.counter += 1
            return Update.de_json({"update_id": self.counter, "callback_query": {
                "id": f"q{self.counter}", "from": {"id": user_id, "first_name": "User", "is_bot": False},
                "chat_instance": "test", "data": data,
                "message": {"message_id": 999, "date": 1700000000, "from": self.bot_user,
                            "chat": {"id": chat_id if chat_id is not None else user_id, "type": chat_type},
                            "text": "Действие"},
            }}, self.app.bot)

        def photo(self, user_id=100):
            self.counter += 1
            return Update.de_json({"update_id": self.counter, "message": {
                "message_id": self.counter, "date": 1700000000,
                "from": {"id": user_id, "first_name": "User", "is_bot": False},
                "chat": {"id": user_id, "type": "private"},
                "photo": [{"file_id": f"photo_{self.counter}", "file_unique_id": str(self.counter), "width": 800, "height": 600}],
            }}, self.app.bot)

        async def process(self, update):
            await self.app.process_update(update)
            assert not self.errors

        def outgoing(self):
            return [params for name, params in self.calls if name == "sendMessage"]

    h = Harness()
    h.calls, h.errors, h.counter = [], [], 0
    h.bot_user = {"id": 123456789, "is_bot": True, "first_name": "Bot", "username": "test_bot"}

    async def request(self, url, method, request_data=None, **kwargs):
        api = url.rsplit("/", 1)[-1]
        p = request_data.json_parameters if request_data else {}
        h.calls.append((api, p))
        if api == "getMe":
            result = h.bot_user
        elif api == "getChatMember":
            if h.malformed_response:
                raise ValueError("Unexpected response format")
            if h.unavailable:
                return 400, json.dumps({"ok": False, "error_code": 400, "description": "Bad Request: Chat not found"}).encode()
            result = {"status": h.status, "user": {"id": int(p["user_id"]), "is_bot": False, "first_name": "User"}}
        elif api in {"answerCallbackQuery", "editMessageReplyMarkup", "deleteMessage"}:
            result = True
        elif api in {"sendMessage", "editMessageText", "sendPhoto", "sendDocument", "editMessageCaption"}:
            result = {"message_id": 2000 + len(h.calls), "date": 1700000000, "from": h.bot_user,
                      "chat": {"id": int(p["chat_id"]), "type": "private"}, "text": p.get("text", "")}
        else:
            raise AssertionError(f"Unexpected Telegram call: {api}")
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", request)
    import main
    h.app = main.build_application()

    async def capture(update, context):
        h.errors.append(context.error)

    h.app.add_error_handler(capture)
    await h.app.initialize()
    yield h
    # Глобальные ConversationHandler в проекте используются между тестами повторно.
    for group in h.app.handlers.values():
        for handler in group:
            if hasattr(handler, "_conversations"):
                handler._conversations.clear()
    await h.app.shutdown()


@pytest.mark.parametrize("status,is_member,allowed", [
    ("creator", False, True), ("administrator", False, True), ("member", False, True),
    ("restricted", True, True), ("restricted", False, False),
    ("left", False, False), ("kicked", False, False),
])
def test_member_statuses(status, is_member, allowed):
    assert is_subscribed(SimpleNamespace(status=status, is_member=is_member)) is allowed


@pytest.mark.asyncio
async def test_start_subscription_recheck_preserves_referral(database, app_harness):
    scout, _ = database
    ref = await crud.ensure_referral_code(scout.id)
    h = app_harness
    h.status = "left"
    await h.process(h.message(f"/start ref_{ref}", user_id=555))
    assert await crud.get_user_by_tg_id(555) is None
    prompt = h.outgoing()[-1]
    keyboard = json.loads(prompt["reply_markup"])["inline_keyboard"]
    assert keyboard[0][0]["url"] == "https://t.me/telehunts"
    assert keyboard[1][0]["callback_data"] == CHECK_SUBSCRIPTION
    await h.process(h.callback(CHECK_SUBSCRIPTION, user_id=555))
    assert await crud.get_user_by_tg_id(555) is None
    h.status = "member"
    await h.process(h.callback(CHECK_SUBSCRIPTION, user_id=555))
    created = await crud.get_user_by_tg_id(555)
    assert created.referrer_id == scout.id
    assert "Выберите вашу роль" in h.outgoing()[-1]["text"]
    checks = [p for name, p in h.calls if name == "getChatMember"]
    assert len(checks) == 3 and all(p["chat_id"] == "@telehunts" for p in checks)


@pytest.mark.asyncio
async def test_unsubscribe_and_rejoin_preserves_questionnaire(database, app_harness):
    h = app_harness
    await h.process(h.message("📝 Подать заявку"))
    deal_id = h.app.user_data[100][UD_DEAL_ID]
    await h.process(h.photo())
    await h.process(h.message("Готово"))
    h.status = "left"
    await h.process(h.message("Не должно сохраниться"))
    assert (await crud.get_deal(deal_id)).model_name is None
    h.status = "member"
    await h.process(h.callback(CHECK_SUBSCRIPTION))
    await h.process(h.message("📊 Моя статистика"))
    assert "Всего подано заявок: 0" in h.outgoing()[-1]["text"]
    assert h.app.user_data[100][UD_DEAL_ID] == deal_id
    await h.process(h.message("iPhone 15"))
    assert (await crud.get_deal(deal_id)).model_name == "iPhone 15"
    await h.process(h.message("/cancel"))


@pytest.mark.asyncio
@pytest.mark.parametrize("data", ["payout:request", "plan:trial", "swipe_confirm:1", "role:buyer"])
async def test_old_buttons_cannot_bypass_subscription(database, app_harness, data):
    h = app_harness
    h.status = "left"
    await h.process(h.callback(data))
    assert "подпишитесь" in h.outgoing()[-1]["text"].lower()
    user = await crud.get_user_by_tg_id(100)
    assert user.role == UserRole.SCOUT and user.buyer_credits == 0
    assert float(user.balance_available) == 500
    assert "payout_user_id" not in h.app.user_data[100]


@pytest.mark.asyncio
async def test_api_error_is_not_treated_as_membership_or_unsubscription(database, app_harness):
    h = app_harness
    h.unavailable = True
    await h.process(h.message("📝 Подать заявку"))
    await h.process(h.callback(CHECK_SUBSCRIPTION))
    assert all("Не удалось проверить" in p["text"] for p in h.outgoing())
    assert UD_DEAL_ID not in h.app.user_data[100]
    _, factory = database
    async with factory() as session:
        assert (await session.execute(select(Deal))).scalars().all() == []


@pytest.mark.asyncio
async def test_unexpected_error_also_prevents_business_handlers(database, app_harness):
    h = app_harness
    h.malformed_response = True
    await h.process(h.message("📝 Подать заявку"))
    assert "Не удалось проверить подписку" in h.outgoing()[-1]["text"]
    assert UD_DEAL_ID not in h.app.user_data[100]


@pytest.mark.asyncio
async def test_moderation_works_without_subscription_only_in_admin_group(database, app_harness):
    scout, factory = database
    async with factory() as session:
        deal = Deal(scout_id=scout.id, submitted_at=crud.utcnow(), district="Москва, Южная")
        session.add(deal)
        await session.commit()
    h = app_harness
    h.unavailable = True  # Проверка подписки недоступна; модерация всё равно работает.
    await h.process(h.callback(f"mod_approve:{deal.id}", chat_id=12345, chat_type="supergroup"))
    assert (await crud.get_deal(deal.id)).status == DealStatus.IN_FEED
    assert not any(name == "getChatMember" for name, _ in h.calls)
    # Та же кнопка из личного чата не получает исключения.
    await h.process(h.callback(f"mod_approve:{deal.id}"))
    assert h.calls[-1][0]=="answerCallbackQuery" and "группе" in h.calls[-1][1]["text"]


@pytest.mark.asyncio
async def test_feed_channel_button_is_checked_and_prompt_is_private(database, app_harness):
    h = app_harness
    h.status = "left"
    await h.process(h.callback("buy:1", chat_id=-1009999, chat_type="channel"))
    assert len(h.outgoing()) == 1
    assert int(h.outgoing()[0]["chat_id"]) == 100


@pytest.mark.asyncio
async def test_version_and_cancel_remain_available_during_api_outage(database, app_harness):
    h = app_harness
    await h.process(h.message("📝 Подать заявку"))
    deal_id = h.app.user_data[100][UD_DEAL_ID]
    h.unavailable = True
    before = len(h.calls)
    await h.process(h.message("/version"))
    await h.process(h.message("/cancel"))
    assert (await crud.get_deal(deal_id)) is None
    assert not any(name == "getChatMember" for name, _ in h.calls[before:])
    assert any("2026-12-22-v4.4" in p["text"] for p in h.outgoing())


@pytest.mark.asyncio
async def test_scout_statistics_use_submitted_statuses_and_are_personal(database):
    scout, factory = database
    other = await crud.create_user(200, "other", "Other Scout")
    async with factory() as session:
        for status in DealStatus:
            session.add(Deal(scout_id=scout.id, status=status, submitted_at=crud.utcnow()))
        session.add(Deal(scout_id=scout.id))  # Незавершённая анкета.
        session.add(Deal(scout_id=other.id, status=DealStatus.SOLD, submitted_at=crud.utcnow()))
        # Старые счётчики не должны подменять подсчёт реальных поданных заявок.
        stored = await session.get(User, scout.id)
        stored.scout_rating = 999
        await session.commit()
    assert await crud.get_scout_statistics(scout.id) == {
        "total": 7, "successful": 3, "pending": 1, "awaiting_purchase": 1, "success_rate": 42.9,
    }
    assert (await crud.get_scout_statistics(other.id))["total"] == 1


@pytest.mark.asyncio
async def test_purchase_increases_success_immediately_and_refund_removes_it(database):
    scout, factory = database
    buyer = await crud.create_user(200, "buyer", "Buyer")
    async with factory() as session:
        stored = await session.get(User, buyer.id)
        stored.role = UserRole.BUYER
        stored.buyer_credits = 1
        deal = Deal(scout_id=scout.id, status=DealStatus.IN_FEED, submitted_at=crud.utcnow(), district="Москва, Южная")
        session.add(deal)
        await session.commit()
    assert (await crud.get_scout_statistics(scout.id))["successful"] == 0
    await crud.buy_deal_contact(deal.id, buyer.id)
    stats = await crud.get_scout_statistics(scout.id)
    assert stats["successful"] == 1 and stats["success_rate"] == 100.0 and stats["awaiting_purchase"] == 0
    await crud.open_dispute(deal.id, "Проблема")
    assert (await crud.get_scout_statistics(scout.id))["successful"] == 1
    await crud.resolve_dispute_refund_buyer(deal.id)
    stats = await crud.get_scout_statistics(scout.id)
    assert stats["total"] == 1 and stats["successful"] == 0 and stats["success_rate"] == 0.0


@pytest.mark.asyncio
async def test_statistics_visible_to_scout_and_not_buyer(database, app_harness):
    h = app_harness
    await h.process(h.message("/stats"))
    text = h.outgoing()[-1]["text"]
    assert "Всего подано заявок: 0" in text and "Доля успешных сделок: 0.0%" in text
    scout, _ = database
    await crud.set_role(scout.id, UserRole.BUYER)
    await h.process(h.message("📊 Моя статистика"))
    assert "Статистика доступна скаутам" in h.outgoing()[-1]["text"]
