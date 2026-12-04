"""
Отдельный веб-сервис, принимающий вебхуки от ЮKassa.

ВАЖНО: это ОТДЕЛЬНЫЙ процесс от main.py (бот работает через polling и не может
одновременно слушать HTTP-запросы тем же способом). На Railway это будет
второй сервис в том же проекте, использующий тот же DATABASE_URL.

Запуск локально:
    uvicorn webhook_server:app --host 0.0.0.0 --port 8000

На Railway (Start Command для второго сервиса):
    uvicorn webhook_server:app --host 0.0.0.0 --port $PORT

URL вида https://<твой-сервис>.up.railway.app/yookassa/webhook нужно вписать
в личном кабинете ЮKassa: Интеграция -> HTTP-уведомления.
"""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from telegram import Bot

import payments
from config import BOT_TOKEN
from database.db import init_db

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # На случай, если этот сервис запустится раньше основного бота —
    # подстрахуемся и создадим таблицы, если их ещё нет.
    await init_db()
    logger.info("webhook_server: БД инициализирована, сервис готов принимать вебхуки.")
    yield


app = FastAPI(lifespan=lifespan)
bot = Bot(token=BOT_TOKEN)


@app.post("/yookassa/webhook")
async def yookassa_webhook(request: Request):
    body = await request.json()
    logger.info("Получено уведомление ЮKassa: event=%s", body.get("event"))

    result = await payments.confirm_payment_webhook(body)
    if result:
        buyer_telegram_id, plan_title = result
        try:
            await bot.send_message(
                chat_id=buyer_telegram_id,
                text=f"✅ Оплата прошла! Тариф «{plan_title}» подключён.",
            )
        except Exception:
            logger.exception("Не удалось уведомить байера %s в Telegram", buyer_telegram_id)

    # ЮKassa просто должна получить 200 OK — содержимое ответа не важно
    return {"status": "ok"}


@app.get("/")
async def health():
    """Простой health-check, чтобы Railway видел, что сервис жив."""
    return {"status": "alive"}
