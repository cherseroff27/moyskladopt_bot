"""Клиентский интерфейс ЕЦЗ: меню → поиск → карточка → подписка.

Здесь только Telegram-навигация. Существующие сервисы отвечают за права, БД
и операции подписки. Старые /find, /subscriptions и callback sub:* сохраняются.
"""
from __future__ import annotations

import asyncio

import hashlib
import html
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, InputMediaPhoto, Message)
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError

from app.core.config import settings
from app.core.trading_points import TRADING_POINTS, WAREHOUSE_NAMES as DISPLAY_WAREHOUSE_NAMES
from app.core.security import is_admin
from app.db.database import async_session_factory
from app.models.personal_stock_preference import PersonalStockPreference
from app.services.personal_stock_service import INTERVAL_LABELS, STOCK_FRESHNESS, save_preference
from app.services.stock_units_service import format_stock_unit
from app.models.stock_subscription import StockSubscription
from app.models.stock_warehouse import WAREHOUSE_CODES, WarehouseStockSyncState
from app.services.purchase_profile_service import (
    CatalogItem, PurchaseProfile, PurchaseProfileAccessError,
)
from app.services.manual_business_selection import load_manual_business_profile
from app.services.product_card_service import load_product_card
from app.integrations.product_image_store import gallery_count, read_gallery
from app.services.catalog_search_service import (
    SEARCH_PAGE_SIZE as PAGE_SIZE, load_catalog_search,
)
from app.services.subscription_list_service import load_subscription_page
from app.ui.product_card import edit_text, show_product_card
from app.services.stock_subscription_service import (
    LIST_LIMIT, SubscriptionAccessError, add_subscription,
    parse_stock_id, remove_subscription, require_active_client,
    warehouse_snapshot_ready, validate_warehouse,
)
from app.states.catalog import CatalogStates
from app.ui.client import (
    BTN_APP, BTN_APP_ANDROID, BTN_APP_IOS, BTN_BUSINESS, BTN_HELP, BTN_PROFILE,
    BTN_SEARCH, BTN_SUBSCRIPTIONS, BTN_WAREHOUSES, LEGACY_BTN_WAREHOUSES, MENU_INPUTS, app_keyboard,
    app_link_rows, main_keyboard, navigation_keyboard,
)
from app.ui.formatting import format_msk, format_quantity
from app.ui.product_prices import product_price_lines

router = Router()
# 30 минут — временный защитный порог интерфейса, а не SLA МойСклад.
FRESHNESS_LIMIT = STOCK_FRESHNESS
BUSINESS_PAGE_SIZE = 4
BUSINESS_PAGES = 5


def _safe(value: object) -> str:
    return html.escape(str(value or ""), quote=False)


def _short(value: str, size: int = 37) -> str:
    return value if len(value) <= size else value[:size - 1] + "…"


def _key(query: str) -> str:
    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:10]


def normalize_customer_text(text: str) -> str:
    """Простые клиентские фразы → товарный запрос (не ИИ и не fuzzy search)."""
    text = " ".join((text or "").strip().split())
    # Удаляем только узнаваемые вводные фразы в начале, не трогаем слова названия.
    text = re.sub(
        r"^(?:а\s+)?(?:есть\s+ли|есть|найди(?:те)?|покажи(?:те)?|сколько\s+осталось|у\s+вас\s+есть)\s+",
        "", text, flags=re.IGNORECASE,
    )
    return text.rstrip(" ?!.,")


async def normalize_message_search(message: Message) -> str:
    """При ошибочной отправке inline-строки ищем только текст после имени нашего бота."""
    text = (message.text or "").strip()
    if text.startswith("@"):
        mention, _, query = text.partition(" ")
        if query and mention[1:].casefold() == ((await message.bot.get_me()).username or "").casefold():
            text = query
    return normalize_customer_text(text)


def _freshness(states: list[WarehouseStockSyncState], now: datetime | None = None) -> tuple[str, bool]:
    """Видимая метка актуальности без ложных обещаний о наличии."""
    now = now or datetime.now(timezone.utc)
    by_code = {row.warehouse_code: row for row in states}
    if set(by_code) != set(WAREHOUSE_CODES):
        return "⚠️ Остатки складов ещё загружаются", False
    stamps = [by_code[code].last_completed_at for code in WAREHOUSE_CODES]
    if any(stamp is None for stamp in stamps):
        return "⚠️ Нет завершённой синхронизации", False
    # Приоритет у самой старой успешной синхронизации из двух складов.
    stamp = min(stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc) for stamp in stamps)
    text = f"Обновлено: {format_msk(stamp)}"
    fresh = timedelta(0) <= now - stamp <= FRESHNESS_LIMIT
    if not fresh:
        text = "⚠️ Данные могут быть устаревшими. " + text
    return text, fresh


