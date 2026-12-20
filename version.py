APP_VERSION = "2026-12-20-v4.3"


async def show_version(update, context) -> None:
    await update.effective_message.reply_text(f"Версия бота: {APP_VERSION}")
