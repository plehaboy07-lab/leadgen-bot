"""
Точка входа. Запуск: python main.py

Поддерживает деплой как на Railway, так и на Koyeb. Koyeb на бесплатном тарифе
требует, чтобы сервис был "Web Service" (отвечал на HTTP), поэтому здесь поднят
крошечный health-check сервер на порту из переменной PORT — сам бот всё равно
работает через polling (сам стучится в Telegram), это просто для проверки
"живости" с точки зрения Koyeb/UptimeRobot.
"""
import asyncio
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram.ext import Application, MessageHandler, filters

from config import BOT_TOKEN, validate_config

validate_config()

from database.db import engine, init_db
from handlers import admin, buyer, scout, start
from jobs import register_jobs

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
# HTTP-клиент пишет URL с токеном Telegram на INFO, поэтому подавляем эти записи.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class _HealthHandler(BaseHTTPRequestHandler):
    """Отвечает 200 OK на любой GET — этого достаточно и для Koyeb, и для UptimeRobot."""

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass  # не засоряем логи каждым health-check пингом


def _start_health_server() -> None:
    port = int(os.environ.get("PORT", 8000))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    logger.info("Health-check сервер слушает порт %s", port)
    server.serve_forever()


async def post_init(application: Application) -> None:
    """Вызывается PTB один раз перед началом polling — здесь поднимаем таблицы БД."""
    await init_db()
    logger.info("БД инициализирована.")
    if not application.bot.username:
        raise RuntimeError("Telegram не вернул имя бота: проверьте BOT_TOKEN.")
    # Используем реальное имя бота для ссылок, если BOT_USERNAME не заполнено.
    import handlers.buyer as buyer_module
    import config
    config.BOT_USERNAME = application.bot.username
    buyer_module.BOT_USERNAME = application.bot.username


async def post_shutdown(application: Application) -> None:
    await engine.dispose()


async def on_error(update, context) -> None:
    from database.crud import BusinessError
    if isinstance(context.error, BusinessError):
        message = str(context.error)
    else:
        logger.error("Ошибка обработки события", exc_info=(type(context.error), context.error, context.error.__traceback__))
        message = "Не удалось выполнить действие. Повторите попытку или обратитесь к администратору."
    if update and update.effective_message:
        try:
            await update.effective_message.reply_text(message)
        except Exception:
            logger.warning("Не удалось отправить сообщение об ошибке.")


def build_application() -> Application:
    application = (Application.builder().token(BOT_TOKEN).concurrent_updates(False)
                   .post_init(post_init).post_shutdown(post_shutdown).build())
    application.add_error_handler(on_error)

    # --- Регистрация / выбор роли ---
    application.add_handler(start.start_handler)
    application.add_handler(start.registration_conversation)
    application.add_handler(MessageHandler(filters.Regex(r"^🔄 Сменить роль$"), start.change_role))

    # --- Скаут ---
    application.add_handler(scout.deal_conversation)
    application.add_handler(scout.scout_cabinet_handler)
    application.add_handler(scout.scout_rules_handler)
    application.add_handler(scout.referral_handler)
    application.add_handler(scout.payout_conversation)
    application.add_handler(scout.after_deal_new_callback)
    application.add_handler(scout.after_deal_menu_callback)
    application.add_handler(scout.offer_accept_callback)
    application.add_handler(scout.scout_meeting_ok_callback)
    application.add_handler(scout.scout_meeting_fail_callback)

    # --- Байер ---
    application.add_handler(buyer.feed_handler)
    application.add_handler(buyer.my_plan_handler)
    application.add_handler(buyer.support_handler)
    application.add_handler(buyer.purchase_history_handler)
    application.add_handler(MessageHandler(filters.Regex(r"^📜 Правила платформы$"), buyer.platform_rules))
    application.add_handler(buyer.buy_plan_callback)
    application.add_handler(buyer.payment_claim_callback)
    application.add_handler(buyer.buy_contact_callback)
    application.add_handler(buyer.swipe_skip_callback)
    application.add_handler(buyer.swipe_buy_callback)
    application.add_handler(buyer.swipe_buy_confirm_callback)
    application.add_handler(buyer.swipe_buy_cancel_callback)
    application.add_handler(buyer.swipe_continue_callback)
    application.add_handler(buyer.review_ok_callback)
    application.add_handler(buyer.dispute_conversation)

    # --- Админ (модерация / арбитраж / выплаты) ---
    application.add_handler(admin.mod_approve_callback)
    application.add_handler(admin.mod_reject_start_callback)
    application.add_handler(admin.mod_reject_reason_callback)
    application.add_handler(admin.dispute_refund_callback)
    application.add_handler(admin.dispute_reject_callback)
    application.add_handler(admin.payout_done_callback)
    application.add_handler(admin.payment_confirm_callback)
    application.add_handler(admin.payment_reject_callback)

    register_jobs(application)
    return application


def main() -> None:
    # PTB 21 ожидает установленный event loop; это также работает с Python 3.14.
    asyncio.set_event_loop(asyncio.new_event_loop())
    application = build_application()

    # Health-check сервер для Koyeb/UptimeRobot — в отдельном потоке, не мешает polling.
    # Привязка порта в главном потоке: при ошибке bind процесс сразу завершится.
    port = int(os.environ.get("PORT", 8000))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    logger.info("Бот запускается...")
    try:
        application.run_polling(allowed_updates=["message", "callback_query"], bootstrap_retries=3)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
