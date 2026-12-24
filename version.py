APP_VERSION = "2026-12-22-v4.4"


async def show_version(update, context) -> None:
    await update.effective_message.reply_text(f"Версия бота: {APP_VERSION}")
