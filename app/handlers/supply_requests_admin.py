"""Рабочее место сотрудника: новые заявки, статусы, экспорт для закупки."""
from __future__ import annotations

import html
import logging
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup, Message
from sqlalchemy import select

from app.core.security import is_admin
from app.db.database import async_session_factory
from app.models.client import Client
from app.models.supply_request import SupplyRequest
from app.services.supply_request_service import (
    STATUSES, TRANSITIONS, WAREHOUSES, RequestError, admin_transition,
    clean_note, export_csv, list_for_admin, validate_request_id,
)
from app.states.supply_request import SupplyRequestAdminStates
from app.ui.client import BTN_ADMIN_REQUESTS
from app.ui.formatting import format_msk, format_quantity

router = Router()


def esc(value: object) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def private_admin(event: Message | CallbackQuery) -> bool:
    user = event.from_user
    msg = event.message if isinstance(event, CallbackQuery) else event
    return bool(user and is_admin(user.id) and isinstance(msg, Message) and msg.chat.type == ChatType.PRIVATE)


def keyboard(*rows: list[Button]) -> Markup:
    return Markup(inline_keyboard=list(rows))


def home_keyboard() -> Markup:
    return keyboard(
        [Button(text="🆕 Новые заявки", callback_data="rqa:list:new:1")],
        [Button(text="🛠 В работе", callback_data="rqa:list:active:1")],
        [Button(text="✅ Завершённые", callback_data="rqa:list:closed:1")],
        [Button(text="📥 Экспорт открытых заявок CSV", callback_data="rqa:export")],
    )


def action_keyboard(req: SupplyRequest) -> Markup:
    labels = {"reviewing": "👀 Взять в работу", "planned": "📋 Внести в план",
              "ordered": "🚚 Заказано поставщику", "fulfilled": "✅ Поставка подтверждена",
              "declined": "❌ Отказать"}
    rows = [[Button(text=labels[status], callback_data=f"rqa:change:{req.id}:{status}")]
            for status in ["reviewing", "planned", "ordered", "fulfilled", "declined"]
            if status in TRANSITIONS[req.status]]
    rows += [[Button(text="📋 Список заявок", callback_data="rqa:home")]]
    return keyboard(*rows)


async def show_admin_list(target: Message | CallbackQuery, group: str, page: int) -> None:
    async with async_session_factory() as session:
        records = await list_for_admin(session, status_group=group, page=page)
    visible = records[:8]
    labels = {"new": "Новые", "active": "В работе", "closed": "Завершённые"}
    lines = [f"🗂 <b>Заявки на следующую поставку · {labels[group]}</b>",
             f"Страница {page}. Откройте заявку для обработки."]
    rows = []
    for req, client in visible:
        lines.append(f"№{req.id} · {esc(req.product_name[:58])}\n"
                     f"{format_quantity(req.quantity)} {esc(req.unit)} · {esc(STATUSES[req.status])} · "
                     f"{esc(client.organization_name or client.full_name or 'Клиент')}")
        rows.append([Button(text=f"№{req.id} · {req.product_name[:28]}", callback_data=f"rqa:view:{req.id}")])
    if not visible:
        lines.append("Заявок в этом разделе нет.")
    pager = []
    if page > 1:
        pager.append(Button(text="◀️", callback_data=f"rqa:list:{group}:{page-1}"))
    if len(records) > 8:
        pager.append(Button(text="▶️", callback_data=f"rqa:list:{group}:{page+1}"))
    if pager:
        rows.append(pager)
    rows.append([Button(text="⬅️ Разделы", callback_data="rqa:home")])
    msg = target.message if isinstance(target, CallbackQuery) else target
    await msg.answer("\n\n".join(lines), parse_mode="HTML", reply_markup=keyboard(*rows))


