"""Клиентские заявки на следующую поставку (B1).

Только личные чаты и подтверждённые клиенты. В МойСклад ничего не записываем.
"""
from __future__ import annotations

import html
import logging
from secrets import token_hex
from uuid import UUID

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup, Message
from sqlalchemy import select

from app.core.config import settings
from app.db.database import async_session_factory
from app.models.stock import StockItem
from app.services.stock_subscription_service import require_active_client, SubscriptionAccessError
from app.services.stock_units_service import get_unit_labels, format_stock_unit
from app.services.supply_request_service import (
    CANCELLABLE, RequestError, STATUSES, WAREHOUSES, cancel_own, clean_name, clean_note,
    create_request, list_own, own_request, parse_quantity, validate_request_id,
)
from app.states.supply_request import SupplyRequestStates as S
from app.ui.client import BTN_REQUEST, BTN_MY_REQUESTS, MENU_INPUTS, main_keyboard
from app.ui.formatting import format_msk, format_quantity
from app.core.security import is_admin

router = Router()
CONFIRM_PREFIX = "rq:confirm:"
EXPIRED_CONFIRMATION = (
    "Кнопка устарела. Подтвердите заявку в последнем сообщении или проверьте «Мои заявки»."
)


def private_message(message: Message) -> bool:
    return bool(message.from_user and message.chat.type == ChatType.PRIVATE)


def private_callback(callback: CallbackQuery) -> bool:
    return bool(callback.from_user and isinstance(callback.message, Message)
                and callback.message.chat.type == ChatType.PRIVATE)


def esc(s: object) -> str:
    return html.escape(str(s if s is not None else ""), quote=False)


def keyboard(*rows: list[Button]) -> Markup:
    return Markup(inline_keyboard=list(rows))


def cancel_keyboard() -> Markup:
    return keyboard([Button(text="❌ Отменить заполнение", callback_data="rq:abort")])


def first_keyboard() -> Markup:
    return keyboard(
        [Button(text="🔎 Выбрать товар из каталога", callback_data="ux:search")],
        [Button(text="✍️ Товара нет в каталоге", callback_data="rq:custom")],
        [Button(text="📋 Мои заявки", callback_data="rq:list:1")],
        [Button(text="🏠 Главное меню", callback_data="ux:home")],
    )


def warehouses_keyboard() -> Markup:
    return keyboard(
        [Button(text=f"🏬 {WAREHOUSES['main']}", callback_data="rq:wh:main")],
        [Button(text=f"📍 {WAREHOUSES['sample']}", callback_data="rq:wh:sample")],
        [Button(text="❌ Отменить", callback_data="rq:abort")],
    )


def summary(data: dict) -> str:
    q = format_quantity(data["rq_quantity"])
    return (
        "🛒 <b>Проверьте заявку на следующую поставку</b>\n\n"
        f"Товар: <b>{esc(data.get('rq_name'))}</b>\n"
        f"Количество: <b>{q} {esc(data.get('rq_unit'))}</b>\n"
        f"Предпочтительный склад: {esc(WAREHOUSES.get(data.get('rq_warehouse')))}\n"
        f"Комментарий: {esc(data.get('rq_comment') or 'Нет')}\n\n"
        "⚠️ <b>Это запрос на закупку, а не оплаченный заказ или резерв.</b> "
        "Возможность и срок поставки подтвердит сотрудник ЕЦЗ."
    )