async def _check_access(telegram_id: int) -> None:
    async with async_session_factory() as session:
        await require_active_client(session, telegram_id)


def _private_message(message: Message) -> bool:
    return bool(message.from_user and message.chat.type == ChatType.PRIVATE)


def _private_callback(callback: CallbackQuery) -> bool:
    return bool(isinstance(callback.message, Message) and callback.message.chat.type == ChatType.PRIVATE)


async def _send_error(message: Message) -> None:
    await message.answer("Функции доступны после подтверждения регистрации. Отправьте /start.")


async def _edit(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    await edit_text(callback, text, markup)


async def _sync_states(session) -> list[WarehouseStockSyncState]:
    return list((await session.scalars(select(WarehouseStockSyncState))).all())


def _home_text() -> str:
    return (
        "<b>👋 Единый центр закупок для бизнеса</b>\n\n"
        "Проверяйте наличие товаров на двух складах, следите за интересующими "
        "позициями, открывайте подборку для вашего бизнеса и оставляйте заявки на следующую поставку.\n\n"
        "Выберите действие на клавиатуре ниже 👇"
    )


@router.message(Command("menu"))
async def command_menu(message: Message, state: FSMContext) -> None:
    if not _private_message(message):
        return
    try:
        await _check_access(message.from_user.id)
    except SubscriptionAccessError:
        await _send_error(message)
        return
    await state.set_state(None)
    await message.answer(_home_text(), parse_mode="HTML", reply_markup=main_keyboard(is_admin(message.from_user.id)))


@router.callback_query(F.data == "ux:home")
async def go_home(callback: CallbackQuery, state: FSMContext) -> None:
    if not _private_callback(callback):
        await callback.answer("Откройте бота в личных сообщениях", show_alert=True)
        return
    try:
        await _check_access(callback.from_user.id)
    except SubscriptionAccessError:
        await callback.answer("Сначала подтвердите регистрацию: /start", show_alert=True)
        return
    await state.set_state(None)
    await callback.answer()
    # Reply-клавиатура сохраняется в чате после /start; повторим её на случай старых диалогов.
    await callback.message.answer(_home_text(), parse_mode="HTML", reply_markup=main_keyboard(is_admin(callback.from_user.id)))


async def _ask_search(message: Message, state: FSMContext) -> None:
    await state.set_state(CatalogStates.waiting_query)
    await message.answer(
        "🔎 <b>Поиск по каталогу ЕЦЗ</b>\n\n"
        "Нажмите «Живой поиск», затем вводите название или артикул — результаты появятся по мере ввода.\n"
        "Обычный поиск тоже доступен: отправьте название сообщением.\n\n"
        "Для выхода нажмите другую кнопку меню.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⚡ Живой поиск", switch_inline_query_current_chat=""),
        ]]),
    )


@router.callback_query(F.data == "ux:search")
async def search_from_button(callback: CallbackQuery, state: FSMContext) -> None:
    if not _private_callback(callback):
        await callback.answer("Только в личном чате", show_alert=True)
        return
    try:
        await _check_access(callback.from_user.id)
    except SubscriptionAccessError:
        await callback.answer("Сначала подтвердите регистрацию", show_alert=True)
        return
    await callback.answer()
    await _ask_search(callback.message, state)


async def _show_search(target: Message | CallbackQuery, state: FSMContext, query: str, page: int) -> None:
    result = await load_catalog_search(target.from_user.id, query, page=page)
    query, page = result.query, result.page
    if not result.snapshot_ready:
        text = "⌛ Остатки ещё загружаются. Попробуйте поиск немного позже."
        if isinstance(target, CallbackQuery):
            await _edit(target, text, navigation_keyboard())
        else:
            await target.answer(text, reply_markup=navigation_keyboard())
        return
    items = result.items
    freshness, _ = _freshness(result.sync_states)

    await state.update_data(ux_query=query, ux_page=page, ux_key=_key(query))
    await state.set_state(None)
    if not items:
        text = (
            f"🔎 По запросу <b>{_safe(query)}</b> ничего не найдено.\n"
            "Попробуйте другое название или артикул."
            if page == 1 else
            "На этой странице товаров больше нет. Вернитесь назад."
        )
        rows = []
        if page > 1:
            rows.append([InlineKeyboardButton(
                text="◀️ На предыдущую страницу", callback_data=f"ux:pg:{_key(query)}:{page-1}",
            )])
        rows.extend([
            [InlineKeyboardButton(text="🔎 Новый поиск", callback_data="ux:search")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="ux:home")],
        ])
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    else:
        previews = []
        for i, item in enumerate(items, 1):
            main = format_quantity(item.quantities["main"])
            sample = format_quantity(item.quantities["sample"])
            unit = _safe(format_stock_unit(item.unit))
            previews.append(
                f"<b>{(page-1)*PAGE_SIZE+i}. {_safe(_short(item.name, 105))}</b>\n"
                f"   🏬 {_safe(DISPLAY_WAREHOUSE_NAMES['main'])}: {main} {unit} · "
                f"📍 {_safe(DISPLAY_WAREHOUSE_NAMES['sample'])}: {sample} {unit}"
            )
        text = (
            f"🔎 <b>Результаты поиска: {_safe(query)}</b>\n"
            f"Страница {page} · нажмите на товар, чтобы узнать детали.\n\n"
            + "\n\n".join(previews)
            + f"\n\n{_safe(freshness)}"
        )
        rows = [[InlineKeyboardButton(
            text=f"📦 {(page-1)*PAGE_SIZE+i}. {_short(item.name, 30)}",
            callback_data=f"ux:item:{item.item_id}",
        )] for i, item in enumerate(items, 1)]
        pager = []
        if page > 1:
            pager.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"ux:pg:{_key(query)}:{page-1}"))
        if result.has_next:
            pager.append(InlineKeyboardButton(text="Далее ▶️", callback_data=f"ux:pg:{_key(query)}:{page+1}"))
        if pager:
            rows.append(pager)
        rows.extend([
            [InlineKeyboardButton(text="🔎 Новый поиск", callback_data="ux:search")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="ux:home")],
        ])
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    if isinstance(target, CallbackQuery):
        await _edit(target, text, keyboard)
    else:
        await target.answer(text, reply_markup=keyboard, parse_mode="HTML")