@router.message(Command("supply_requests"))
@router.message(F.text == BTN_ADMIN_REQUESTS)
async def admin_home(message: Message) -> None:
    if not private_admin(message):
        if message.chat.type == ChatType.PRIVATE:
            await message.answer("Этот раздел доступен только сотрудникам ЕЦЗ в личном чате.")
        return
    await message.answer("🗂 <b>Заявки клиентов для будущей закупки</b>\n\n"
                         "Здесь можно принять потребности в работу, включить их в план и "
                         "зафиксировать результат. Это не создание заказа в МойСклад.",
                         parse_mode="HTML", reply_markup=home_keyboard())


@router.callback_query(F.data == "rqa:home")
async def admin_home_callback(callback: CallbackQuery) -> None:
    if not private_admin(callback):
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    await callback.answer()
    await callback.message.answer("🗂 Заявки клиентов:", reply_markup=home_keyboard())


@router.callback_query(F.data.startswith("rqa:list:"))
async def admin_list_callback(callback: CallbackQuery) -> None:
    if not private_admin(callback):
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    try:
        _, _, group, page = callback.data.split(":")
        await show_admin_list(callback, group, int(page))
        await callback.answer()
    except (RequestError, ValueError, KeyError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data.startswith("rqa:view:"))
async def admin_detail(callback: CallbackQuery) -> None:
    if not private_admin(callback):
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    try:
        rid = validate_request_id(callback.data.rsplit(":", 1)[-1])
        async with async_session_factory() as session:
            result = await session.execute(select(SupplyRequest, Client).join(Client, Client.id == SupplyRequest.client_id)
                                           .where(SupplyRequest.id == rid))
            record = result.one_or_none()
        if record is None:
            await callback.answer("Заявка не найдена", show_alert=True)
            return
        req, client = record
        info = (
            f"🛒 <b>Заявка №{req.id}</b> · {esc(STATUSES[req.status])}\n\n"
            f"Товар: <b>{esc(req.product_name)}</b>\n"
            f"Количество: {format_quantity(req.quantity)} {esc(req.unit)}\n"
            f"Желаемый склад: {esc(WAREHOUSES[req.warehouse_code])}\n"
            f"Организация: {esc(client.organization_name or 'Не указана')}\n"
            f"Клиент: {esc(client.full_name or 'Не указано')}\n"
            f"Телефон: {esc(client.phone or 'Не указан')}\n"
            f"Комментарий клиента: {esc(req.comment or 'Нет')}\n"
            f"Комментарий сотрудника: {esc(req.staff_comment or 'Нет')}\n"
            f"Дата: {format_msk(req.created_at)}\n\n"
            "Статусы фиксируют работу сотрудника; они не меняют заказы и резервы МойСклад."
        )
        await callback.answer()
        await callback.message.answer(info, parse_mode="HTML", reply_markup=action_keyboard(req))
    except (RequestError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.callback_query(F.data.startswith("rqa:change:"))
async def ask_change(callback: CallbackQuery, state: FSMContext) -> None:
    if not private_admin(callback):
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    try:
        _, _, rid_raw, new_status = callback.data.split(":")
        rid = validate_request_id(rid_raw)
        async with async_session_factory() as session:
            req = await session.get(SupplyRequest, rid)
        if not req or new_status not in TRANSITIONS.get(req.status, ()):
            raise RequestError("Статус изменился. Обновите карточку")
        await callback.answer()
        if new_status == "declined":
            await state.set_state(SupplyRequestAdminStates.decline_reason)
            await state.update_data(rqa_id=rid)
            await callback.message.answer(
                "❌ Укажите причину отказа (10–500 символов). Она будет показана клиенту.\n"
                "Для отмены используйте /cancel_staff_request."
            )
        else:
            await callback.message.answer(
                f"Подтвердить изменение статуса заявки №{rid} на «{esc(STATUSES[new_status])}»?\n"
                "Клиент будет уведомлён об изменении, если Telegram доступен.",
                parse_mode="HTML", reply_markup=keyboard(
                    [Button(text="✅ Подтвердить", callback_data=f"rqa:ok:{rid}:{new_status}")],
                    [Button(text="↩️ Отмена", callback_data=f"rqa:view:{rid}")],
                ),
            )
    except (RequestError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)


async def perform_change(callback_or_message: Message | CallbackQuery, *, rid: int, new_status: str,
                         reason: str | None = None) -> None:
    sender = callback_or_message.from_user.id
    async with async_session_factory() as session:
        async with session.begin():
            req, owner_telegram_id = await admin_transition(
                session, admin_id=sender, request_id=rid, new_status=new_status, reason=reason,
            )
            product = req.product_name
    message = callback_or_message.message if isinstance(callback_or_message, CallbackQuery) else callback_or_message
    await message.answer(f"✅ Заявка №{rid}: {esc(STATUSES[new_status])}", parse_mode="HTML",
                         reply_markup=keyboard([Button(text="Открыть заявку", callback_data=f"rqa:view:{rid}")]))
    if owner_telegram_id:
        text = (f"🛒 <b>Обновление заявки №{rid}</b>\n\n"
                f"Товар: {esc(product)}\nНовый статус: <b>{esc(STATUSES[new_status])}</b>\n")
        if reason:
            text += f"Комментарий: {esc(reason)}\n"
        text += "\nЗаявка не резервирует товар. Сведения о готовности уточняйте у сотрудника ЕЦЗ."
        try:
            await callback_or_message.bot.send_message(owner_telegram_id, text, parse_mode="HTML")
        except TelegramAPIError:
            logging.warning("Изменён статус заявки №%s, но уведомление клиенту не доставлено", rid)


@router.callback_query(F.data.startswith("rqa:ok:"))
async def confirm_change(callback: CallbackQuery) -> None:
    if not private_admin(callback):
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    try:
        _, _, rid_raw, new_status = callback.data.split(":")
        if new_status == "declined":
            raise RequestError("Укажите причину отказа")
        await perform_change(callback, rid=validate_request_id(rid_raw), new_status=new_status)
        await callback.answer("Статус сохранён")
    except (RequestError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)


@router.message(SupplyRequestAdminStates.decline_reason, Command("cancel_staff_request"))
async def cancel_decline(message: Message, state: FSMContext) -> None:
    if private_admin(message):
        await state.clear()
        await message.answer("Отказ отменён, статус заявки не менялся.")


@router.message(SupplyRequestAdminStates.decline_reason, F.text)
async def receive_decline_reason(message: Message, state: FSMContext) -> None:
    if not private_admin(message):
        return
    try:
        reason = clean_note(message.text, required=True)
        data = await state.get_data()
        rid = validate_request_id(data.get("rqa_id"))
        await perform_change(message, rid=rid, new_status="declined", reason=reason)
        await state.clear()
    except (RequestError, ValueError) as exc:
        await message.answer(str(exc) + ". Для отмены: /cancel_staff_request")


@router.message(Command("supply_export"))
async def export_command(message: Message) -> None:
    if not private_admin(message):
        if message.chat.type == ChatType.PRIVATE:
            await message.answer("Доступно только сотрудникам ЕЦЗ")
        return
    await send_export(message)


@router.callback_query(F.data == "rqa:export")
async def export_callback(callback: CallbackQuery) -> None:
    if not private_admin(callback):
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    await callback.answer()
    await send_export(callback.message)


async def send_export(message: Message) -> None:
    # Только открытые заявки. Ограничение 5000 строк; если больше — нужно разбиение, без потерь.
    async with async_session_factory() as session:
        result = await session.execute(
            select(SupplyRequest, Client).join(Client, Client.id == SupplyRequest.client_id)
            .where(SupplyRequest.status.in_(("new", "reviewing", "planned", "ordered")))
            .order_by(SupplyRequest.created_at.asc(), SupplyRequest.id.asc()).limit(5001)
        )
        records = list(result.all())
    if len(records) > 5000:
        await message.answer("Открытых заявок больше 5000 — экспорт прерван, чтобы не потерять строки. Требуется постраничная выгрузка.")
        return
    data = export_csv(records)
    await message.answer_document(
        BufferedInputFile(data, filename=f"ecz_supply_requests_{datetime.now(timezone.utc):%Y%m%d}.csv"),
        caption=f"Открытые заявки на закупку: {len(records)}. Содержит данные клиентов — только для сотрудников ЕЦЗ.",
    )
