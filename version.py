APP_VERSION = "2026-12-15-v4.2"


async def show_version(update, context) -> None:
    await update.effective_message.reply_text(f"Версия бота: {APP_VERSION}")