@router.message(Command("find"))
async def command_find(message: Message, state: FSMContext) -> None:
    if not _private_message(message):
        return
    query = (message.text or "").partition(" ")[2].strip()
    try:
        await _check_access(message.from_user.id)
        if not query:
            await _ask_search(message, state)
        else:
            await _show_search(message, state, query, 1)
    except SubscriptionAccessError:
        await _send_error(message)
    except ValueError as exc:
        await message.answer(_safe(str(exc)))


@router.message(Command("business"))
async def command_business(message: Message, state: FSMContext) -> None:
    if _private_message(message):
        try:
            await _show_business(message, 1, state, refresh=True)
        except SubscriptionAccessError:
            await _send_error(message)
        else:
            await state.set_state(None)


@router.message(CatalogStates.waiting_query, F.text)
async def enter_search_query(message: Message, state: FSMContext) -> None:
    if not _private_message(message):
        return
    if getattr(message, "via_bot", None) is not None:
        return  # Выбранный inline-результат — это карточка, а не новый текстовый запрос.
    if message.text in MENU_INPUTS:
        await state.set_state(None)
        await _dispatch_menu(message, state)
        return
    if message.text.startswith("/"):
        await message.answer("Напишите название товара или нажмите другую кнопку меню.")
        return
    try:
        await _show_search(message, state, await normalize_message_search(message), 1)
    except SubscriptionAccessError:
        await _send_error(message)
    except ValueError as exc:
        await message.answer(_safe(str(exc)))


@router.callback_query(F.data.startswith("ux:pg:"))
async def paginate_search(callback: CallbackQuery, state: FSMContext) -> None:
    if not _private_callback(callback):
        await callback.answer("Только в личном чате", show_alert=True)
        return
    try:
        _, _, fingerprint, number = callback.data.split(":", 3)
        page = int(number)
        data = await state.get_data()
        query = data.get("ux_query")
        if not query or fingerprint != _key(query):
            raise ValueError("Поиск устарел. Начните новый поиск")
        await _show_search(callback, state, query, page)
        await callback.answer()
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data == "ux:back")
async def back_to_search(callback: CallbackQuery, state: FSMContext) -> None:
    if not _private_callback(callback):
        await callback.answer("Только в личном чате", show_alert=True)
        return
    data = await state.get_data()
    query = data.get("ux_query")
    if not query:
        await callback.answer("История поиска недоступна. Начните новый поиск", show_alert=True)
        return
    try:
        await _show_search(callback, state, query, int(data.get("ux_page", 1)))
        await callback.answer()
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


async def _show_item(callback: CallbackQuery, item_id: str, *, business_page: int | None = None,
                     from_alert: bool = False, refresh: bool = False) -> None:
    card = await load_product_card(callback.from_user.id, item_id,
                                   detailed_stock=business_page is not None or from_alert,
                                   include_image=not refresh)
    text, markup = render_item_card(card, business_page=business_page, from_alert=from_alert)
    await show_product_card(callback, text, markup, card.image, refresh=refresh, item_id=card.item_id)


