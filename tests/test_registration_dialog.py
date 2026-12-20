"""Полный диалог через настоящие Application/ConversationHandler, без сети Telegram."""
import json

import pytest
from telegram import Update
from telegram.request import HTTPXRequest

from database import crud
from version import APP_VERSION


def test_mixed_old_and_new_handlers_are_rejected(monkeypatch):
    import main
    from handlers import start
    monkeypatch.setattr(start, "REGISTRATION_FLOW_VERSION", None)
    with pytest.raises(RuntimeError, match="Файлы обновления смешаны"):
        main.build_application()


@pytest.mark.asyncio
@pytest.mark.parametrize("payment_method", ["biweekly", "self_employed"])
async def test_number_prompt_only_appears_after_payout_request(database, monkeypatch, payment_method):
    user, factory = database
    async with factory() as session:
        fresh = await session.get(type(user), user.id)
        fresh.role = None
        fresh.city = None
        fresh.payment_type = None
        await session.commit()
    outgoing, errors = [], []
    bot_user = {"id": 123456789, "is_bot": True, "first_name": "Test Bot", "username": "test_bot"}
    human = {"id": 100, "is_bot": False, "first_name": "Test Scout", "username": "test_scout"}

    async def fake_request(self, url, method, request_data=None, **kwargs):
        api_method = url.rsplit("/", 1)[-1]
        params = request_data.json_parameters if request_data else {}
        if api_method == "getMe":
            result = bot_user
        elif api_method == "getChatMember":
            result = {"status": "member", "user": human}
        elif api_method == "answerCallbackQuery":
            result = True
        elif api_method in {"sendMessage", "editMessageText"}:
            outgoing.append((api_method, params.get("text", "")))
            result = {"message_id": 1000 + len(outgoing), "date": 1700000000, "from": bot_user,
                      "chat": {"id": int(params.get("chat_id", 100)), "type": "private"},
                      "text": params.get("text", "")}
        else:
            raise AssertionError(f"Unexpected Telegram API method: {api_method}")
        return 200, json.dumps({"ok": True, "result": result}).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", fake_request)
    import main
    app = main.build_application()

    async def capture_error(update, context):
        errors.append(context.error)

    app.add_error_handler(capture_error)

    def message_update(number, text):
        msg = {"message_id": number, "date": 1700000000, "from": human,
               "chat": {"id": 100, "type": "private"}, "text": text}
        if text.startswith("/"):
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        return Update.de_json({"update_id": number, "message": msg}, app.bot)

    def callback_update(number, data):
        return Update.de_json({"update_id": number, "callback_query": {
            "id": f"q{number}", "from": human, "chat_instance": "test", "data": data,
            "message": {"message_id": 999, "date": 1700000000, "from": bot_user,
                        "chat": {"id": 100, "type": "private"}, "text": "Выберите действие"},
        }}, app.bot)

    await app.initialize()
    try:
        await app.process_update(message_update(1, "/start"))
        await app.process_update(callback_update(2, "role:scout"))
        await app.process_update(callback_update(3, "city:Москва"))
        await app.process_update(callback_update(4, f"payment:{payment_method}"))
        await app.process_update(message_update(5, "Новый никнейм"))
        assert not errors
        registration_messages = "\n".join(text.lower() for _, text in outgoing)
        assert "регистрация завершена" in registration_messages
        assert all(word not in registration_messages for word in ("телефон", "карты", "реквизит"))
        saved = await crud.get_user_by_id(user.id)
        assert saved.scout_nickname == "Новый никнейм"
        assert saved.payout_phone is None

        await app.process_update(message_update(6, "/version"))
        assert APP_VERSION in outgoing[-1][1]
        before_payout = len(outgoing)
        await app.process_update(callback_update(7, "payout:request"))
        assert not errors
        payout_messages = "\n".join(text.lower() for _, text in outgoing[before_payout:])
        assert "укажите номер телефона или карты" in payout_messages
    finally:
        # Экземпляры обработчиков переиспользуются между построениями Application.
        # Завершаем начатый запрос штатной командой, чтобы не оставить состояние ввода.
        await app.process_update(message_update(999, "/cancel"))
        await app.shutdown()