async def begin(message: Message, state: FSMContext, *, user_id: int, item_id: str | None = None) -> None:
    if not private_message(message):
        return
    try:
        async with async_session_factory() as session:
            await require_active_client(session, user_id)
            item = None
            unit = None
            if item_id is not None:
                item_id = str(UUID(item_id))
                item = await session.scalar(select(StockItem).where(StockItem.moysklad_id == item_id))
                if item is None:
                    raise RequestError("Товар уже отсутствует в каталоге. Начните новый поиск")
                labels = await get_unit_labels(session, [item_id])
                unit = format_stock_unit(labels.get(item_id))
        await state.clear()
        await state.update_data(rq_token=token_hex(16), rq_id=item_id, rq_name=item.name if item else None,
                                rq_recommended_unit=unit)
        if item:
            await message.answer(
                f"🛒 <b>Заявка на товар:</b> {esc(item.name)}\n\n"
                "На каком складе вы предпочитаете получить товар?",
                parse_mode="HTML", reply_markup=warehouses_keyboard(),
            )
        else:
            await message.answer(
                "🛒 <b>Заявка на следующую поставку</b>\n\n"
                "Можно запросить товар, которого нет в наличии или вообще нет в каталоге. "
                "Укажите название, количество и предпочтительный склад.\n\n"
                "Сначала выберите товар:", parse_mode="HTML", reply_markup=first_keyboard(),
            )
    except (ValueError, SubscriptionAccessError) as exc:
        await message.answer(f"Не удалось начать заявку: {esc(exc)}", parse_mode="HTML")


@router.message(Command("request"))
@router.message(StateFilter(None), F.text == BTN_REQUEST)
async def request_entry(message: Message, state: FSMContext) -> None:
    await begin(message, state, user_id=message.from_user.id)


@router.callback_query(F.data.startswith("rq:new:"))
async def from_catalog(callback: CallbackQuery, state: FSMContext) -> None:
    if not private_callback(callback):
        await callback.answer("Только личный чат", show_alert=True)
        return
    try:
        item_id = str(UUID(callback.data.split(":", 2)[2]))
    except (ValueError, IndexError):
        await callback.answer("Карточка устарела. Повторите поиск", show_alert=True)
        return
    await callback.answer()
    await begin(callback.message, state, user_id=callback.from_user.id, item_id=item_id)


@router.callback_query(F.data == "rq:custom")
async def custom_product(callback: CallbackQuery, state: FSMContext) -> None:
    if not private_callback(callback):
        await callback.answer("Только личный чат", show_alert=True)
        return
    data = await state.get_data()
    if not data.get("rq_token"):
        await callback.answer("Начните заявку заново", show_alert=True)
        return
    await state.update_data(rq_id=None, rq_name=None)
    await state.set_state(S.product_name)
    await callback.answer()
    await callback.message.answer("✍️ Введите название нужного товара (3–200 символов):", reply_markup=cancel_keyboard())


@router.message(StateFilter(S.product_name, S.quantity, S.comment, S.confirmation), F.text.in_(MENU_INPUTS))
async def request_menu_interrupt(message: Message, state: FSMContext) -> None:
    """Постоянное меню работает и во время заполнения заявки."""
    if not private_message(message):
        return
    await state.clear()
    if message.text == BTN_REQUEST:
        await begin(message, state, user_id=message.from_user.id)
    elif message.text == BTN_MY_REQUESTS:
        await show_list(message, 1)
    else:
        from app.handlers.client_ui import _dispatch_menu
        await _dispatch_menu(message, state)


@router.message(S.product_name, F.text)
async def receive_product_name(message: Message, state: FSMContext) -> None:
    if not private_message(message):
        return
    try:
        name = clean_name(message.text)
    except RequestError as exc:
        await message.answer(str(exc), reply_markup=cancel_keyboard())
        return
    await state.update_data(rq_name=name, rq_id=None)
    await state.set_state(None)
    await message.answer(f"Товар: <b>{esc(name)}</b>\n\nГде удобнее получить товар?",
                         parse_mode="HTML", reply_markup=warehouses_keyboard())