def render_item_card(card, *, business_page: int | None = None,
                     from_alert: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    """Одна разметка карточки для обычного поиска и inline-перехода."""
    item_id = card.item_id
    lines = [f"📦 <b>{_safe(card.name)}</b>"]
    if card.article:
        lines.append(f"Артикул: <code>{_safe(card.article)}</code>")
    lines.extend(["", *product_price_lines(card.prices), "", "<b>Наличие по складам:</b>"])
    if business_page is None and not from_alert:
        freshness, fresh = _freshness(card.sync_states)
        for code in WAREHOUSE_CODES:
            quantity = card.quantities.get((item_id, code), Decimal(0))
            if not card.snapshot_ready:
                label = "⌛ Нет актуального снимка"
            else:
                label = (f"✅ {format_quantity(quantity)} {_safe(format_stock_unit(card.unit))}"
                         if quantity > 0 else "❌ Нет в наличии")
            lines.append(f"• {_safe(DISPLAY_WAREHOUSE_NAMES[code])}: {label}")
        lines.append(f"\n{_safe(freshness)}")
        if not fresh:
            lines.append("Количество необходимо уточнить перед оформлением заказа.")
    else:
        lines.extend(_business_stock_lines(card.product, card.warehouse_snapshots, datetime.now(timezone.utc)))
        lines.extend(_business_stock_dates(card.warehouse_snapshots))
    lines.append("\nПодписка сообщает о появлении товара и заметном снижении свободного остатка на выбранном складе.")
    toggle_prefix = "ux:ltoggle" if from_alert else ("ux:toggle" if business_page is None else "ux:btoggle")
    toggle_suffix = "" if business_page is None else f":{business_page}"
    rows = [
        [InlineKeyboardButton(
            text=f"{'🔕 Отписаться' if code in card.subscribed else '🔔 Следить'} · {DISPLAY_WAREHOUSE_NAMES[code]}",
            callback_data=f"{toggle_prefix}:{code}:{item_id}{toggle_suffix}",
        )]
        for code in WAREHOUSE_CODES
    ]
    rows.extend(app_link_rows(settings.ecz_app_url_android, settings.ecz_app_url_ios, compact=True))
    back_text, back_data = (
        ("◀️ К результатам", "ux:back") if business_page is None
        else ("◀️ К подборке", f"ux:business:{business_page}")
    )
    rows.extend([
        [InlineKeyboardButton(text="🛒 Заявка на следующую поставку", callback_data=f"rq:new:{item_id}")],
        *([[InlineKeyboardButton(text=f"🖼 Все фото ({gallery_count(item_id)})",
                                callback_data=f"ux:gallery:{item_id}")]] if gallery_count(item_id) > 1 else []),
        *([] if from_alert else [[InlineKeyboardButton(text=back_text, callback_data=back_data)]]),
        [InlineKeyboardButton(text="🔔 Мои подписки", callback_data="ux:subs:1"),
         InlineKeyboardButton(text="🏠 Главное меню", callback_data="ux:home")],
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("ux:item:"))
@router.callback_query(F.data.startswith("ux:bitem:"))
@router.callback_query(F.data.startswith("ux:litem:"))
async def open_item(callback: CallbackQuery, state: FSMContext) -> None:
    if not _private_callback(callback):
        await callback.answer("Только в личном чате", show_alert=True)
        return
    try:
        _, action, payload = callback.data.split(":", 2)
        item_id, _, page = payload.partition(":") if action == "bitem" else (payload, "", "")
        business_page = _business_page(page) if action == "bitem" else None
        await state.set_state(None)
        if action == "litem":
            await _show_item(callback, item_id, from_alert=True)
        else:
            await _show_item(callback, item_id, business_page=business_page)
        await callback.answer()
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data.startswith("ux:original:"))
async def legacy_original_button(callback: CallbackQuery) -> None:
    await callback.answer("Фото можно открыть непосредственно в карточке товара", show_alert=True)


@router.callback_query(F.data.startswith("ux:gallery:"))
async def send_gallery(callback: CallbackQuery) -> None:
    if not _private_callback(callback):
        await callback.answer("Фото доступны в личном чате с ботом", show_alert=True)
        return
    try:
        item_id = parse_stock_id(callback.data.split(":", 2)[2])
        await _check_access(callback.from_user.id)
        photos = await asyncio.to_thread(read_gallery, item_id)
        if not photos:
            await callback.answer("Фото недоступны", show_alert=True)
            return
        for index in range(0, len(photos), 10):
            chunk = photos[index:index + 10]
            try:
                if len(chunk) == 1:
                    await callback.message.answer_photo(
                        BufferedInputFile(chunk[0].content, chunk[0].filename))
                else:
                    await callback.message.answer_media_group([
                        InputMediaPhoto(media=BufferedInputFile(photo.content, photo.filename))
                        for photo in chunk
                    ])
            except TelegramBadRequest:
                for photo in chunk:
                    await callback.message.answer_document(
                        BufferedInputFile(photo.content, photo.filename))
        await callback.answer()
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data.startswith("ux:toggle:"))
@router.callback_query(F.data.startswith("ux:btoggle:"))
@router.callback_query(F.data.startswith("ux:ltoggle:"))
async def toggle_subscription(callback: CallbackQuery) -> None:
    if not _private_callback(callback):
        await callback.answer("Только в личном чате", show_alert=True)
        return
    try:
        parts = callback.data.split(":")
        from_business = parts[1] == "btoggle"
        if len(parts) != (5 if from_business else 4):
            raise ValueError("Некорректная кнопка")
        code, item_id = validate_warehouse(parts[2]), parse_stock_id(parts[3])
        business_page = _business_page(parts[4]) if from_business else None
        async with async_session_factory() as session:
            async with session.begin():
                client = await require_active_client(session, callback.from_user.id)
                current = await session.scalar(select(StockSubscription.id).where(
                    StockSubscription.client_id == client.id,
                    StockSubscription.warehouse_code == code,
                    StockSubscription.moysklad_id == item_id,
                ))
                if current is None:
                    if not await warehouse_snapshot_ready(session):
                        raise ValueError("Остатки ещё загружаются")
                    await add_subscription(session, callback.from_user.id, item_id, warehouse_code=code)
                    action = "Подписка добавлена"
                else:
                    await remove_subscription(session, callback.from_user.id, item_id, warehouse_code=code)
                    action = "Подписка удалена"
        if parts[1] == "ltoggle":
            await _show_item(callback, item_id, from_alert=True, refresh=True)
        else:
            await _show_item(callback, item_id, business_page=business_page, refresh=True)
        await callback.answer(action)
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


