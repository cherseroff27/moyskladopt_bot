"""Telegram inline search: local catalogue only, no MoySklad API requests per keypress."""
from __future__ import annotations

import html

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, InlineQuery, InlineQueryResultArticle,
    InputTextMessageContent,
)

from app.integrations.product_thumbnails import thumbnail_url
from app.core.trading_points import WAREHOUSE_NAMES
from app.handlers.client_ui import render_item_card
from app.services.product_card_service import load_product_card
from app.services.stock_subscription_service import parse_stock_id
from app.ui.product_card import send_product_card
from app.services.inline_catalog_search import InlineItem, load_inline_page
from app.services.stock_subscription_service import SubscriptionAccessError
from app.services.stock_units_service import format_stock_unit
from app.ui.formatting import format_quantity

router = Router()


def _snippet(item: InlineItem, *, stock_fresh: bool) -> tuple[str, str]:
    if not stock_fresh:
        stock = "Остатки требуют обновления"
    else:
        unit = format_stock_unit(item.unit)
        stock = (f"{WAREHOUSE_NAMES['main']}: {format_quantity(item.quantities['main'])} {unit} · "
                 f"{WAREHOUSE_NAMES['sample']}: {format_quantity(item.quantities['sample'])} {unit}")
    article = f" · Артикул: {item.article[:70]}" if item.article else ""
    return stock, article


def build_results(items: tuple[InlineItem, ...], *, stock_fresh: bool, with_thumbnails: bool = True):
    results = []
    for item in items:
        stock, article = _snippet(item, stock_fresh=stock_fresh)
        title = item.name[:100]
        caption = (f"📦 <b>{html.escape(item.name[:160])}</b>\n\n"
                   f"<b>Наличие по складам:</b>\n{html.escape(stock + article)}")
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📦 Открыть карточку", callback_data=f"ux:inline:{item.item_id}"),
        ]])
        # Article keeps the title visible in Telegram Desktop. A cached photo
        # uses the client's photo layout, which can suppress the title entirely.
        url = thumbnail_url(item.item_id) if with_thumbnails else None
        results.append(InlineQueryResultArticle(
            id=item.item_id, title=title, description=(stock + article)[:180],
            thumbnail_url=url,
            input_message_content=InputTextMessageContent(message_text=caption, parse_mode="HTML"),
            reply_markup=markup,
        ))
    return results


@router.inline_query()
async def search_inline(query: InlineQuery) -> None:
    try:
        page = await load_inline_page(query.from_user.id, query.query, offset=query.offset)
    except SubscriptionAccessError:
        # An inline response can be shown in any chat; never expose the catalogue
        # or stock information before the user's registration is approved.
        await query.answer([], cache_time=0, is_personal=True)
        return
    if not page.items:
        await query.answer([], cache_time=0, is_personal=True)
        return
    results = build_results(page.items, stock_fresh=page.stock_fresh)
    try:
        await query.answer(results, cache_time=0, is_personal=True, next_offset=page.next_offset)
    except TelegramBadRequest:
        if not any(result.thumbnail_url for result in results):
            raise
        # Telegram may reject an inaccessible thumbnail URL. Keep text search usable.
        fallback = build_results(page.items, stock_fresh=page.stock_fresh, with_thumbnails=False)
        await query.answer(fallback, cache_time=0, is_personal=True, next_offset=page.next_offset)


@router.callback_query(lambda callback: bool(callback.data and callback.data.startswith("ux:inline:")))
async def open_inline_card(callback) -> None:
    """У inline-сообщения нет callback.message: отвечаем в личный чат по ID клиента."""
    try:
        item_id = parse_stock_id(callback.data.split(":", 2)[2])
        card = await load_product_card(callback.from_user.id, item_id, detailed_stock=True)
        text, markup = render_item_card(card, from_alert=True)
        await send_product_card(callback.bot, callback.from_user.id, text, markup,
                                card.image, item_id=item_id)
        await callback.answer("Карточка открыта в личном чате с ботом")
    except TelegramForbiddenError:
        await callback.answer("Откройте личный чат с ботом, затем повторите", show_alert=True)
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)
