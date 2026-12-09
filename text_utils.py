"""Полный текст анкеты без превышения лимитов Telegram."""
from html.parser import HTMLParser


def telegram_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_text(text: str, limit: int = 4000) -> list[str]:
    if limit < 2:
        raise ValueError("limit must be at least 2")
    parts, current, units = [], [], 0
    for char in text:
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            parts.append("".join(current))
            current, units = [], 0
        current.append(char)
        units += size
    if current:
        parts.append("".join(current))
    return parts


class _PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain_html(text: str) -> str:
    parser = _PlainHTML()
    parser.feed(text)
    return "".join(parser.parts)


async def send_text_parts(bot, chat_id: int, text: str, *, reply_markup=None, parse_mode=None):
    if parse_mode == "HTML" and telegram_length(text) <= 4000:
        return await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=reply_markup)
    if parse_mode == "HTML":
        text = plain_html(text)
    parts = split_text(text)
    if not parts:
        raise ValueError("Empty message")
    message = None
    for index, part in enumerate(parts):
        message = await bot.send_message(
            chat_id=chat_id, text=part,
            reply_markup=reply_markup if index == len(parts) - 1 else None,
        )
    return message
