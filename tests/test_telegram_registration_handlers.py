"""Тесты обработчиков пользовательской регистрации Telegram.

Не вызывают Telegram API, МойСклад или PostgreSQL: запросы и сообщения
подменены. Запуск из корня проекта: python run_tests.py -v
"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.handlers import registration as registration_handlers
from app.handlers import start as start_handlers
from app.states.registration import RegistrationStates


class FakeFSM:
    """Минимальная модель FSM: данные и состояние остаются между шагами."""

    def __init__(self, data=None):
        self.data = dict(data or {})
        self.current_state = None
        self.clear_count = 0

    async def update_data(self, **kwargs):
        self.data.update(kwargs)
        return self.data.copy()

    async def set_state(self, state):
        self.current_state = state

    async def get_data(self):
        return self.data.copy()

    async def clear(self):
        self.data.clear()
        self.current_state = None
        self.clear_count += 1


def fake_message(text=None, *, user_id=543210, contact=None):
    return SimpleNamespace(
        text=text,
        contact=contact,
        from_user=SimpleNamespace(id=user_id),
        answer=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    )


def fake_callback(data, *, user_id=543210):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=fake_message(user_id=user_id),
        answer=AsyncMock(),
    )


def fake_session_factory():
    """Контекстные менеджеры session и session.begin без подключения к БД."""
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = transaction
    return session, MagicMock(return_value=session)


FULL_DATA = {
    "full_name": "Иван Иванов",
    "phone": "+79991234567",
    "business_type": "Кофейня",
    "organization_name": "Кофейня Уют",
}


class TelegramRegistrationHandlersTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_can_identify_private_media_channel_from_forward(self):
        message = fake_message(user_id=543210)
        message.reply_to_message = SimpleNamespace(forward_origin=SimpleNamespace(
            chat=SimpleNamespace(id=-1001234567890, type="channel")))
        with patch.object(start_handlers, "is_admin", return_value=True):
            await start_handlers.media_channel_id(message)
        message.answer.assert_awaited_once_with("TELEGRAM_MEDIA_CHAT_ID=-1001234567890")

    async def test_old_product_start_link_opens_card_without_welcome_and_extra_button(self):
        from uuid import UUID
        item_id = str(UUID(int=100))
        message = fake_message(user_id=543210)
        message.bot = SimpleNamespace()
        state = FakeFSM()
        session, factory = fake_session_factory()
        card = SimpleNamespace(image=None)
        with patch.object(start_handlers, "async_session_factory", factory), \
                patch.object(start_handlers, "start_registration", AsyncMock(
                    return_value=SimpleNamespace(registration_status="active"))), \
                patch("app.services.product_card_service.load_product_card", AsyncMock(return_value=card)) as load, \
                patch("app.handlers.client_ui.render_item_card", return_value=("Карточка", "кнопки")), \
                patch("app.ui.product_card.send_product_card", AsyncMock()) as send:
            await start_handlers.command_start(
                message, state, SimpleNamespace(args=f"item_{item_id}"))
        load.assert_awaited_once_with(543210, item_id, detailed_stock=True)
        send.assert_awaited_once_with(message.bot, 543210, "Карточка", "кнопки", None,
                                      item_id=item_id)
        message.answer.assert_not_awaited()

    async def test_01_start_responds_to_each_registration_status(self):
        cases = (
            ("pending", "Шаг 1 из 4", RegistrationStates.full_name),
            ("awaiting_verification", "ожидает проверки", None),
            ("active", "регистрация подтверждена", None),
            ("rejected", "не была подтверждена", None),
        )
        for status, expected_text, expected_state in cases:
            with self.subTest(status=status):
                message = fake_message()
                state = FakeFSM({"obsolete": "data"})
                session, factory = fake_session_factory()
                with (
                    patch.object(start_handlers, "async_session_factory", factory),
                    patch.object(
                        start_handlers,
                        "start_registration",
                        new_callable=AsyncMock,
                        return_value=SimpleNamespace(registration_status=status),
                    ) as service,
                ):
                    await start_handlers.command_start(message, state)
                service.assert_awaited_once_with(session=session, telegram_id=543210)
                message.answer.assert_awaited_once()
                self.assertIn(expected_text, message.answer.await_args.args[0])
                self.assertEqual(state.current_state, expected_state)
                self.assertEqual(state.data, {})

    async def test_02_full_name_moves_to_phone(self):
        message = fake_message("  Иван Иванов  ")
        state = FakeFSM()
        await registration_handlers.process_full_name(message, state)
        self.assertEqual(state.data["full_name"], "Иван Иванов")
        self.assertEqual(state.current_state, RegistrationStates.phone)
        self.assertIn("Шаг 2 из 4", message.answer.await_args.args[0])

    async def test_03_command_is_not_accepted_as_name(self):
        message = fake_message("/start")
        state = FakeFSM()
        await registration_handlers.process_full_name(message, state)
        self.assertEqual(state.data, {})
        self.assertIsNone(state.current_state)
        message.answer.assert_awaited_once()

    async def test_04_own_contact_moves_to_business_type(self):
        message = fake_message(
            contact=SimpleNamespace(user_id=543210, phone_number="+7 (999) 123-45-67")
        )
        state = FakeFSM({"full_name": "Иван Иванов"})
        await registration_handlers.process_phone(message, state)
        self.assertEqual(state.data["phone"], "+79991234567")
        self.assertEqual(state.current_state, RegistrationStates.business_type)
        self.assertEqual(message.answer.await_count, 2)

    async def test_05_other_person_contact_is_rejected(self):
        message = fake_message(
            contact=SimpleNamespace(user_id=123456, phone_number="+79991234567")
        )
        state = FakeFSM({"full_name": "Иван Иванов"})
        await registration_handlers.process_phone(message, state)
        self.assertNotIn("phone", state.data)
        self.assertIsNone(state.current_state)
        self.assertIn("именно свой", message.answer.await_args.args[0])

    async def test_06_business_type_is_stored(self):
        callback = fake_callback("business_type:coffee_shop")
        state = FakeFSM({"phone": "+79991234567"})
        # Прямой вызов обработчика: имитируем Telegram Message только для isinstance.
        with patch.object(registration_handlers, "Message", SimpleNamespace):
            await registration_handlers.process_business_type(callback, state)
        self.assertEqual(state.data["business_type"], "Кофейня")
        self.assertEqual(state.current_state, RegistrationStates.organization_name)
        callback.answer.assert_awaited_once()
        self.assertIn("Шаг 4 из 4", callback.message.answer.await_args.args[0])

    async def test_07_unknown_business_type_is_rejected(self):
        callback = fake_callback("business_type:unknown")
        state = FakeFSM()
        await registration_handlers.process_business_type(callback, state)
        self.assertEqual(state.data, {})
        self.assertIsNone(state.current_state)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_08_organization_name_prepares_confirmation(self):
        message = fake_message("  Кофейня   Уют  ")
        state = FakeFSM({k: v for k, v in FULL_DATA.items() if k != "organization_name"})
        await registration_handlers.process_organization_name(message, state)
        self.assertEqual(state.data["organization_name"], "Кофейня Уют")
        self.assertEqual(state.current_state, RegistrationStates.confirmation)
        preview = message.answer.await_args.args[0]
        for value in FULL_DATA.values():
            self.assertIn(value, preview)
        self.assertEqual(
            message.answer.await_args.kwargs["reply_markup"],
            registration_handlers.confirmation_keyboard,
        )

    async def test_09_invalid_organization_name_does_not_advance(self):
        message = fake_message("/applications")
        state = FakeFSM({"full_name": "Иван Иванов"})
        await registration_handlers.process_organization_name(message, state)
        self.assertNotIn("organization_name", state.data)
        self.assertIsNone(state.current_state)
        message.answer.assert_awaited_once()

    async def test_10_missing_fields_cannot_submit(self):
        callback = fake_callback("registration:confirm")
        state = FakeFSM({"full_name": "Иван Иванов"})
        with (
            patch.object(registration_handlers, "Message", SimpleNamespace),
            patch.object(registration_handlers, "async_session_factory") as factory,
        ):
            await registration_handlers.confirm_registration(callback, state)
        factory.assert_not_called()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.assertEqual(state.data, {"full_name": "Иван Иванов"})

    async def test_11_successful_confirmation_saves_application(self):
        callback = fake_callback("registration:confirm")
        state = FakeFSM(FULL_DATA)
        session, factory = fake_session_factory()
        with (
            patch.object(registration_handlers, "Message", SimpleNamespace),
            patch.object(registration_handlers, "async_session_factory", factory),
            patch.object(
                registration_handlers,
                "submit_registration",
                new_callable=AsyncMock,
                return_value=SimpleNamespace(id=77),
            ) as service,
        ):
            await registration_handlers.confirm_registration(callback, state)
        service.assert_awaited_once_with(
            session=session,
            telegram_id=543210,
            **FULL_DATA,
        )
        self.assertEqual(state.data, {})
        self.assertEqual(state.clear_count, 1)
        self.assertIn("Номер регистрации: 77", callback.message.answer.await_args.args[0])
        callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)

    async def test_12_service_rejection_keeps_data_for_correction(self):
        callback = fake_callback("registration:confirm")
        state = FakeFSM(FULL_DATA)
        _, factory = fake_session_factory()
        with (
            patch.object(registration_handlers, "Message", SimpleNamespace),
            patch.object(registration_handlers, "async_session_factory", factory),
            patch.object(
                registration_handlers,
                "submit_registration",
                new_callable=AsyncMock,
                side_effect=ValueError("Регистрация уже обработана"),
            ),
        ):
            await registration_handlers.confirm_registration(callback, state)
        self.assertEqual(state.data, FULL_DATA)
        self.assertEqual(state.clear_count, 0)
        self.assertIn("Регистрация уже обработана", callback.answer.await_args.args[0])
        callback.message.answer.assert_not_awaited()

    async def test_13_restart_clears_form_and_returns_to_first_step(self):
        callback = fake_callback("registration:restart")
        state = FakeFSM(FULL_DATA)
        with patch.object(registration_handlers, "Message", SimpleNamespace):
            await registration_handlers.restart_registration(callback, state)
        self.assertEqual(state.data, {})
        self.assertEqual(state.clear_count, 1)
        self.assertEqual(state.current_state, RegistrationStates.full_name)
        self.assertIn("Шаг 1 из 4", callback.message.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
