"""
Интеграция ЮKassa (раздел 5 ТЗ — оплата тарифов байера).

Архитектура:
1. handlers/buyer.py::buy_plan вызывает create_payment() и присылает байеру
   ссылку на оплату (confirmation_url).
2. Байер оплачивает на стороне ЮKassa.
3. ЮKassa шлёт вебхук на webhook_server.py (отдельный процесс/сервис).
4. webhook_server.py вызывает confirm_payment_webhook(), который:
   - НЕ доверяет данным из тела вебхука напрямую (его легко подделать,
     отправив POST на твой URL с любым телом);
   - переспрашивает реальный статус платежа у самого API ЮKassa по payment_id;
   - проверяет, что этот платёж ещё не зачислялся (защита от повторных вебхуков);
   - только после этого начисляет тариф байеру.

SDK yookassa синхронный (использует requests), поэтому все вызовы оборачиваем
в asyncio.to_thread — иначе они будут блокировать event loop бота/веб-сервера.
"""
import asyncio
import uuid

from yookassa import Configuration, Payment

from config import BUYER_PLANS, YOOKASSA_SECRET_KEY, YOOKASSA_SHOP_ID, PAYMENTS_TEST_MODE
from database import crud
from database.models import BuyerPlanCode

Configuration.account_id = YOOKASSA_SHOP_ID
Configuration.secret_key = YOOKASSA_SECRET_KEY

# Если ключи не заданы (ещё не дошли руки до ЮKassa) — работаем в тестовом режиме:
# тариф зачисляется сразу по нажатию кнопки, без реальной оплаты. Как только впишешь
# реальные YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY в переменные окружения — переключение
# на настоящую оплату происходит само, без правок кода.
PAYMENTS_ENABLED = bool(YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY)


async def create_payment(buyer_telegram_id: int, plan_code: BuyerPlanCode, return_url: str) -> str:
    """Создаёт платёж в ЮKassa и возвращает ссылку на оплату (confirmation_url)."""
    if PAYMENTS_TEST_MODE:
        raise RuntimeError("Реальные платежи отключены в тестовом режиме.")
    plan = BUYER_PLANS[plan_code.value]
    idempotence_key = str(uuid.uuid4())

    payment = await asyncio.to_thread(
        Payment.create,
        {
            "amount": {"value": f"{plan['price']:.2f}", "currency": "RUB"},
            "confirmation": {"type": "redirect", "return_url": return_url},
            "capture": True,
            "description": f"Тариф «{plan['title']}» для байера {buyer_telegram_id}",
            "metadata": {
                "buyer_telegram_id": buyer_telegram_id,
                "plan_code": plan_code.value,
            },
        },
        idempotence_key,
    )
    return payment.confirmation.confirmation_url


async def confirm_payment_webhook(notification_body: dict) -> tuple[int, str] | None:
    """
    Вызывается из webhook_server.py при получении уведомления от ЮKassa.
    Возвращает (buyer_telegram_id, plan_title), если тариф успешно зачислен,
    иначе None (платёж не succeeded, уже обработан, или нет нужных данных).
    """
    if PAYMENTS_TEST_MODE:
        return None
    obj = notification_body.get("object", {})
    payment_id = obj.get("id")
    if not payment_id:
        return None

    # Не доверяем статусу из тела запроса — переспрашиваем сам ЮKassa.
    real_payment = await asyncio.to_thread(Payment.find_one, payment_id)
    if real_payment.status != "succeeded":
        return None

    if await crud.is_payment_processed(payment_id):
        return None  # этот платёж уже зачислён, повторный вебхук игнорируем

    metadata = real_payment.metadata or {}
    if "buyer_telegram_id" not in metadata or "plan_code" not in metadata:
        return None

    buyer_telegram_id = int(metadata["buyer_telegram_id"])
    plan_code = BuyerPlanCode(metadata["plan_code"])
    plan_title = BUYER_PLANS[plan_code.value]["title"]

    user = await crud.get_user_by_tg_id(buyer_telegram_id)
    if not user:
        return None

    if not await crud.apply_buyer_plan(user.id, plan_code, external_payment_id=payment_id):
        return None
    return buyer_telegram_id, plan_title
