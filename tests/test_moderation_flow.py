"""Анкета → сообщение админу → одобрение → лента, через реальные обработчики PTB."""
import json
import re

import pytest
from telegram import Update
from telegram.request import HTTPXRequest

from database import crud
from database.models import DealStatus, UserRole


@pytest.mark.asyncio
async def test_complete_questionnaire_reaches_admin_and_buyer_feed(database, monkeypatch):
    scout, _ = database
    buyer = await crud.create_user(200, "test_buyer", "Test Buyer")
    await crud.set_role(buyer.id, UserRole.BUYER)
    calls, errors = [], []
    bot_user = {"id": 123456789, "is_bot": True, "first_name": "Bot", "username": "test_bot"}

    async def fake_request(self, url, method, request_data=None, **kwargs):
        name = url.rsplit("/", 1)[-1]
        params = request_data.json_parameters if request_data else {}
        calls.append((name, params))
        if name == "getMe":
            result = bot_user
        elif name == "getChatMember":
            result = {"status": "member", "user": {"id": int(params["user_id"]), "is_bot": False, "first_name": "Test"}}
        elif name == "answerCallbackQuery":
            result = True
        elif name in {"sendMessage", "sendPhoto", "editMessageText"}:
            result = {"message_id": 1000 + len(calls), "date": 1700000000, "from": bot_user,
                      "chat": {"id": int(params.get("chat_id", 100)), "type": "private"},
                      "text": params.get("text", "photo")}
        else:
            raise AssertionError(f"Unexpected method: {name}")
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", fake_request)
    import main
    app = main.build_application()

    async def capture_error(update, context):
        errors.append(context.error)
    app.add_error_handler(capture_error)

    def incoming(number, text=None, user_id=100, photo=False):
        payload = {"message_id": number, "date": 1700000000,
                   "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
                   "chat": {"id": user_id, "type": "private"}}
        if photo:
            payload["photo"] = [{"file_id": "test_photo", "file_unique_id": "unique_photo", "width": 800, "height": 600}]
        else:
            payload["text"] = text
            if text.startswith("/"):
                payload["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        return Update.de_json({"update_id": number, "message": payload}, app.bot)

    await app.initialize()
    try:
        sequence = [
            incoming(1, "📝 Подать заявку"), incoming(2, photo=True), incoming(3, "Готово"),
            incoming(4, "iPhone 13 Pro 256GB"), incoming(5, "90"), incoming(6, "Без дефектов"),
            incoming(7, "м. Южная"), incoming(8, "30000"), incoming(9, "Саша"),
            incoming(10, "С 18:30 до 19:00 у м. Южная. 7 выход. Написать за 30 минут."),
            incoming(11, "https://example.com/private_seller"),
        ]
        for event in sequence:
            await app.process_update(event)
            assert not errors
        controls = [(name, params) for name, params in calls
                    if name == "sendMessage" and int(params.get("chat_id", 0)) == 12345
                    and params.get("reply_markup") and params.get("text", "").startswith("🆕 Новая заявка #")]
        assert len(controls) == 1
        control = controls[0][1]
        deal_id = int(re.search(r"#(\d+)", control["text"]).group(1))
        deal = await crud.get_deal(deal_id)
        assert deal.status == DealStatus.PENDING_MODERATION and deal.admin_message_id is not None
        assert await crud.get_feed_deal_ids() == []  # до решения администратора
        assert any(name == "sendPhoto" and int(p["chat_id"]) == 12345 for name, p in calls)

        moderator = {"id": 12345, "is_bot": False, "first_name": "Admin"}
        approve = Update.de_json({"update_id": 20, "callback_query": {
            "id": "approve", "from": moderator, "chat_instance": "test", "data": f"mod_approve:{deal_id}",
            "message": {"message_id": deal.admin_message_id, "date": 1700000000, "from": bot_user,
                        "chat": {"id": 12345, "type": "private"}, "text": control["text"]},
        }}, app.bot)
        await app.process_update(approve)
        assert not errors
        assert (await crud.get_deal(deal_id)).status == DealStatus.IN_FEED
        assert await crud.get_feed_deal_ids() == [deal_id]
        await app.process_update(incoming(30, "📱 Лента предложений", user_id=200))
        assert not errors
        buyer_text = "\n".join(p.get("text", "") for name, p in calls
                               if name == "sendMessage" and int(p.get("chat_id", 0)) == 200)
        assert "iPhone 13 Pro 256GB" in buyer_text
        assert "С 18:30 до 19:00" in buyer_text
        assert "private_seller" not in buyer_text
    finally:
        await app.process_update(incoming(999, "/cancel"))
        await app.shutdown()
