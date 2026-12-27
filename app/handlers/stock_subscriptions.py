"""Telegram: поиск и подписки на товар ОТДЕЛЬНО по Основному / Образцовому складу."""
from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.db.database import async_session_factory
from app.models.stock_warehouse import WAREHOUSE_NAMES, WAREHOUSE_CODES
from app.services.stock_subscription_service import (
    LIST_LIMIT, SubscriptionAccessError, add_subscription, find_items,
    get_warehouse_quantities, list_subscriptions, parse_stock_id, remove_subscription,
    require_active_client, validate_warehouse, warehouse_snapshot_ready,
)
from app.ui.formatting import format_quantity

router = Router()


def _private_user(message: Message) -> int | None:
    if message.chat.type != ChatType.PRIVATE or message.from_user is None:
        return None
    return message.from_user.id


def _short_name(name: str, limit: int = 45) -> str:
    return name if len(name) <= limit else name[:limit - 1] + "…"


def _cb_data(prefix: str, code: str, item_id: str) -> str:
    return f"{prefix}:{code}:{item_id}"


def _parse_cb(data: str | None, prefix: str) -> tuple[str, str]:
    if not isinstance(data, str) or not data.startswith(prefix + ":"):
        raise ValueError("Некорректные данные кнопки")
    parts = data.split(":")
    if len(parts) != 4:
        raise ValueError("Кнопка устарела. Выполните поиск через /find заново")
    code = validate_warehouse(parts[2])
    item_id = parse_stock_id(parts[3])
    return code, item_id


@router.message(Command("find"))
async def command_find(message: Message):
    telegram_id = _private_user(message)
    if telegram_id is None:
        return
    query = (message.text or "").partition(" ")[2].strip()
    if not query:
        await message.answer("Поиск товаров: /find моцарелла\nВведите минимум 2 символа.")
        return
    async with async_session_factory() as session:
        try:
            await require_active_client(session, telegram_id)
            if not await warehouse_snapshot_ready(session):
                await message.answer("Остатки по двум складам ещё загружаются. Попробуйте позже.")
                return
            items = await find_items(session, query)
            values = await get_warehouse_quantities(session, [item.moysklad_id for item in items])
        except SubscriptionAccessError:
            await message.answer("Подписки доступны после подтверждения регистрации. Отправьте /start.")
            return
        except ValueError as error:
            await message.answer(str(error))
            return

    if not items:
        await message.answer("Товары не найдены. Попробуйте другое название или артикул.")
        return
    lines = [f"🔎 Результаты для «{query}»: (до 8 товаров)", ""]
    buttons = []
    for i, item in enumerate(items, 1):
        main = format_quantity(values.get((item.moysklad_id, "main"), 0))
        sample = format_quantity(values.get((item.moysklad_id, "sample"), 0))
        lines.append(
            f"{i}. {_short_name(item.name, 115)}\n"
            f"   🏬 {WAREHOUSE_NAMES['main']}: {main} ед. учёта\n"
            f"   📍 {WAREHOUSE_NAMES['sample']}: {sample} ед. учёта"
        )
        buttons.append([
            InlineKeyboardButton(text=f"🔔 {WAREHOUSE_NAMES['main']} · {i}", callback_data=_cb_data("sub:add", "main", item.moysklad_id)),
            InlineKeyboardButton(text=f"🔔 {WAREHOUSE_NAMES['sample']} · {i}", callback_data=_cb_data("sub:add", "sample", item.moysklad_id)),
        ])
    lines.append("\nПодпишитесь на нужный склад. Уведомления придут при появлении товара именно в этой точке.")
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.message(Command("subscriptions"))
async def command_subscriptions(message: Message):
    telegram_id = _private_user(message)
    if telegram_id is None:
        return
    page_text = (message.text or "").partition(" ")[2].strip()
    try:
        page = int(page_text) if page_text else 1
    except ValueError:
        await message.answer("Номер страницы: /subscriptions 2")
        return
    async with async_session_factory() as session:
        try:
            entries = await list_subscriptions(session, telegram_id, page=page)
            ready = await warehouse_snapshot_ready(session)
            values = await get_warehouse_quantities(session, [item.moysklad_id for _, item in entries]) if ready else {}
        except ValueError:
            await message.answer("Номер страницы должен быть от 1 до 200")
            return
        except SubscriptionAccessError:
            await message.answer("Подписки доступны после подтверждения регистрации. Отправьте /start.")
            return

    if not entries:
        await message.answer("Подписок на этой странице нет. Найдите товар через /find молоко.")
        return
    lines = [f"🔔 Ваши подписки (страница {page}):", ""]
    buttons = []
    for index, (sub, item) in enumerate(entries[:LIST_LIMIT], 1):
        number = (page - 1) * LIST_LIMIT + index
        warehouse_name = WAREHOUSE_NAMES.get(sub.warehouse_code, "Неизвестный склад")
        quantity = (
            f"{format_quantity(values.get((item.moysklad_id, sub.warehouse_code), 0))} ед. учёта"
            if ready else "данные загружаются"
        )
        lines.append(f"{number}. {_short_name(item.name, 100)}\n   📍 {warehouse_name} — {quantity}")
        buttons.append([InlineKeyboardButton(
            text=f"🔕 Убрать {number}. {_short_name(warehouse_name, 16)}",
            callback_data=_cb_data("sub:del", sub.warehouse_code, item.moysklad_id),
        )])
    if page > 1:
        lines.append(f"Предыдущая страница: /subscriptions {page - 1}")
    if len(entries) > LIST_LIMIT:
        lines.append(f"Следующая страница: /subscriptions {page + 1}")
    await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("sub:add:"))
async def callback_add_subscription(callback: CallbackQuery):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Действие доступно только в личном чате", show_alert=True)
        return
    try:
        code, item_id = _parse_cb(callback.data, "sub:add")
        async with async_session_factory() as session:
            async with session.begin():
                await require_active_client(session, callback.from_user.id)
                if not await warehouse_snapshot_ready(session):
                    raise ValueError("Остатки складов ещё загружаются")
                added = await add_subscription(session, callback.from_user.id, item_id, warehouse_code=code)
    except (SubscriptionAccessError, ValueError) as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer(
        ("Подписка добавлена: " if added else "Вы уже подписаны: ") + WAREHOUSE_NAMES[code], show_alert=True
    )


@router.callback_query(F.data.startswith("sub:del:"))
async def callback_remove_subscription(callback: CallbackQuery):
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Действие доступно только в личном чате", show_alert=True)
        return
    try:
        code, item_id = _parse_cb(callback.data, "sub:del")
        async with async_session_factory() as session:
            async with session.begin():
                deleted = await remove_subscription(session, callback.from_user.id, item_id, warehouse_code=code)
    except (SubscriptionAccessError, ValueError) as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer("Подписка удалена. Обновите /subscriptions" if deleted else "Подписка уже удалена", show_alert=True)