@router.callback_query(F.data.startswith("rq:wh:"))
async def choose_warehouse(callback: CallbackQuery, state: FSMContext) -> None:
    if not private_callback(callback):
        await callback.answer("Только личный чат", show_alert=True)
        return
    code = callback.data.rsplit(":", 1)[-1]
    data = await state.get_data()
    if code not in WAREHOUSES or not data.get("rq_token") or not data.get("rq_name"):
        await callback.answer("Срок действия кнопки истёк, начните новую заявку", show_alert=True)
        return
    await state.update_data(rq_warehouse=code)
    await state.set_state(S.quantity)
    await callback.answer()
    recommended = data.get("rq_recommended_unit")
    hint = f"\nЕдиница складского учёта: {esc(recommended)}." if recommended else ""
    await callback.message.answer(
        "📦 <b>Сколько товара вам потребуется?</b>\n"
        "Напишите число и единицу измерения, например: <code>12 шт</code>, "
        "<code>3 коробки</code> или <code>2,5 кг</code>." + hint,
        parse_mode="HTML", reply_markup=cancel_keyboard(),
    )


@router.message(S.quantity, F.text)
async def receive_quantity(message: Message, state: FSMContext) -> None:
    if not private_message(message):
        return
    try:
        qty, unit = parse_quantity(message.text)
    except RequestError as exc:
        await message.answer(str(exc), reply_markup=cancel_keyboard())
        return
    await state.update_data(rq_quantity=str(qty), rq_unit=unit)
    await state.set_state(S.comment)
    await message.answer(
        "💬 <b>Комментарий к заявке</b>\n\n"
        "Можете указать желаемую дату, упаковку или другие детали. "
        "Не обещаем конкретный срок до согласования.",
        parse_mode="HTML", reply_markup=keyboard(
            [Button(text="Пропустить", callback_data="rq:skip")],
            [Button(text="❌ Отменить", callback_data="rq:abort")],
        ),
    )


async def confirm_screen(message: Message, state: FSMContext, note: str | None) -> None:
    confirmation = token_hex(16)
    data = await state.update_data(rq_comment=note, rq_confirmation=confirmation)
    await state.set_state(S.confirmation)
    await message.answer(summary(data), parse_mode="HTML", reply_markup=keyboard(
        [Button(text="✅ Отправить заявку", callback_data=f"{CONFIRM_PREFIX}{confirmation}")],
        [Button(text="❌ Отменить", callback_data="rq:abort")],
    ))


@router.callback_query(S.comment, F.data == "rq:skip")
async def skip_comment(callback: CallbackQuery, state: FSMContext) -> None:
    if private_callback(callback):
        await callback.answer()
        await confirm_screen(callback.message, state, None)


@router.message(S.comment, F.text)
async def receive_comment(message: Message, state: FSMContext) -> None:
    if not private_message(message):
        return
    try:
        note = clean_note(message.text)
    except RequestError as exc:
        await message.answer(str(exc), reply_markup=cancel_keyboard())
        return
    await confirm_screen(message, state, note)


@router.callback_query(S.confirmation, F.data.startswith(CONFIRM_PREFIX))
async def confirm_request(callback: CallbackQuery, state: FSMContext) -> None:
    if not private_callback(callback):
        await callback.answer("Только личный чат", show_alert=True)
        return
    data = await state.get_data()
    confirmation = data.get("rq_confirmation")
    if not confirmation or callback.data != f"{CONFIRM_PREFIX}{confirmation}":
        await callback.answer(EXPIRED_CONFIRMATION, show_alert=True)
        return
    try:
        qty, unit = parse_quantity(f"{data['rq_quantity']} {data['rq_unit']}")
        async with async_session_factory() as session:
            async with session.begin():
                request_id, created = await create_request(
                    session, telegram_id=callback.from_user.id, product_name=data["rq_name"],
                    warehouse_code=data["rq_warehouse"], quantity=qty, unit=unit,
                    comment=data.get("rq_comment"), token=data["rq_token"],
                    moysklad_id=data.get("rq_id"),
                )
    except (KeyError, RequestError, SubscriptionAccessError, ValueError) as exc:
        await callback.answer(f"Не удалось отправить заявку: {exc}", show_alert=True)
        return
    await state.clear()
    await callback.answer("Заявка сохранена" if created else "Такая заявка уже есть")
    await callback.message.answer(
        f"✅ <b>Заявка №{request_id} {'принята' if created else 'уже существует'}</b>\n\n"
        "Мы зарегистрировали вашу потребность. Сотрудник проверит возможность закупки. "
        "Заявка не резервирует товар и не гарантирует поставку.",
        parse_mode="HTML", reply_markup=keyboard(
            [Button(text="📋 Мои заявки", callback_data="rq:list:1")],
            [Button(text="🏠 Главное меню", callback_data="ux:home")],
        ),
    )
    if created:
        for admin_id in settings.admin_ids:
            try:
                await callback.bot.send_message(admin_id,
                    f"🛒 Новая заявка №{request_id} на закупку от клиента {callback.from_user.id}.\n"
                    "Откройте /supply_requests для обработки.")
            except TelegramAPIError:
                logging.warning("Не удалось оповестить сотрудника %s о заявке №%s", admin_id, request_id)