async def _show_subscriptions(target: Message | CallbackQuery, page: int) -> None:
    result = await load_subscription_page(target.from_user.id, page=page)
    page, items = result.page, result.items
    freshness, _ = _freshness(result.sync_states)
    lines = [f"🔔 <b>Мои подписки</b> · страница {page}", ""]
    rows = []
    if not items:
        lines.append("Здесь пока нет подписок. Найдите товар и выберите склад, за которым хотите следить.")
    for index, item in enumerate(items, 1):
        qty = item.quantity
        availability = (
            "⌛ Остатки загружаются" if not result.snapshot_ready else
            (f"✅ {format_quantity(qty)} {_safe(format_stock_unit(item.unit))}"
             if qty > 0 else "❌ Нет в наличии")
        )
        lines.append(
            f"<b>{(page-1)*LIST_LIMIT+index}. {_safe(_short(item.name, 105))}</b>\n"
            f"   {_safe(DISPLAY_WAREHOUSE_NAMES.get(item.warehouse_code, item.warehouse_code))} · {availability}\n"
        )
        rows.append([InlineKeyboardButton(
            text=f"🔕 Убрать {(page-1)*LIST_LIMIT+index}. {_short(item.name, 22)}",
            callback_data=f"ux:del:{item.warehouse_code}:{item.item_id}:{page}",
        )])
    if items:
        lines.append(_safe(freshness))
    pager = []
    if page > 1:
        pager.append(InlineKeyboardButton(text="◀️ Предыдущая", callback_data=f"ux:subs:{page-1}"))
    if result.has_next:
        pager.append(InlineKeyboardButton(text="Следующая ▶️", callback_data=f"ux:subs:{page+1}"))
    if pager:
        rows.append(pager)
    rows.extend([
        [InlineKeyboardButton(text="➕ Найти ещё товар", callback_data="ux:search")],
        [InlineKeyboardButton(text="🏠 Главное меню", callback_data="ux:home")],
    ])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    if isinstance(target, CallbackQuery):
        await _edit(target, "\n".join(lines), markup)
    else:
        await target.answer("\n".join(lines), reply_markup=markup, parse_mode="HTML")


@router.message(Command("subscriptions"))
async def command_subscriptions(message: Message, state: FSMContext) -> None:
    if not _private_message(message):
        return
    raw_page = (message.text or "").partition(" ")[2].strip()
    try:
        page = int(raw_page) if raw_page else 1
        await state.set_state(None)
        await _show_subscriptions(message, page)
    except (ValueError, SubscriptionAccessError) as exc:
        await message.answer(str(exc) if isinstance(exc, ValueError) else "Сначала подтвердите регистрацию: /start")


@router.callback_query(F.data.startswith("ux:subs:"))
async def paginate_subscriptions(callback: CallbackQuery, state: FSMContext) -> None:
    if not _private_callback(callback):
        await callback.answer("Только в личном чате", show_alert=True)
        return
    try:
        await state.set_state(None)
        await _show_subscriptions(callback, int(callback.data.rsplit(":", 1)[1]))
        await callback.answer()
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data.startswith("ux:del:"))
async def delete_subscription(callback: CallbackQuery) -> None:
    if not _private_callback(callback):
        await callback.answer("Только в личном чате", show_alert=True)
        return
    try:
        parts = callback.data.split(":")
        if len(parts) != 5:
            raise ValueError("Некорректная кнопка")
        code = validate_warehouse(parts[2])
        item_id = parse_stock_id(parts[3])
        page = int(parts[4])
        async with async_session_factory() as session:
            async with session.begin():
                removed = await remove_subscription(session, callback.from_user.id, item_id, warehouse_code=code)
        # Если страница опустела, сервис вернёт начало списка.
        try:
            await _show_subscriptions(callback, page)
        except ValueError:
            await _show_subscriptions(callback, 1)
        await callback.answer("Подписка удалена" if removed else "Подписка уже удалена")
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


