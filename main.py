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

from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, TypeHandler, filters
from telegram.error import TelegramError

from config import BOT_TOKEN
from database.db import init_db
from handlers import admin, buyer, scout, start
from jobs import register_jobs
from version import APP_VERSION, show_version
from subscription import require_subscription
from navigation import build_user_conversation

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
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


async def on_error(update, context) -> None:
    logger.error(
        "Ошибка обработки события", exc_info=(type(context.error), context.error, context.error.__traceback__)
    )
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "Не удалось выполнить действие. Повторите попытку или обратитесь к администратору."
            )
        except TelegramError:
            logger.warning("Не удалось отправить уведомление об ошибке.")


def build_application() -> Application:
    if (
        getattr(start, "REGISTRATION_FLOW_VERSION", None) != "profile-navigation-v4"
        or getattr(scout, "PAYOUT_FLOW_VERSION", None) != "repeat-deals-navigation-v4"
    ):
        raise RuntimeError(
            "Файлы обновления смешаны. Загрузите новые handlers/start.py и handlers/scout.py в папку handlers целиком."
        )
    from database import crud

    if not all(
        hasattr(crud, n)
        for n in (
            "finish_contact_delivery",
            "create_payout_request",
            "pending_notifications",
            "unlimited",
            "return_opening",
        )
    ):
        raise RuntimeError("Обновите папку database целиком до v4.4.")
    application = (
        Application.builder().token(BOT_TOKEN).concurrent_updates(False).post_init(post_init).build()
    )
    application.add_error_handler(on_error)
    application.add_handler(TypeHandler(Update, require_subscription, block=True), group=-1)

    # --- Регистрация / выбор роли ---
    import cases, publication
    from telegram.ext import CallbackQueryHandler

    async def my_id(update, context):
        if update.effective_user and not update.effective_user.is_bot:
            await update.effective_message.reply_text(f"Ваш Telegram ID · {update.effective_user.id}")

    application.add_handler(CommandHandler("myid", my_id))
    application.add_handler(CommandHandler("publish", publication.command))
    application.add_handler(CommandHandler("cases", cases.command))
    application.add_handler(CallbackQueryHandler(cases.manage, pattern=r"^case:[a-z]+:\d+$"))
    application.add_handler(CommandHandler("version", show_version))
    application.add_handler(CommandHandler("moderation", admin.moderation_command))
    application.add_handler(CommandHandler("ads", admin.ads_command))
    application.add_handler(CommandHandler("issues", admin.issues_command))
    from config import ADMIN_CHAT_ID

    application.add_handler(
        MessageHandler(filters.Chat(ADMIN_CHAT_ID) & filters.REPLY, admin.mod_reject_reason_message)
    )
    # До FSM: просмотр статистики не становится ответом на вопрос анкеты.
    application.add_handler(CommandHandler("stats", scout.scout_statistics))
    application.add_handler(scout.scout_statistics_handler)
    application.add_handler(build_user_conversation())

    # --- Скаут ---
    application.add_handler(scout.scout_cabinet_handler)
    application.add_handler(scout.scout_rules_handler)
    application.add_handler(scout.referral_handler)
    application.add_handler(scout.after_deal_new_callback)
    application.add_handler(scout.after_deal_menu_callback)
    application.add_handler(scout.offer_accept_callback)
    application.add_handler(scout.scout_meeting_ok_callback)

    # --- Байер ---
    application.add_handler(buyer.feed_handler)
    application.add_handler(buyer.my_plan_handler)
    application.add_handler(buyer.support_handler)
    application.add_handler(buyer.purchase_history_handler)
    application.add_handler(buyer.contact_callback)
    application.add_handler(buyer.history_callback)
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

    # --- Админ (модерация / арбитраж / выплаты) ---
    application.add_handler(admin.mod_approve_callback)
    application.add_handler(admin.mod_reject_start_callback)
    application.add_handler(admin.mod_reject_reason_callback)
    application.add_handler(admin.administration_callback)
    application.add_handler(admin.dispute_refund_callback)
    application.add_handler(admin.dispute_reject_callback)
    application.add_handler(admin.payout_done_callback)
    application.add_handler(admin.payment_confirm_callback)
    application.add_handler(admin.payment_reject_callback)

    register_jobs(application)
    return application


def main() -> None:
    logger.info("Версия бота: %s", APP_VERSION)
    asyncio.set_event_loop(asyncio.new_event_loop())
    application = build_application()

    # Health-check сервер для Koyeb/UptimeRobot — в отдельном потоке, не мешает polling.
    threading.Thread(target=_start_health_server, daemon=True).start()

    logger.info("Бот запускается...")
    application.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
