"""Включение inline-поиска средствами Telegram Bot API при запуске бота."""

from aiogram.methods.base import TelegramMethod


class SetMyInlineSettings(TelegramMethod[bool]):
    # Метод появился в Bot API позже зафиксированной версии aiogram.
    __returning__ = bool
    __api_method__ = "setMySettings"

    supports_inline_queries: bool = True
    inline_query_placeholder: str = "Введите название или артикул товара"


async def enable_inline_search(bot) -> None:
    await bot(SetMyInlineSettings())