async def _show_profile(message: Message) -> None:
    async with async_session_factory() as session:
        client = await require_active_client(session, message.from_user.id)
        text = (
            "👤 <b>Мой профиль ЕЦЗ</b>\n\n"
            f"Имя: {_safe(client.full_name or 'Не указано')}\n"
            f"Организация: {_safe(client.organization_name or 'Не указана')}\n"
            f"Вид деятельности: {_safe(client.business_type or 'Не указан')}\n"
            f"Телефон: {_safe(client.phone or 'Не указан')}\n"
            "Статус: ✅ Регистрация подтверждена\n"
            f"Контрагент МойСклад: {'✅ Привязан' if client.moysklad_id else '⚠️ Не привязан'}\n\n"
            "Для изменения данных обратитесь к сотруднику ЕЦЗ."
        )
    await message.answer(text, parse_mode="HTML", reply_markup=navigation_keyboard())


async def _show_warehouses(message: Message) -> None:
    async with async_session_factory() as session:
        await require_active_client(session, message.from_user.id)
        text, _ = _freshness(await _sync_states(session))
    await message.answer(
        "🏬 <b>Торговые точки ЕЦЗ</b>\n\n"
        + "\n\n".join(
            f"<b>Феникс-трэйд · {_safe(point.name)}</b>\n"
            f"📍 {_safe(point.address)}\n🕒 Часы работы: {_safe(point.hours)}"
            for point in TRADING_POINTS.values()
        )
        + "\n\nВ карточке каждого товара показывается наличие в обеих точках.\n"
        f"{_safe(text)}\n\n"
        "Наличие не является резервом и может измениться до оформления заказа.",
        parse_mode="HTML", reply_markup=navigation_keyboard(),
    )


async def _show_app(message: Message) -> None:
    keyboard = app_keyboard(
        settings.ecz_app_url_android if message.text != BTN_APP_IOS else None,
        settings.ecz_app_url_ios if message.text != BTN_APP_ANDROID else None,
    )
    platform = {BTN_APP_ANDROID: " для Android", BTN_APP_IOS: " для iOS"}.get(message.text, "")
    await message.answer(
        f"📲 <b>Приложение ЕЦЗ{platform}</b>\n\n"
        + ("Откройте страницу приложения по ссылке ниже."
           if len(keyboard.inline_keyboard) > 1 else
           "Ссылка для этой платформы пока недоступна."),
        parse_mode="HTML", reply_markup=keyboard,
    )


def _business_page(raw: str) -> int:
    if len(raw) != 1 or not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= BUSINESS_PAGES:
        raise ValueError("Страница недоступна. Откройте подборку из меню.")
    return int(raw)


def _business_stock_lines(product: CatalogItem, stamps: dict[str, datetime], now: datetime) -> list[str]:
    lines = []
    for code, name in DISPLAY_WAREHOUSE_NAMES.items():
        stamp = stamps.get(code)
        quantity = product.stocks.get(code)
        if stamp is None or quantity is None:
            availability = "нет данных"
        elif not timedelta(0) <= now - stamp <= FRESHNESS_LIMIT:
            availability = "требуется обновление"
        elif quantity <= 0:
            availability = "нет в наличии"
        else:
            availability = f"{format_quantity(quantity)} {format_stock_unit(product.unit)}"
        lines.append(f"{_safe(name)} — {_safe(availability)}")
    return lines


def _business_stock_dates(stamps: dict[str, datetime]) -> list[str]:
    dates = [
        f"{_safe(DISPLAY_WAREHOUSE_NAMES[code])} · {format_msk(stamps[code], with_year=False)}"
        for code in DISPLAY_WAREHOUSE_NAMES if code in stamps
    ]
    return ["", "<i>Обновление остатков</i>", *dates] if dates else []