@router.callback_query(F.data == "rq:abort")
@router.message(Command("cancel_request"))
async def abort_request(event: Message | CallbackQuery, state: FSMContext) -> None:
    if isinstance(event, CallbackQuery) and not private_callback(event):
        await event.answer("Только личный чат", show_alert=True)
        return
    if isinstance(event, Message) and not private_message(event):
        return
    await state.clear()
    if isinstance(event, CallbackQuery):
        await event.answer("Заполнение отменено")
        if private_callback(event):
            await event.message.answer("Заявка не отправлена. Вернитесь в меню или начните заново.",
                                       reply_markup=main_keyboard(is_admin(event.from_user.id)))
    elif private_message(event):
        await event.answer("Заполнение отменено.", reply_markup=main_keyboard(is_admin(event.from_user.id)))


async def show_list(target: Message | CallbackQuery, page: int) -> None:
    if not 1 <= page <= 100:
        raise RequestError("Неверный номер страницы")
    async with async_session_factory() as session:
        entries = await list_own(session, target.from_user.id, page=page)
    has_next = len(entries) > 6
    rows = []
    lines = [f"📋 <b>Мои заявки на поставку · страница {page}</b>",
             "Заявка — запрос для планирования закупок, не резерв и не заказ.\n"]
    for req in entries[:6]:
        lines.append(f"<b>№{req.id}</b> · {esc(req.product_name[:65])}\n"
                     f"{format_quantity(req.quantity)} {esc(req.unit)} · {esc(STATUSES[req.status])}")
        rows.append([Button(text=f"Открыть №{req.id} · {req.product_name[:24]}", callback_data=f"rq:view:{req.id}")])
    if not entries:
        lines.append("Пока нет заявок. Вы можете оставить первую заявку.")
    pager = []
    if page > 1:
        pager.append(Button(text="◀️ Назад", callback_data=f"rq:list:{page - 1}"))
    if has_next:
        pager.append(Button(text="Вперёд ▶️", callback_data=f"rq:list:{page + 1}"))
    if pager:
        rows.append(pager)
    rows += [[Button(text="➕ Новая заявка", callback_data="rq:entry")],
             [Button(text="🏠 Главное меню", callback_data="ux:home")]]
    if isinstance(target, CallbackQuery):
        await target.message.answer("\n\n".join(lines), parse_mode="HTML", reply_markup=keyboard(*rows))
    else:
        await target.answer("\n\n".join(lines), parse_mode="HTML", reply_markup=keyboard(*rows))


@router.message(Command("my_requests"))
@router.message(StateFilter(None), F.text == BTN_MY_REQUESTS)
async def own_list(message: Message, state: FSMContext) -> None:
    if not private_message(message):
        return
    await state.clear()
    try:
        await show_list(message, 1)
    except SubscriptionAccessError:
        await message.answer("Сначала подтвердите регистрацию: /start")


@router.callback_query(F.data.startswith("rq:list:"))
async def own_list_callback(callback: CallbackQuery) -> None:
    if not private_callback(callback):
        await callback.answer("Только личный чат", show_alert=True)
        return
    try:
        await show_list(callback, int(callback.data.rsplit(":", 1)[-1]))
        await callback.answer()
    except (ValueError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data == "rq:entry")
