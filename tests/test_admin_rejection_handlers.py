"""Unit-тесты Telegram-обработчиков отклонения регистрации.

Разместить в tests/test_admin_rejection_handlers.py.
Запуск общего набора: python run_tests.py -v

Реальных запросов в Telegram и PostgreSQL нет: все внешние зависимости
подменены через unittest.mock. Сервисная логика проверяется отдельно.
"""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.handlers.admin import rejection
from app.states.admin_review import AdminReviewStates


ADMIN_ID = 111222333
CLIENT_ID = 73
REASON = "Документы не подтверждают полномочия представителя организации"


class FakeFSM:
    """Небольшая имитация FSMContext с запоминанием состояния."""

    def __init__(self, data=None, current_state=None):
        self.data = dict(data or {})
        self.current_state = current_state
        self.clear_count = 0

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)
        return dict(self.data)

    async def set_state(self, state):
        self.current_state = getattr(state, "state", state)

    async def get_state(self):
        return self.current_state

    async def clear(self):
        self.data.clear()
        self.current_state = None
        self.clear_count += 1


def fake_message(text=None, *, user_id=ADMIN_ID, chat_type="private", with_user=True):
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=user_id) if with_user else None,
        chat=SimpleNamespace(type=chat_type),
        answer=AsyncMock(),
        edit_text=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    )


def fake_callback(data, *, user_id=ADMIN_ID, chat_type="private", with_message=True):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=fake_message(user_id=user_id, chat_type=chat_type) if with_message else None,
        answer=AsyncMock(),
        bot=object(),
    )


def fake_session_factory():
    """Поддержка async with session и async with session.begin()."""
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = transaction
    return session, MagicMock(return_value=session), transaction


def pending_client(*, name="Иван Иванов", org="Кафе Уют"):
    return SimpleNamespace(
        id=CLIENT_ID,
        full_name=name,
        organization_name=org,
        registration_status="awaiting_verification",
    )


class AdminRejectionHandlersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.state = FakeFSM()
        self.session, self.session_factory, self.transaction = fake_session_factory()
        # isinstance(..., Message) срабатывает на наших имитациях сообщений.
        self.patches.enter_context(patch.object(rejection, "Message", SimpleNamespace))
        self.patches.enter_context(
            patch.object(rejection, "async_session_factory", self.session_factory)
        )
        self.is_admin = self.patches.enter_context(
            patch.object(rejection, "is_admin", return_value=True)
        )
        self.get_client = self.patches.enter_context(
            patch.object(rejection, "get_client_by_id", new_callable=AsyncMock)
        )
        self.get_client.return_value = pending_client()
        self.reject = self.patches.enter_context(
            patch.object(rejection, "reject_registration", new_callable=AsyncMock)
        )
        self.reject.return_value = 481
        self.notify = self.patches.enter_context(
            patch.object(rejection, "notify_registration_result", new_callable=AsyncMock)
        )
        self.notify.return_value = True

    # --- Клавиатуры ---

    async def test_01_keyboard_callbacks_are_correct(self):
        buttons = rejection.rejection_keyboard().inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, "ar:reject:execute")
        self.assertEqual(buttons[1][0].callback_data, "ar:reject:cancel")
        cancel = rejection.cancel_rejection_keyboard().inline_keyboard
        self.assertEqual(cancel[0][0].callback_data, "ar:reject:cancel")

    # --- Запуск отклонения ---

    async def test_02_start_denies_non_admin_without_db(self):
        self.is_admin.return_value = False
        callback = fake_callback(f"ar:reject:start:{CLIENT_ID}", user_id=9999)
        await rejection.start_rejection(callback, self.state)
        self.session_factory.assert_not_called()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.assertEqual(self.state.data, {})

    async def test_03_start_denies_group_or_unavailable_message(self):
        for chat_type, with_message in (("group", True), ("private", False)):
            with self.subTest(chat_type=chat_type, with_message=with_message):
                callback = fake_callback(
                    f"ar:reject:start:{CLIENT_ID}",
                    chat_type=chat_type, with_message=with_message,
                )
                await rejection.start_rejection(callback, self.state)
                callback.answer.assert_awaited_once()
                self.session_factory.assert_not_called()

    async def test_04_start_denies_invalid_client_id(self):
        for value in ("", "abc", "0", "-3", "73abc"):
            with self.subTest(value=value):
                callback = fake_callback(f"ar:reject:start:{value}")
                await rejection.start_rejection(callback, self.state)
                self.assertIn("Некорректный ID", callback.answer.await_args.args[0])
        self.session_factory.assert_not_called()

    async def test_05_start_denies_missing_or_processed_application(self):
        for client in (None, SimpleNamespace(registration_status="active"),
                       SimpleNamespace(registration_status="rejected")):
            with self.subTest(client=client):
                self.get_client.return_value = client
                callback = fake_callback(f"ar:reject:start:{CLIENT_ID}")
                await rejection.start_rejection(callback, self.state)
                self.assertIn("недоступна", callback.answer.await_args.args[0])
                self.assertEqual(self.state.clear_count, 0)
                self.assertEqual(self.state.data, {})

    async def test_06_start_resets_previous_fsm_and_prompts_reason(self):
        self.state = FakeFSM({"old": "data", "reason": "old"})
        callback = fake_callback(f"ar:reject:start:{CLIENT_ID}")
        await rejection.start_rejection(callback, self.state)
        self.get_client.assert_awaited_once_with(self.session, CLIENT_ID)
        self.assertEqual(self.state.data, {"client_id": CLIENT_ID})
        self.assertEqual(self.state.clear_count, 1)
        self.assertEqual(self.state.current_state, AdminReviewStates.rejection_reason.state)
        self.assertIn("Иван Иванов", callback.message.answer.await_args.args[0])
        self.assertIn("не изменяется", callback.message.answer.await_args.args[0])
        callback.answer.assert_awaited_once_with()

    async def test_07_start_handles_client_without_name(self):
        self.get_client.return_value = pending_client(name=None)
        callback = fake_callback(f"ar:reject:start:{CLIENT_ID}")
        await rejection.start_rejection(callback, self.state)
        self.assertIn("Не указано", callback.message.answer.await_args.args[0])

    # --- Причина отказа ---

    async def test_08_reason_denies_non_admin_and_group_or_missing_user(self):
        cases = ((False, "private", True), (True, "group", True),
                 (True, "private", False))
        for permitted, chat_type, with_user in cases:
            with self.subTest(permitted=permitted, chat_type=chat_type, with_user=with_user):
                self.is_admin.return_value = permitted
                message = fake_message(REASON, chat_type=chat_type, with_user=with_user)
                await rejection.process_rejection_reason(message, self.state)
                message.answer.assert_not_awaited()
                self.session_factory.assert_not_called()
        self.assertEqual(self.state.data, {})

    async def test_09_reason_rejects_commands_and_short_or_long_text(self):
        for text in ("/start", "слишком", "   ", "x" * 1001):
            with self.subTest(text=text[:25]):
                message = fake_message(text)
                await rejection.process_rejection_reason(message, self.state)
                self.assertIn("от 10 до 1000", message.answer.await_args.args[0])
        self.session_factory.assert_not_called()

    async def test_10_reason_length_boundaries_are_allowed(self):
        for length in (10, 1000):
            with self.subTest(length=length):
                self.state = FakeFSM({"client_id": CLIENT_ID})
                message = fake_message("x" * length)
                await rejection.process_rejection_reason(message, self.state)
                self.assertEqual(self.state.current_state, AdminReviewStates.rejection_confirmation.state)
                self.assertEqual(len(self.state.data["reason"]), length)

    async def test_11_reason_missing_client_id_clears_fsm(self):
        self.state = FakeFSM({"stale": "yes"})
        message = fake_message(REASON)
        await rejection.process_rejection_reason(message, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.assertEqual(self.state.data, {})
        self.assertIn("потеряны", message.answer.await_args.args[0])
        self.session_factory.assert_not_called()

    async def test_12_reason_wrong_client_id_type_is_rejected(self):
        self.state = FakeFSM({"client_id": "73"})
        message = fake_message(REASON)
        await rejection.process_rejection_reason(message, self.state)
        self.assertEqual(self.state.data, {})
        self.assertIn("потеряны", message.answer.await_args.args[0])

    async def test_13_reason_rechecks_missing_or_processed_client(self):
        for client in (None, SimpleNamespace(registration_status="rejected")):
            with self.subTest(client=client):
                self.get_client.return_value = client
                self.state = FakeFSM({"client_id": CLIENT_ID})
                message = fake_message(REASON)
                await rejection.process_rejection_reason(message, self.state)
                self.assertEqual(self.state.clear_count, 1)
                self.assertNotIn("reason", self.state.data)
                self.assertIn("уже обработана", message.answer.await_args.args[0])

    async def test_14_reason_normalizes_whitespace_and_previews_decision(self):
        self.state = FakeFSM({"client_id": CLIENT_ID})
        message = fake_message("  Документы   не   подтверждены  ")
        await rejection.process_rejection_reason(message, self.state)
        self.assertEqual(self.state.data["reason"], "Документы не подтверждены")
        self.assertEqual(self.state.current_state, AdminReviewStates.rejection_confirmation.state)
        self.get_client.assert_awaited_once_with(self.session, CLIENT_ID)
        output = message.answer.await_args.args[0]
        self.assertIn("Кафе Уют", output)
        self.assertIn("Документы не подтверждены", output)
        self.assertIn("rejected", output)
        self.assertEqual(
            message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
            "ar:reject:execute",
        )

    async def test_15_reason_preview_handles_missing_names(self):
        self.get_client.return_value = pending_client(name=None, org=None)
        self.state = FakeFSM({"client_id": CLIENT_ID})
        message = fake_message(REASON)
        await rejection.process_rejection_reason(message, self.state)
        self.assertEqual(message.answer.await_args.args[0].count("Не указано"), 2)

    # --- Окончательное отклонение ---

    async def test_16_execute_denies_non_admin_without_transaction(self):
        self.is_admin.return_value = False
        callback = fake_callback("ar:reject:execute", user_id=9999)
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        await rejection.execute_rejection(callback, self.state)
        self.session_factory.assert_not_called()
        self.reject.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_17_execute_denies_group_or_unavailable_message(self):
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        for chat_type, with_message in (("group", True), ("private", False)):
            with self.subTest(chat_type=chat_type, with_message=with_message):
                callback = fake_callback(
                    "ar:reject:execute", chat_type=chat_type, with_message=with_message,
                )
                await rejection.execute_rejection(callback, self.state)
                callback.answer.assert_awaited_once()
        self.reject.assert_not_awaited()

    async def test_18_execute_rejects_incomplete_or_invalid_fsm(self):
        cases = (
            {}, {"client_id": CLIENT_ID}, {"reason": REASON},
            {"client_id": 0, "reason": REASON},
            {"client_id": -1, "reason": REASON},
            {"client_id": "73", "reason": REASON},
            {"client_id": CLIENT_ID, "reason": "short"},
            {"client_id": CLIENT_ID, "reason": "x" * 1001},
            {"client_id": CLIENT_ID, "reason": None},
        )
        for data in cases:
            with self.subTest(data=str(data)[:30]):
                state = FakeFSM(data)
                callback = fake_callback("ar:reject:execute")
                await rejection.execute_rejection(callback, state)
                self.assertEqual(state.clear_count, 1)
                self.assertIn("Некорректные данные", callback.answer.await_args.args[0])
        self.session_factory.assert_not_called()
        self.reject.assert_not_awaited()
        self.notify.assert_not_awaited()

    async def test_19_execute_success_commits_and_notifies(self):
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        callback = fake_callback("ar:reject:execute")
        await rejection.execute_rejection(callback, self.state)
        self.reject.assert_awaited_once_with(
            session=self.session, client_id=CLIENT_ID,
            admin_telegram_id=ADMIN_ID, reason=REASON,
        )
        self.session.begin.assert_called_once_with()
        self.transaction.__aenter__.assert_awaited_once()
        self.transaction.__aexit__.assert_awaited_once()
        self.assertIsNone(self.transaction.__aexit__.await_args.args[0])
        self.notify.assert_awaited_once_with(
            bot=callback.bot, client_id=CLIENT_ID, expected_status="rejected",
        )
        self.assertEqual(self.state.clear_count, 1)
        output = callback.message.edit_text.await_args.args[0]
        self.assertIn("Статус: rejected", output)
        self.assertIn("№481", output)
        self.assertIn("Уведомление отправлено", output)

    async def test_20_execute_notification_delivery_failed_still_finishes(self):
        self.notify.return_value = False
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        callback = fake_callback("ar:reject:execute")
        await rejection.execute_rejection(callback, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.assertIn("Не удалось отправить", callback.message.edit_text.await_args.args[0])
        self.reject.assert_awaited_once()

    async def test_21_execute_service_value_error_clears_fsm_without_notify(self):
        self.reject.side_effect = ValueError("Заявка уже обработана")
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        callback = fake_callback("ar:reject:execute")
        await rejection.execute_rejection(callback, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.notify.assert_not_awaited()
        self.assertIn("Заявка уже обработана", callback.message.answer.await_args.args[0])
        callback.message.edit_text.assert_not_awaited()

    async def test_22_execute_service_permission_error_clears_fsm_without_notify(self):
        self.reject.side_effect = PermissionError("Недостаточно прав")
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        callback = fake_callback("ar:reject:execute")
        await rejection.execute_rejection(callback, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.notify.assert_not_awaited()
        self.assertIn("Недостаточно прав", callback.message.answer.await_args.args[0])

    async def test_23_execute_rejected_transaction_exits_with_error(self):
        self.reject.side_effect = ValueError("Проверка статуса не пройдена")
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        callback = fake_callback("ar:reject:execute")
        await rejection.execute_rejection(callback, self.state)
        self.assertIs(self.transaction.__aexit__.await_args.args[0], ValueError)
        self.notify.assert_not_awaited()

    async def test_24_execute_does_not_repeat_service_inside_one_call(self):
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        callback = fake_callback("ar:reject:execute")
        await rejection.execute_rejection(callback, self.state)
        self.reject.assert_awaited_once()
        self.notify.assert_awaited_once()

    async def test_25_execute_validates_reason_length_at_boundaries(self):
        for length in (10, 1000):
            with self.subTest(length=length):
                self.reject.reset_mock()
                self.notify.reset_mock()
                state = FakeFSM({"client_id": CLIENT_ID, "reason": "z" * length})
                await rejection.execute_rejection(fake_callback("ar:reject:execute"), state)
                self.reject.assert_awaited_once()
                self.assertEqual(len(self.reject.await_args.kwargs["reason"]), length)

    # --- Отмена ---

    async def test_26_cancel_denies_non_admin(self):
        self.is_admin.return_value = False
        self.state = FakeFSM(
            {"client_id": CLIENT_ID}, AdminReviewStates.rejection_reason.state
        )
        callback = fake_callback("ar:reject:cancel", user_id=9999)
        await rejection.cancel_rejection(callback, self.state)
        self.assertEqual(self.state.clear_count, 0)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_27_cancel_denies_group_or_missing_message(self):
        self.state = FakeFSM(
            {"client_id": CLIENT_ID}, AdminReviewStates.rejection_reason.state
        )
        for chat_type, with_message in (("group", True), ("private", False)):
            with self.subTest(chat_type=chat_type, with_message=with_message):
                callback = fake_callback("ar:reject:cancel", chat_type=chat_type,
                                         with_message=with_message)
                await rejection.cancel_rejection(callback, self.state)
                callback.answer.assert_awaited_once()
        self.assertEqual(self.state.clear_count, 0)

    async def test_28_cancel_refuses_without_active_rejection_fsm(self):
        for value in (None, "other:state", AdminReviewStates.final_confirmation.state):
            with self.subTest(value=value):
                self.state = FakeFSM({"client_id": CLIENT_ID}, value)
                callback = fake_callback("ar:reject:cancel")
                await rejection.cancel_rejection(callback, self.state)
                self.assertEqual(self.state.clear_count, 0)
                self.assertIn("неактуальна", callback.answer.await_args.args[0])
                callback.message.edit_text.assert_not_awaited()

    async def test_29_cancel_from_reason_state_clears_without_db(self):
        self.state = FakeFSM(
            {"client_id": CLIENT_ID}, AdminReviewStates.rejection_reason.state
        )
        callback = fake_callback("ar:reject:cancel")
        await rejection.cancel_rejection(callback, self.state)
        self.assertEqual(self.state.data, {})
        self.assertEqual(self.state.clear_count, 1)
        self.assertIn("Статус клиента остался без изменений", callback.message.edit_text.await_args.args[0])
        self.reject.assert_not_awaited()
        self.session_factory.assert_not_called()

    async def test_30_cancel_from_confirmation_state_clears_without_db(self):
        self.state = FakeFSM(
            {"client_id": CLIENT_ID, "reason": REASON},
            AdminReviewStates.rejection_confirmation.state,
        )
        callback = fake_callback("ar:reject:cancel")
        await rejection.cancel_rejection(callback, self.state)
        self.assertEqual(self.state.data, {})
        self.assertEqual(self.state.current_state, None)
        self.assertEqual(self.state.clear_count, 1)
        self.reject.assert_not_awaited()
        callback.answer.assert_awaited_once_with()

    # --- Регрессия: ошибка уведомления после COMMIT ---

    async def test_31_notification_exception_does_not_break_completed_decision(self):
        """После COMMIT ошибка Telegram не оставляет FSM в активном состоянии."""
        self.notify.side_effect = RuntimeError("Ошибка отправки в Telegram")
        self.state = FakeFSM({"client_id": CLIENT_ID, "reason": REASON})
        callback = fake_callback("ar:reject:execute")

        with patch.object(rejection.logger, "exception") as log_exception:
            await rejection.execute_rejection(callback, self.state)

        self.reject.assert_awaited_once()
        self.transaction.__aexit__.assert_awaited_once()
        self.assertIsNone(self.transaction.__aexit__.await_args.args[0])
        self.assertEqual(self.state.clear_count, 1)
        self.assertEqual(self.state.data, {})
        self.assertIn("Статус: rejected", callback.message.edit_text.await_args.args[0])
        self.assertIn("Не удалось отправить", callback.message.edit_text.await_args.args[0])
        log_exception.assert_called_once()