def _business_view(
    profile: PurchaseProfile, page: int, *, now: datetime | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    now = now or datetime.now(timezone.utc)
    pages = max(1, (len(profile.recommendations) + BUSINESS_PAGE_SIZE - 1) // BUSINESS_PAGE_SIZE)
    page = min(page, pages)
    start = (page - 1) * BUSINESS_PAGE_SIZE
    title = "⭐ <b>Для вашего бизнеса</b>"
    description = {
        "history": "Товары, которые вы закупали",
        "mixed": "Ваши закупки и товары для вашего вида бизнеса",
        "business": "Подборка по виду бизнеса",
    }[profile.mode]
    lines = [title, description]
    if profile.mode != "history" and profile.business_type:
        lines.append(_safe(profile.business_type))
    rows = []
    if not profile.recommendations:
        if profile.mode == "business" and not profile.categories:
            lines.extend(["", "Для вашего вида бизнеса подборки пока нет. Откройте поиск по каталогу."])
        else:
            lines.extend(["", "Подборка пока пуста. Можно найти нужный товар в каталоге."])
    else:
        lines.extend(["", f"Страница {page} из {pages}"])
        for entry in profile.recommendations[start:start + BUSINESS_PAGE_SIZE]:
            product = entry.product
            reason = entry.reason.replace("Для вашего вида бизнеса · ", "По виду бизнеса · ", 1)
            lines.extend(["", f"<b>{_safe(_short(product.name, 96))}</b>", _safe(reason)])
            lines.extend(_business_stock_lines(product, profile.warehouse_snapshots, now))
            rows.append([InlineKeyboardButton(
                text=f"📦 {_short(product.name, 43)}", callback_data=f"ux:bitem:{product.item_id}:{page}",
            )])

        lines.extend(_business_stock_dates(profile.warehouse_snapshots))
    pager = []
    if page > 1:
        pager.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"ux:business:{page - 1}"))
    if page < pages:
        pager.append(InlineKeyboardButton(text="Далее ▶️", callback_data=f"ux:business:{page + 1}"))
    if pager:
        rows.append(pager)
    rows.append([InlineKeyboardButton(text="🔄 Другая подборка", callback_data="ux:business:refresh")])
    rows.extend(navigation_keyboard().inline_keyboard)
    rows.insert(-1, [InlineKeyboardButton(text="⚙️ Персональные уведомления", callback_data="ux:alert:open")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _show_business(target: Message | CallbackQuery, page: int, state: FSMContext, *, refresh: bool = False) -> None:
    try:
        saved = None if refresh else (await state.get_data()).get("ux_business_ids")
        async with async_session_factory() as session:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            client = await require_active_client(session, target.from_user.id)
            profile = await load_manual_business_profile(
                session, client.id, limit=BUSINESS_PAGES * BUSINESS_PAGE_SIZE,
                selected_ids=tuple(saved) if saved is not None else None,
            )
    except PurchaseProfileAccessError as exc:
        raise SubscriptionAccessError(str(exc)) from exc
    except ProgrammingError as exc:
        # Проект может быть развёрнут с предыдущей схемой C1.1.
        if getattr(exc.orig, "sqlstate", None) not in {"42P01", "42703"}:
            raise
        message_text = "⭐ Подборка станет доступна после обновления бота. Пока можно воспользоваться поиском."
        keyboard = navigation_keyboard()
    else:
        await state.update_data(ux_business_ids=[entry.product.item_id for entry in profile.recommendations])
        message_text, keyboard = _business_view(profile, page)
    if isinstance(target, CallbackQuery):
        await _edit(target, message_text, keyboard)
    else:
        await target.answer(message_text, parse_mode="HTML", reply_markup=keyboard)


@router.callback_query(F.data.startswith("ux:business:"))
async def paginate_business(callback: CallbackQuery, state: FSMContext) -> None:
    if not _private_callback(callback):
        await callback.answer("Откройте подборку в личном чате", show_alert=True)
        return
    try:
        raw = callback.data.split(":", 2)[2]
        await _show_business(callback, 1 if raw == "refresh" else _business_page(raw), state,
                             refresh=raw == "refresh")
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)
    else:
        await state.set_state(None)
        await callback.answer()


def _personal_alert_view(preference: PersonalStockPreference | None) -> tuple[str, InlineKeyboardMarkup]:
    enabled = preference is not None and preference.enabled_since is not None
    status = INTERVAL_LABELS[preference.interval_hours] if enabled else "Выключены"
    message = (
        "⭐ <b>Персональные уведомления</b>\n\n"
        f"Сейчас — <b>{status}</b>.\n\n"
        "Бот сообщит, когда размеченный для вашего вида бизнеса товар появится в наличии на одном из складов.\n\n"
        "Выбор частоты включает персональные уведомления. Подписками на отдельные товары можно управлять в «Моих подписках»."
    )
    buttons = [[InlineKeyboardButton(
        text=("✓ " if enabled and preference.interval_hours == hours else "") + label,
        callback_data=f"ux:alert:{hours}",
    )] for hours, label in INTERVAL_LABELS.items()]
    if enabled:
        buttons.append([InlineKeyboardButton(text="🔕 Выключить", callback_data="ux:alert:off")])
    buttons.append([InlineKeyboardButton(text="◀️ К подборке", callback_data="ux:business:1")])
    return message, InlineKeyboardMarkup(inline_keyboard=buttons)


@router.callback_query(F.data.in_({"ux:alert:open", "ux:alert:24", "ux:alert:72", "ux:alert:off"}))
async def personal_alert_settings(callback: CallbackQuery) -> None:
    if not _private_callback(callback):
        await callback.answer("Настройки доступны в личном чате", show_alert=True)
        return
    action = callback.data.rsplit(":", 1)[1]
    try:
        async with async_session_factory.begin() as session:
            client = await require_active_client(session, callback.from_user.id)
            if action == "open":
                preference = await session.get(PersonalStockPreference, client.id)
            else:
                preference = await save_preference(session, client.id, None if action == "off" else int(action))
            message, keyboard = _personal_alert_view(preference)
    except SubscriptionAccessError:
        await callback.answer("Сначала подтвердите регистрацию: /start", show_alert=True)
        return
    except ProgrammingError as exc:
        if getattr(exc.orig, "sqlstate", None) != "42P01":
            raise
        await callback.answer("Настройки появятся после обновления бота", show_alert=True)
        return
    await callback.answer()
    # Открытие настроек из уведомления оставляет товар и кнопку карточки в исходном сообщении.
    if action == "open":
        await callback.message.answer(message, parse_mode="HTML", reply_markup=keyboard)
    else:
        await _edit(callback, message, keyboard)


async def _show_help(message: Message) -> None:
    await message.answer(
        "❓ <b>Как пользоваться ботом ЕЦЗ</b>\n\n"
        "🔎 <b>Найти товар</b> — напишите название, выберите позицию и посмотрите остатки.\n"
        "🔔 <b>Мои подписки</b> — появление товара и заметное снижение остатка на выбранном складе.\n"
        "⭐ <b>Для вашего бизнеса</b> — товары, вручную подобранные для вашего вида деятельности.\n"
        "🏬 <b>Склады</b> — информация об обновлении остатков.\n"
        "👤 <b>Мой профиль</b> — данные подтверждённой регистрации.\n"
        "📲 <b>ЕЦЗ для Android и iOS</b> — ссылки на приложение для оформления заказов.\n\n"
        "Покупка и резервирование товара выполняются не в этом боте, а в приложении.\n"
        "🛒 <b>Заявка на поставку</b> — заранее сообщите, что хотите купить, даже если товара пока нет.\n"
        "📋 <b>Мои заявки</b> — статус и отмена доступных заявок.\n\n"
        "Команды для быстрого доступа: /menu, /find, /subscriptions, /business, /start.",
        parse_mode="HTML", reply_markup=navigation_keyboard(),
    )


async def _dispatch_menu(message: Message, state: FSMContext) -> None:
    try:
        if message.text == BTN_BUSINESS:
            await _show_business(message, 1, state, refresh=True)
            await state.set_state(None)
            return
        await _check_access(message.from_user.id)
        if message.text == BTN_SEARCH:
            await _ask_search(message, state)
        elif message.text == BTN_SUBSCRIPTIONS:
            await state.set_state(None)
            await _show_subscriptions(message, 1)
        elif message.text == BTN_PROFILE:
            await state.set_state(None)
            await _show_profile(message)
        elif message.text in (BTN_WAREHOUSES, LEGACY_BTN_WAREHOUSES):
            await state.set_state(None)
            await _show_warehouses(message)
        elif message.text in (BTN_APP, BTN_APP_ANDROID, BTN_APP_IOS):
            await state.set_state(None)
            await _show_app(message)
        elif message.text == BTN_HELP:
            await state.set_state(None)
            await _show_help(message)
    except SubscriptionAccessError:
        await _send_error(message)


@router.message(StateFilter(None), F.text.in_(MENU_INPUTS))
async def menu_button(message: Message, state: FSMContext) -> None:
    if _private_message(message):
        await _dispatch_menu(message, state)


@router.message(StateFilter(None), F.text)
async def friendly_fallback(message: Message, state: FSMContext) -> None:
    """Любой пользовательский текст в приватном чате получает ответ.

    Непрефиксные фразы из 2..80 символов рассматриваются как запрос поиска;
    для неизвестных слеш-команд даём подсказку вместо молчания.
    """
    if not _private_message(message):
        return
    if getattr(message, "via_bot", None) is not None:
        return
    if message.text.startswith("/"):
        await message.answer("Не знаю такую команду. Нажмите кнопку меню или отправьте /menu.")
        return
    try:
        await _show_search(message, state, await normalize_message_search(message), 1)
    except SubscriptionAccessError:
        await _send_error(message)
    except ValueError:
        await message.answer("Выберите действие на клавиатуре или нажмите «🔎 Найти товар».", reply_markup=main_keyboard(is_admin(message.from_user.id)))
