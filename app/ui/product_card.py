"""Отображение карточки с фото и переходы между фото и текстом Telegram."""
import logging

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, InputMediaPhoto

from app.integrations.moysklad.product_images import ProductImage
from app.integrations.telegram_photo_ids import remember_photo

logger = logging.getLogger(__name__)
CAPTION_LIMIT = 1024


def _caption_fits(text: str) -> bool:
    # Консервативно учитываем HTML-теги и UTF-16: текст никогда не обрезается.
    return len(text.encode("utf-16-le")) // 2 <= CAPTION_LIMIT


async def _retire(message) -> None:
    try:
        await message.delete()
    except TelegramBadRequest:
        # Старые уведомления могут быть старше разрешённого срока удаления.
        try:
            await message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise


async def edit_text(callback: CallbackQuery, text: str,
                    markup: InlineKeyboardMarkup | None = None) -> None:
    message = callback.message
    if getattr(message, "photo", None):
        # Bot API не превращает фото обратно в текст. Сначала отправляем результат.
        await message.answer(text, reply_markup=markup, parse_mode="HTML")
        await _retire(message)
        return
    try:
        await message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def show_product_card(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup,
                            image: ProductImage | None, *, refresh: bool = False,
                            item_id: str | None = None) -> None:
    message = callback.message
    if refresh:
        # Подписка меняет только подпись/кнопки и не загружает фото повторно.
        if getattr(message, "photo", None) and _caption_fits(text):
            try:
                await message.edit_caption(caption=text, reply_markup=markup, parse_mode="HTML")
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
        else:
            await edit_text(callback, text, markup)
        return
    if image is None:
        await edit_text(callback, text, markup)
        return
    photo = BufferedInputFile(image.content, filename=image.filename)
    if _caption_fits(text):
        try:
            sent = await message.edit_media(
                media=InputMediaPhoto(media=photo, caption=text, parse_mode="HTML"), reply_markup=markup,
            )
            if item_id:
                remember_photo(item_id, sent)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            logger.warning("Telegram не принял фото карточки: %s", type(exc).__name__)
            await edit_text(callback, text, markup)
    else:
        # Редкая длинная карточка: фото отдельно, полный текст с кнопками следом.
        try:
            sent = await message.answer_photo(photo)
            if item_id:
                remember_photo(item_id, sent)
        except TelegramBadRequest as exc:
            logger.warning("Telegram не принял фото карточки: %s", type(exc).__name__)
            await edit_text(callback, text, markup)
            return
        await message.answer(text, reply_markup=markup, parse_mode="HTML")
        await _retire(message)


async def send_product_card(bot, chat_id: int, text: str, markup: InlineKeyboardMarkup,
                            image: ProductImage | None, *, item_id: str) -> None:
    """Открывает карточку из inline-кнопки прямо в личном чате, без /start."""
    if image is None:
        await bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
        return
    photo = BufferedInputFile(image.content, filename=image.filename)
    try:
        if _caption_fits(text):
            sent = await bot.send_photo(chat_id, photo, caption=text,
                                        reply_markup=markup, parse_mode="HTML")
            remember_photo(item_id, sent)
        else:
            sent = await bot.send_photo(chat_id, photo)
            remember_photo(item_id, sent)
            await bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
    except TelegramBadRequest as exc:
        logger.warning("Telegram не принял фото карточки: %s", type(exc).__name__)
        await bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