async def entry_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if private_callback(callback):
        await callback.answer()
        await begin(callback.message, state, user_id=callback.from_user.id)


@router.callback_query(F.data.startswith("rq:view:"))
async def own_detail(callback: CallbackQuery) -> None:
    if not private_callback(callback):
        await callback.answer("Только личный чат", show_alert=True)
        return
    try:
        rid = validate_request_id(callback.data.rsplit(":", 1)[-1])
        async with async_session_factory() as session:
            req = await own_request(session, telegram_id=callback.from_user.id, request_id=rid)
        if req is None:
            await callback.answer("Заявка не найдена", show_alert=True)
            return
        lines = [f"🛒 <b>Заявка №{req.id}</b>", f"Товар: <b>{esc(req.product_name)}</b>",
                 f"Количество: {format_quantity(req.quantity)} {esc(req.unit)}",
                 f"Склад: {esc(WAREHOUSES[req.warehouse_code])}",
                 f"Статус: {esc(STATUSES[req.status])}",
                 f"Создана: {format_msk(req.created_at)}",
                 f"Ваш комментарий: {esc(req.comment or 'Нет')}"]
        if req.staff_comment:
            lines.append(f"Ответ сотрудника: {esc(req.staff_comment)}")
        lines.append("\n⚠️ Заявка не гарантирует поставку и не создаёт резерв.")
        rows = []
        if req.status in CANCELLABLE:
            rows.append([Button(text="🚫 Отменить заявку", callback_data=f"rq:cancel:{rid}")])
        rows.append([Button(text="📋 Мои заявки", callback_data="rq:list:1")])
        await callback.message.answer("\n".join(lines), parse_mode="HTML", reply_markup=keyboard(*rows))
        await callback.answer()
    except (RequestError, SubscriptionAccessError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data.startswith("rq:cancel:"))
async def ask_cancel(callback: CallbackQuery) -> None:
    if not private_callback(callback):
        await callback.answer("Только личный чат", show_alert=True)
        return
    try:
        rid = validate_request_id(callback.data.rsplit(":", 1)[-1])
        async with async_session_factory() as session:
            req = await own_request(session, telegram_id=callback.from_user.id, request_id=rid)
        if req is None or req.status not in CANCELLABLE:
            await callback.answer("Эту заявку уже нельзя отменить", show_alert=True)
            return
        await callback.answer()
        await callback.message.answer(f"Отменить заявку №{rid}?", reply_markup=keyboard(
            [Button(text="🚫 Да, отменить", callback_data=f"rq:yes_cancel:{rid}")],
            [Button(text="↩️ Оставить заявку", callback_data=f"rq:view:{rid}")],
        ))
    except (RequestError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data.startswith("rq:yes_cancel:"))
async def confirm_cancel(callback: CallbackQuery) -> None:
    if not private_callback(callback):
        await callback.answer("Только личный чат", show_alert=True)
        return
    try:
        rid = validate_request_id(callback.data.rsplit(":", 2)[-1])
        async with async_session_factory() as session:
            async with session.begin():
                req, done = await cancel_own(session, telegram_id=callback.from_user.id, request_id=rid)
        if not done:
            await callback.answer("Отмена невозможна: статус уже изменился", show_alert=True)
            return
        await callback.answer("Заявка отменена")
        await callback.message.answer(f"🚫 Заявка №{rid} отменена.", reply_markup=keyboard(
            [Button(text="📋 Мои заявки", callback_data="rq:list:1")],
        ))
        for admin_id in settings.admin_ids:
            try:
                await callback.bot.send_message(admin_id, f"🚫 Клиент отменил заявку №{rid}. Проверьте план закупки: /supply_requests")
            except TelegramAPIError:
                logging.warning("Не удалось уведомить сотрудника об отмене заявки №%s", rid)
    except (RequestError, SubscriptionAccessError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query((F.data == "rq:confirm") | F.data.startswith(CONFIRM_PREFIX))
async def stale_confirm(callback: CallbackQuery) -> None:
    await callback.answer(EXPIRED_CONFIRMATION, show_alert=True)
