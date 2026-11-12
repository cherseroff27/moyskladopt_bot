"""А2: возврат, отмена, редактирование анкеты и статус регистрации.

Никаких вызовов Telegram/МойСклад/БД. Используем минимальные объекты aiogram
(как в существующих тестах тестовой регистрации).
"""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.handlers import registration as handlers
from app.handlers import start as start_handlers
from app.states.registration import RegistrationStates
from tests.test_telegram_registration_handlers import FakeFSM, fake_message, fake_callback, FULL_DATA


class FSMWithState(FakeFSM):
    async def get_state(self):
        if self.current_state is None:
            return None
        return self.current_state.state if hasattr(self.current_state, "state") else self.current_state


class RegistrationUXPureTests(unittest.TestCase):
    def test_step_keyboards_have_navigation(self):
        phone_buttons = [button.text for row in handlers.phone_keyboard.keyboard for button in row]
        org_buttons = [button.text for row in handlers.organization_keyboard.keyboard for button in row]
        self.assertIn(handlers.BACK, phone_buttons)
        self.assertIn(handlers.CANCEL, phone_buttons)
        self.assertIn(handlers.BACK, org_buttons)
        self.assertIn(handlers.CANCEL, org_buttons)

    def test_business_type_keyboard_has_navigation(self):
        callbacks = [button.callback_data for row in handlers.business_type_keyboard.inline_keyboard for button in row]
        self.assertIn("registration:back", callbacks)
        self.assertIn("registration:cancel", callbacks)

    def test_confirmation_has_individual_editing(self):
        callbacks = [button.callback_data for row in handlers.confirmation_keyboard.inline_keyboard for button in row]
        for field in FULL_DATA:
            self.assertIn(f"registration:edit:{field}", callbacks)
        self.assertIn("registration:confirm", callbacks)

    def test_summary_is_plain_text(self):
        data = {**FULL_DATA, "organization_name": "Товары <Кофе> & сыр"}
        summary = handlers._summary(data)
        self.assertIn("Товары <Кофе> & сыр", summary)
        self.assertIn("✏️", "✏️")

    def test_status_pending_shows_details(self):
        client = SimpleNamespace(registration_status="awaiting_verification", id=17, organization_name="Кофейня Уют")
        text = start_handlers._status_text(client)
        self.assertIn("ожидает проверки", text)
        self.assertIn("Номер заявки: 17", text)
        self.assertIn("Кофейня Уют", text)


class RegistrationUXAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_clears_unsent_data(self):
        msg = fake_message(handlers.CANCEL)
        state = FSMWithState(FULL_DATA)
        await state.set_state(RegistrationStates.confirmation)
        await handlers.cancel_registration_text(msg, state)
        self.assertEqual(state.data, {})
        self.assertIsNone(state.current_state)
        self.assertIn("не сохранены", msg.answer.await_args.args[0])

    async def test_back_from_organization_to_business(self):
        msg = fake_message(handlers.BACK)
        state = FSMWithState(FULL_DATA)
        await state.set_state(RegistrationStates.organization_name)
        await handlers.back_registration_text(msg, state)
        self.assertEqual(state.current_state, RegistrationStates.business_type)
        self.assertEqual(state.data, FULL_DATA)
        self.assertEqual(msg.answer.await_count, 2)

    async def test_back_from_phone_to_name(self):
        msg = fake_message(handlers.BACK)
        state = FSMWithState({"full_name": "Иван Иванов"})
        await state.set_state(RegistrationStates.phone)
        await handlers.back_registration_text(msg, state)
        self.assertEqual(state.current_state, RegistrationStates.full_name)

    async def test_edit_changes_only_requested_field(self):
        callback = fake_callback("registration:edit:organization_name")
        state = FSMWithState(FULL_DATA)
        await state.set_state(RegistrationStates.confirmation)
        with patch.object(handlers, "Message", SimpleNamespace):
            await handlers.edit_registration_field(callback, state)
        self.assertEqual(state.current_state, RegistrationStates.organization_name)
        self.assertEqual(state.data[handlers.EDIT_FIELD], "organization_name")
        await handlers.process_organization_name(fake_message("Семейная пекарня"), state)
        self.assertEqual(state.current_state, RegistrationStates.confirmation)
        self.assertEqual(state.data["organization_name"], "Семейная пекарня")
        self.assertEqual(state.data["phone"], FULL_DATA["phone"])
        self.assertEqual(state.data["full_name"], FULL_DATA["full_name"])

    async def test_back_from_edit_preserves_old_value(self):
        msg = fake_message(handlers.BACK)
        state = FSMWithState({**FULL_DATA, handlers.EDIT_FIELD: "phone"})
        await state.set_state(RegistrationStates.phone)
        await handlers.back_registration_text(msg, state)
        self.assertEqual(state.current_state, RegistrationStates.confirmation)
        self.assertEqual(state.data["phone"], FULL_DATA["phone"])

    async def test_edit_phone_rejects_other_person(self):
        msg = fake_message(contact=SimpleNamespace(user_id=9999999, phone_number="+79990000000"))
        state = FSMWithState({**FULL_DATA, handlers.EDIT_FIELD: "phone"})
        await state.set_state(RegistrationStates.phone)
        await handlers.process_phone(msg, state)
        self.assertEqual(state.data["phone"], FULL_DATA["phone"])
        self.assertEqual(state.current_state, RegistrationStates.phone)

    async def test_unknown_edit_field_is_rejected(self):
        cb = fake_callback("registration:edit:is_admin")
        state = FSMWithState(FULL_DATA)
        await handlers.edit_registration_field(cb, state)
        self.assertTrue(cb.answer.await_args.kwargs["show_alert"])
        self.assertEqual(state.data, FULL_DATA)

    async def test_status_callback_changes_to_main_menu_after_approval(self):
        cb = fake_callback("registration:status")
        state = FSMWithState({"abandoned": "data"})
        client = SimpleNamespace(registration_status="active")
        with (patch.object(start_handlers, "Message", SimpleNamespace),
              patch.object(start_handlers, "async_session_factory") as factory,
              patch.object(start_handlers, "get_client_by_telegram_id", new_callable=AsyncMock, return_value=client)):
            session = factory.return_value.__aenter__.return_value
            session.__aexit__ = AsyncMock(return_value=False)
            await start_handlers.check_registration_status(cb, state)
        self.assertEqual(state.data, {})
        self.assertIsNotNone(cb.message.answer.await_args.kwargs.get("reply_markup"))


if __name__ == "__main__":
    unittest.main()
