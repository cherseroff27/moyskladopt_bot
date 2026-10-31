"""Проверки Telegram-обработчиков административного подтверждения регистрации.

Никаких реальных обращений к Telegram, PostgreSQL и МойСклад.
Выполнять вместе с остальными тестами: python run_tests.py -v
Файл предназначен для tests/test_admin_review_handlers.py.
"""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx

from app.handlers.admin import review
from app.states.admin_review import AdminReviewStates


ADMIN_ID = 111222333
CLIENT_ID = 73
COUNTERPARTY_ID = str(uuid4())
METHOD = "company_call"
COMMENT = "Полномочия подтверждены звонком по проверенному номеру организации"


class FakeFSM:
    """Имитация FSMContext, сохраняющая данные и текущее состояние."""

    def __init__(self, data=None):
        self.data = dict(data or {})
        self.current_state = None
        self.clear_count = 0

    async def clear(self):
        self.data.clear()
        self.current_state = None
        self.clear_count += 1

    async def update_data(self, **kwargs):
        self.data.update(kwargs)
        return dict(self.data)

    async def get_data(self):
        return dict(self.data)

    async def set_state(self, state):
        self.current_state = state


def fake_message(text=None, *, user_id=ADMIN_ID, chat_type="private"):
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=user_id),
        chat=SimpleNamespace(type=chat_type),
        answer=AsyncMock(),
        edit_text=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    )


def fake_callback(data, *, user_id=ADMIN_ID, chat_type="private", message=True):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=fake_message(user_id=user_id, chat_type=chat_type) if message else None,
        answer=AsyncMock(),
        bot=object(),
    )


def fake_session_factory():
    """Вложенные async with session и session.begin без реальной БД."""
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = transaction
    return session, MagicMock(return_value=session), transaction


def pending_client():
    return SimpleNamespace(
        id=CLIENT_ID,
        registration_status="awaiting_verification",
        full_name="Иван Иванов",
        organization_name="Кафе Уют",
    )


def review_data(*, ready=False):
    data = {
        "client_id": CLIENT_ID,
        "counterparty_id": COUNTERPARTY_ID,
        "verification_method": METHOD,
        "verification_comment": COMMENT,
    }
    if ready:
        data["approval_ready"] = True
    return data


class AdminReviewHandlersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Перехватываем все границы с внешними системами ещё до запуска обработчика.
        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.state = FakeFSM()
        self.session, self.session_factory, self.transaction = fake_session_factory()
        self.patches.enter_context(patch.object(review, "Message", SimpleNamespace))
        self.patches.enter_context(patch.object(review, "async_session_factory", self.session_factory))
        self.is_admin = self.patches.enter_context(
            patch.object(review, "is_admin", return_value=True)
        )
        self.get_client = self.patches.enter_context(
            patch.object(review, "get_client_by_id", new_callable=AsyncMock)
        )
        self.get_client.return_value = pending_client()
        self.get_counterparty = self.patches.enter_context(
            patch.object(review, "get_counterparty", new_callable=AsyncMock)
        )
        self.get_counterparty.return_value = {
            "id": COUNTERPARTY_ID,
            "name": "Кафе Уют",
            "archived": False,
        }
        self.approve = self.patches.enter_context(
            patch.object(review, "approve_registration", new_callable=AsyncMock)
        )
        self.approve.return_value = 481
        self.notify = self.patches.enter_context(
            patch.object(review, "notify_registration_result", new_callable=AsyncMock)
        )
        self.notify.return_value = True

    async def test_01_verification_keyboard_contains_only_configured_methods(self):
        keyboard = review.verification_keyboard()
        actual = [row[0].callback_data for row in keyboard.inline_keyboard]
        expected = [f"ar:method:{method}" for method in review.VERIFICATION_METHODS]
        self.assertEqual(actual, expected)
        self.assertEqual(
            review.review_preview_keyboard().inline_keyboard[0][0].callback_data,
            "ar:approve:prepare",
        )
        self.assertEqual(
            review.final_approval_keyboard().inline_keyboard[0][0].callback_data,
            "ar:approve:execute",
        )

    async def test_02_start_rejects_non_admin_before_db(self):
        self.is_admin.return_value = False
        callback = fake_callback(f"ar:start:{CLIENT_ID}:{COUNTERPARTY_ID}", user_id=9999)
        await review.start_admin_review(callback, self.state)
        self.session_factory.assert_not_called()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.assertEqual(self.state.data, {})

    async def test_03_start_rejects_group_and_inaccessible_message(self):
        for chat_type, message in (("group", True), ("private", False)):
            with self.subTest(chat_type=chat_type, message=message):
                callback = fake_callback(
                    f"ar:start:{CLIENT_ID}:{COUNTERPARTY_ID}",
                    chat_type=chat_type,
                    message=message,
                )
                await review.start_admin_review(callback, self.state)
                self.session_factory.assert_not_called()
                self.assertEqual(self.state.data, {})

    async def test_04_start_rejects_malformed_callback_without_db(self):
        bad_inputs = (
            "ar:start:bad", "ar:start:0:" + COUNTERPARTY_ID,
            "ar:start:-2:" + COUNTERPARTY_ID,
            "ar:start:foo:" + COUNTERPARTY_ID,
            "ar:start:73:not-a-uuid", "ar:start:73:" + COUNTERPARTY_ID + ":extra",
        )
        for value in bad_inputs:
            with self.subTest(value=value):
                callback = fake_callback(value)
                await review.start_admin_review(callback, self.state)
                self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.session_factory.assert_not_called()

    async def test_05_start_rejects_missing_or_already_processed_application(self):
        for client in (None, SimpleNamespace(registration_status="active")):
            with self.subTest(client=client):
                self.get_client.return_value = client
                callback = fake_callback(f"ar:start:{CLIENT_ID}:{COUNTERPARTY_ID}")
                await review.start_admin_review(callback, self.state)
                self.assertEqual(self.state.data, {})
                self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_06_start_resets_state_and_stores_selected_pair(self):
        self.state = FakeFSM({"stale": "value", "approval_ready": True})
        callback = fake_callback(f"ar:start:{CLIENT_ID}:{COUNTERPARTY_ID}")
        await review.start_admin_review(callback, self.state)
        self.get_client.assert_awaited_once_with(self.session, CLIENT_ID)
        self.assertEqual(self.state.clear_count, 1)
        self.assertEqual(self.state.data, {
            "client_id": CLIENT_ID, "counterparty_id": COUNTERPARTY_ID,
        })
        self.assertEqual(self.state.current_state, AdminReviewStates.verification_method)
        self.assertIn("Выберите способ", callback.message.answer.await_args.args[0])
        callback.answer.assert_awaited_once()

    async def test_07_method_rejects_non_admin_and_group(self):
        for is_admin, chat_type in ((False, "private"), (True, "group")):
            with self.subTest(is_admin=is_admin, chat_type=chat_type):
                self.is_admin.return_value = is_admin
                callback = fake_callback("ar:method:company_call", chat_type=chat_type)
                await review.process_verification_method(callback, self.state)
                self.assertEqual(self.state.data, {})
                callback.answer.assert_awaited_once()

    async def test_08_method_rejects_unknown_value(self):
        callback = fake_callback("ar:method:wrong_method")
        await review.process_verification_method(callback, self.state)
        self.assertEqual(self.state.data, {})
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_09_method_missing_fsm_clears_state(self):
        self.state = FakeFSM({"client_id": CLIENT_ID})
        callback = fake_callback("ar:method:company_call")
        await review.process_verification_method(callback, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.assertEqual(self.state.data, {})
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_10_method_advances_to_comment(self):
        self.state = FakeFSM({"client_id": CLIENT_ID, "counterparty_id": COUNTERPARTY_ID})
        callback = fake_callback("ar:method:company_call")
        await review.process_verification_method(callback, self.state)
        self.assertEqual(self.state.data["verification_method"], METHOD)
        self.assertEqual(self.state.current_state, AdminReviewStates.verification_comment)
        callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
        self.assertIn("от 10 до 1000", callback.message.answer.await_args.args[0])

    async def test_11_comment_rejects_invalid_text_before_db(self):
        for text in ("/start", "коротко", "х" * 1001):
            with self.subTest(text=text[:15]):
                message = fake_message(text)
                await review.process_verification_comment(message, self.state)
                message.answer.assert_awaited_once()
        self.session_factory.assert_not_called()
        self.assertEqual(self.state.data, {})

    async def test_12_comment_rejects_non_admin_and_group_without_response(self):
        for is_admin, chat_type in ((False, "private"), (True, "group")):
            with self.subTest(is_admin=is_admin, chat_type=chat_type):
                self.is_admin.return_value = is_admin
                message = fake_message(COMMENT, chat_type=chat_type)
                await review.process_verification_comment(message, self.state)
                message.answer.assert_not_awaited()
        self.session_factory.assert_not_called()

    async def test_13_comment_missing_method_clears_fsm(self):
        self.state = FakeFSM({"client_id": CLIENT_ID, "counterparty_id": COUNTERPARTY_ID})
        message = fake_message(COMMENT)
        await review.process_verification_comment(message, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.session_factory.assert_not_called()
        self.assertIn("Данные проверки", message.answer.await_args.args[0])

    async def test_14_comment_rechecks_pending_status(self):
        self.get_client.return_value = SimpleNamespace(registration_status="rejected")
        self.state = FakeFSM(review_data())
        message = fake_message(COMMENT)
        await review.process_verification_comment(message, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.assertEqual(self.state.data, {})
        self.assertIn("уже обработана", message.answer.await_args.args[0])

    async def test_15_comment_creates_preview_without_approving(self):
        self.state = FakeFSM(review_data())
        message = fake_message("  Полномочия   подтверждены   звонком по номеру компании  ")
        await review.process_verification_comment(message, self.state)
        self.assertEqual(
            self.state.data["verification_comment"],
            "Полномочия подтверждены звонком по номеру компании",
        )
        self.assertEqual(self.state.current_state, AdminReviewStates.final_confirmation)
        self.assertIn("Предварительный просмотр", message.answer.await_args.args[0])
        self.assertEqual(
            message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
            "ar:approve:prepare",
        )
        self.get_counterparty.assert_not_awaited()
        self.approve.assert_not_awaited()

    async def test_16_prepare_rejects_missing_fsm_fields(self):
        self.state = FakeFSM({"client_id": CLIENT_ID})
        callback = fake_callback("ar:approve:prepare")
        await review.prepare_approval(callback, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.session_factory.assert_not_called()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_17_prepare_rejects_stale_application_before_moysklad(self):
        self.state = FakeFSM(review_data())
        self.get_client.return_value = SimpleNamespace(registration_status="active")
        callback = fake_callback("ar:approve:prepare")
        await review.prepare_approval(callback, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.get_counterparty.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_18_prepare_moysklad_error_does_not_set_ready(self):
        self.state = FakeFSM(review_data())
        self.get_counterparty.side_effect = httpx.ConnectError("API недоступен")
        callback = fake_callback("ar:approve:prepare")
        await review.prepare_approval(callback, self.state)
        self.assertNotIn("approval_ready", self.state.data)
        self.assertIn("Не удалось проверить", callback.message.answer.await_args.args[0])
        self.approve.assert_not_awaited()

    async def test_19_prepare_archived_counterparty_is_blocked(self):
        self.state = FakeFSM(review_data())
        self.get_counterparty.return_value = {
            "id": COUNTERPARTY_ID, "name": "Кафе Уют", "archived": True,
        }
        callback = fake_callback("ar:approve:prepare")
        await review.prepare_approval(callback, self.state)
        self.assertNotIn("approval_ready", self.state.data)
        self.assertIn("архиве", callback.message.answer.await_args.args[0])
        self.approve.assert_not_awaited()

    async def test_20_prepare_success_unlocks_final_button_only(self):
        self.state = FakeFSM(review_data())
        callback = fake_callback("ar:approve:prepare")
        await review.prepare_approval(callback, self.state)
        self.get_counterparty.assert_awaited_once_with(COUNTERPARTY_ID)
        self.assertIs(self.state.data["approval_ready"], True)
        self.assertEqual(
            callback.message.edit_text.await_args.kwargs["reply_markup"]
            .inline_keyboard[0][0].callback_data,
            "ar:approve:execute",
        )
        self.approve.assert_not_awaited()
        self.notify.assert_not_awaited()

    async def test_21_execute_without_final_preparation_is_blocked(self):
        self.state = FakeFSM(review_data())
        callback = fake_callback("ar:approve:execute")
        await review.execute_approval(callback, self.state)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.session_factory.assert_not_called()
        self.approve.assert_not_awaited()
        self.notify.assert_not_awaited()

    async def test_22_execute_rejects_invalid_ready_data(self):
        self.state = FakeFSM({"approval_ready": True, "client_id": -1})
        callback = fake_callback("ar:approve:execute")
        await review.execute_approval(callback, self.state)
        self.assertEqual(self.state.clear_count, 1)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.session_factory.assert_not_called()

    async def test_23_execute_rejects_non_admin_before_transaction(self):
        self.is_admin.return_value = False
        self.state = FakeFSM(review_data(ready=True))
        callback = fake_callback("ar:approve:execute", user_id=77777)
        await review.execute_approval(callback, self.state)
        self.session_factory.assert_not_called()
        self.approve.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_24_execute_service_denial_does_not_notify_or_clear(self):
        for error in (ValueError("Заявка уже обработана"), PermissionError("Самоодобрение")):
            with self.subTest(error=type(error).__name__):
                self.approve.reset_mock()
                self.approve.side_effect = error
                self.state = FakeFSM(review_data(ready=True))
                callback = fake_callback("ar:approve:execute")
                await review.execute_approval(callback, self.state)
                self.assertEqual(self.state.clear_count, 0)
                self.assertIn("Регистрация не подтверждена", callback.message.answer.await_args.args[0])
                self.notify.assert_not_awaited()
        self.transaction.__aexit__.assert_awaited()

    async def test_25_execute_moysklad_error_keeps_state(self):
        self.state = FakeFSM(review_data(ready=True))
        self.approve.side_effect = httpx.ConnectError("МойСклад недоступен")
        callback = fake_callback("ar:approve:execute")
        await review.execute_approval(callback, self.state)
        self.assertEqual(self.state.clear_count, 0)
        self.notify.assert_not_awaited()
        self.assertIn("Попробуйте позже", callback.message.answer.await_args.args[0])

    async def test_26_execute_success_calls_service_and_notifies(self):
        self.state = FakeFSM(review_data(ready=True))
        callback = fake_callback("ar:approve:execute")
        await review.execute_approval(callback, self.state)
        self.approve.assert_awaited_once_with(
            session=self.session,
            client_id=CLIENT_ID,
            admin_telegram_id=ADMIN_ID,
            counterparty_id=COUNTERPARTY_ID,
            verification_method=METHOD,
            comment=COMMENT,
        )
        self.transaction.__aenter__.assert_awaited_once()
        self.transaction.__aexit__.assert_awaited_once()
        self.notify.assert_awaited_once_with(
            bot=callback.bot, client_id=CLIENT_ID, expected_status="active"
        )
        self.assertEqual(self.state.data, {})
        self.assertEqual(self.state.clear_count, 1)
        self.assertIn("Решение в журнале: №481", callback.message.edit_text.await_args.args[0])

    async def test_27_notification_failure_does_not_undo_approval(self):
        self.state = FakeFSM(review_data(ready=True))
        self.notify.return_value = False
        callback = fake_callback("ar:approve:execute")
        await review.execute_approval(callback, self.state)
        self.approve.assert_awaited_once()
        self.assertEqual(self.state.clear_count, 1)
        self.assertIn("Не удалось отправить уведомление", callback.message.edit_text.await_args.args[0])

    async def test_28_cancel_clears_fsm_without_db_or_api(self):
        self.state = FakeFSM(review_data(ready=True))
        callback = fake_callback("ar:review:cancel")
        await review.cancel_admin_review(callback, self.state)
        self.assertEqual(self.state.data, {})
        self.assertEqual(self.state.clear_count, 1)
        self.session_factory.assert_not_called()
        self.approve.assert_not_awaited()
        self.assertIn("Статус клиента не изменён", callback.message.edit_text.await_args.args[0])

    async def test_29_cancel_non_admin_does_not_clear_fsm(self):
        self.is_admin.return_value = False
        self.state = FakeFSM(review_data(ready=True))
        callback = fake_callback("ar:review:cancel", user_id=22222)
        await review.cancel_admin_review(callback, self.state)
        self.assertEqual(self.state.clear_count, 0)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        callback.message.edit_text.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
