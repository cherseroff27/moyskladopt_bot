"""Unit tests for app.handlers.admin.new_counterparty.

All external boundaries are mocked. No Telegram messages, database writes,
MoySklad API calls, or real HTTP POST requests can occur in these tests.
Run with: python run_tests.py -v
"""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx

from app.handlers.admin import new_counterparty as handler
from app.handlers.admin.applications import NewCounterpartyStates


ADMIN_ID = 111222333
CLIENT_ID = 73
CLIENT_TG_ID = 222333444
NAME = "Кафе Уют"
CREATED_ID = str(uuid4())
METHOD = "company_call"
COMMENT = "Подтверждены полномочия представителя при звонке в организацию"
DUPLICATE_REASON = "Это другая организация с отдельным юридическим лицом"


class FakeFSM:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.current_state = None
        self.clear_count = 0

    async def get_data(self):
        return dict(self.data)

    async def update_data(self, **kwargs):
        self.data.update(kwargs)
        return dict(self.data)

    async def set_state(self, state):
        self.current_state = state

    async def clear(self):
        self.data.clear()
        self.current_state = None
        self.clear_count += 1


def fake_message(text=None, *, user_id=ADMIN_ID, chat_type="private"):
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=user_id) if user_id is not None else None,
        chat=SimpleNamespace(type=chat_type),
        answer=AsyncMock(),
        edit_text=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    )


def fake_callback(data="nc:create:execute", *, user_id=ADMIN_ID,
                  chat_type="private", has_message=True):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=user_id),
        message=(fake_message(user_id=user_id, chat_type=chat_type)
                 if has_message else None),
        answer=AsyncMock(),
        bot=object(),
    )


def mock_session_factory():
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    transaction = MagicMock()
    transaction.__aenter__ = AsyncMock(return_value=transaction)
    transaction.__aexit__ = AsyncMock(return_value=False)
    session.begin.return_value = transaction
    return session, MagicMock(return_value=session), transaction


def checked_data(*, matches=0, name=NAME):
    return {
        "client_id": CLIENT_ID,
        "counterparty_name": name,
        "checked_name": name,
        "checked_matches": matches,
        "checked_candidate_names": ["Кафе Уют", "Уют Кафе"],
    }


def complete_data(*, matches=0):
    data = checked_data(matches=matches)
    data.update(verification_method=METHOD, verification_comment=COMMENT)
    if matches:
        data.update(
            duplicate_review_acknowledged=True,
            duplicate_override_name=NAME,
            duplicate_override_matches=matches,
            duplicate_override_reason=DUPLICATE_REASON,
        )
    return data


class NewCounterpartyValidationTests(unittest.TestCase):
    def test_01_checked_name_accepts_valid_search_and_boundaries(self):
        for name in ("abc", NAME, "x" * 150):
            with self.subTest(name_length=len(name)):
                self.assertTrue(handler.checked_name_is_current(checked_data(name=name)))

    def test_02_checked_name_rejects_changed_or_invalid_name(self):
        cases = [
            {"checked_name": "Старое название"},
            {"counterparty_name": ""},
            {"counterparty_name": "ab", "checked_name": "ab"},
            {"counterparty_name": "x" * 151, "checked_name": "x" * 151},
            {"counterparty_name": None, "checked_name": None},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertFalse(handler.checked_name_is_current(checked_data() | changes))

    def test_03_checked_name_rejects_invalid_match_count_or_client(self):
        cases = [
            {"checked_matches": -1}, {"checked_matches": True},
            {"checked_matches": "0"}, {"checked_matches": None},
            {"client_id": 0}, {"client_id": -7}, {"client_id": "73"},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertFalse(handler.checked_name_is_current(checked_data() | changes))

    def test_04_zero_matches_needs_no_duplicate_override(self):
        self.assertTrue(handler.duplicate_review_is_complete(checked_data()))

    def test_05_matches_require_explicit_acknowledgement(self):
        self.assertFalse(handler.duplicate_review_is_complete(checked_data(matches=2)))
        data = complete_data(matches=2)
        data["duplicate_review_acknowledged"] = False
        self.assertFalse(handler.duplicate_review_is_complete(data))

    def test_06_matches_reject_stale_override_and_invalid_reason(self):
        cases = [
            {"duplicate_override_name": "Другое название"},
            {"duplicate_override_matches": 1},
            {"duplicate_override_reason": "Коротко"},
            {"duplicate_override_reason": "x" * 301},
            {"duplicate_override_reason": None},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertFalse(handler.duplicate_review_is_complete(complete_data(matches=2) | changes))

    def test_07_valid_override_for_duplicates_is_accepted(self):
        self.assertTrue(handler.duplicate_review_is_complete(complete_data(matches=2)))

    def test_08_audit_comment_plain_and_duplicate(self):
        self.assertEqual(handler.build_audit_comment(checked_data(), COMMENT), COMMENT)
        text = handler.build_audit_comment(complete_data(matches=2), COMMENT)
        self.assertIn(COMMENT, text)
        self.assertIn("возможные совпадения: 2", text.lower())
        self.assertIn(DUPLICATE_REASON, text)

    def test_09_verification_keyboard_matches_configured_methods(self):
        self.assertIn(METHOD, handler.VERIFICATION_METHODS)


class NewCounterpartyHandlersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.state = FakeFSM()
        self.session, self.session_factory, self.transaction = mock_session_factory()
        # Accept SimpleNamespace as Message solely for handler-level tests.
        self.stack.enter_context(patch.object(handler, "Message", SimpleNamespace))
        self.stack.enter_context(patch.object(handler, "async_session_factory", self.session_factory))
        self.is_admin = self.stack.enter_context(patch.object(handler, "is_admin", return_value=True))
        self.client_for_review = self.stack.enter_context(
            patch.object(handler, "get_client_for_review", new_callable=AsyncMock)
        )
        self.client_for_review.return_value = SimpleNamespace(
            id=CLIENT_ID, telegram_id=CLIENT_TG_ID, registration_status="awaiting_verification"
        )
        self.self_guard = self.stack.enter_context(
            patch.object(handler, "ensure_not_self_approval", return_value=None)
        )
        self.create = self.stack.enter_context(
            patch.object(handler, "create_counterparty", new_callable=AsyncMock)
        )
        self.create.return_value = {"id": CREATED_ID, "name": NAME}
        self.activate = self.stack.enter_context(
            patch.object(handler, "activate_created_counterparty", new_callable=AsyncMock)
        )
        self.activate.return_value = 482
        self.notify = self.stack.enter_context(
            patch.object(handler, "notify_registration_result", new_callable=AsyncMock)
        )
        self.notify.return_value = True

    def assert_no_creation(self):
        self.create.assert_not_awaited()
        self.activate.assert_not_awaited()
        self.notify.assert_not_awaited()

    async def test_10_non_admin_or_nonprivate_callbacks_are_rejected(self):
        for admin, chat_type, has_message in (
            (False, "private", True), (True, "group", True),
            (True, "private", False),
        ):
            with self.subTest(admin=admin, chat_type=chat_type, message=has_message):
                self.is_admin.return_value = admin
                callback = fake_callback(chat_type=chat_type, has_message=has_message)
                await handler.execute_creation(callback, FakeFSM(complete_data()))
                callback.answer.assert_awaited_once()
                self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
                self.assert_no_creation()
        self.session_factory.assert_not_called()

    async def test_11_duplicate_review_requires_completed_positive_search(self):
        for data in (checked_data(), checked_data() | {"checked_name": "old"}):
            with self.subTest(data=data):
                callback = fake_callback("nc:create:duplicates")
                await handler.begin_duplicate_review(callback, FakeFSM(data))
                self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.session_factory.assert_not_called()

    async def test_12_duplicate_review_displays_candidates_and_moves_state(self):
        state = FakeFSM(checked_data(matches=2))
        callback = fake_callback("nc:create:duplicates")
        await handler.begin_duplicate_review(callback, state)
        self.assertEqual(state.current_state, NewCounterpartyStates.duplicate_confirmation)
        self.client_for_review.assert_awaited_once_with(self.session, CLIENT_ID)
        self.self_guard.assert_called_once_with(
            client_telegram_id=CLIENT_TG_ID, admin_telegram_id=ADMIN_ID
        )
        text = callback.message.answer.await_args.args[0]
        self.assertIn("Совпадений: 2", text)
        self.assertIn("1. Кафе Уют", text)
        keyboard = callback.message.answer.await_args.kwargs["reply_markup"]
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data,
                         "nc:create:duplicates:confirm")
        self.assert_no_creation()

    async def test_13_duplicate_review_limits_candidate_display_to_eight(self):
        data = checked_data(matches=9)
        data["checked_candidate_names"] = [f"Организация {i}" for i in range(10)]
        callback = fake_callback("nc:create:duplicates")
        await handler.begin_duplicate_review(callback, FakeFSM(data))
        text = callback.message.answer.await_args.args[0]
        self.assertIn("8. Организация 7", text)
        self.assertNotIn("Организация 8", text)

    async def test_14_duplicate_review_rejects_self_or_invalid_application(self):
        for error in (PermissionError("Самоодобрение запрещено"), ValueError("Заявка устарела")):
            with self.subTest(error=type(error).__name__):
                self.self_guard.reset_mock()
                self.client_for_review.reset_mock()
                self.self_guard.side_effect = None if isinstance(error, ValueError) else error
                self.client_for_review.side_effect = error if isinstance(error, ValueError) else None
                state = FakeFSM(checked_data(matches=2))
                callback = fake_callback("nc:create:duplicates")
                await handler.begin_duplicate_review(callback, state)
                self.assertEqual(state.clear_count, 1)
                self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
                self.assert_no_creation()
        self.self_guard.side_effect = None
        self.client_for_review.side_effect = None

    async def test_15_duplicate_confirmation_requires_current_search(self):
        state = FakeFSM(checked_data())
        callback = fake_callback("nc:create:duplicates:confirm")
        await handler.confirm_duplicate_review(callback, state)
        self.assertEqual(state.clear_count, 1)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_16_duplicate_confirmation_sets_ack_and_prompts_reason(self):
        state = FakeFSM(checked_data(matches=2))
        callback = fake_callback("nc:create:duplicates:confirm")
        await handler.confirm_duplicate_review(callback, state)
        self.assertIs(state.data["duplicate_review_acknowledged"], True)
        self.assertEqual(state.current_state, NewCounterpartyStates.duplicate_reason)
        callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
        self.assertIn("20–300", callback.message.answer.await_args.args[0])

    async def test_17_reason_from_unauthorized_sender_is_ignored(self):
        self.is_admin.return_value = False
        state = FakeFSM(checked_data(matches=2) | {"duplicate_review_acknowledged": True})
        message = fake_message(DUPLICATE_REASON, user_id=999)
        await handler.receive_duplicate_reason(message, state)
        message.answer.assert_not_awaited()
        self.assertEqual(state.current_state, None)

    async def test_18_invalid_duplicate_reason_is_rejected_without_advancing(self):
        for reason in ("/start", "мало", "x" * 301):
            with self.subTest(length=len(reason)):
                state = FakeFSM(checked_data(matches=2) | {"duplicate_review_acknowledged": True})
                message = fake_message(reason)
                await handler.receive_duplicate_reason(message, state)
                self.assertIn("20–300", message.answer.await_args.args[0])
                self.assertIsNone(state.current_state)

    async def test_19_reason_cannot_continue_stale_or_unacknowledged_review(self):
        for data in (checked_data(matches=2),
                     checked_data(matches=2) | {"duplicate_review_acknowledged": True,
                                                   "checked_name": "старое"}):
            with self.subTest(data=data):
                state = FakeFSM(data)
                message = fake_message(DUPLICATE_REASON)
                await handler.receive_duplicate_reason(message, state)
                self.assertEqual(state.clear_count, 1)
                self.assertIn("устарела", message.answer.await_args.args[0])

    async def test_20_valid_duplicate_reason_records_override_and_prompts_method(self):
        state = FakeFSM(checked_data(matches=2) | {"duplicate_review_acknowledged": True})
        message = fake_message("  " + DUPLICATE_REASON + "  ")
        await handler.receive_duplicate_reason(message, state)
        self.assertTrue(handler.duplicate_review_is_complete(state.data))
        self.assertEqual(state.data["duplicate_override_reason"], DUPLICATE_REASON)
        self.assertEqual(state.current_state, NewCounterpartyStates.creation_method)
        self.assertIn(NAME, message.answer.await_args.args[0])

    async def test_21_begin_creation_needs_zero_current_matches(self):
        for data in (checked_data(matches=1),
                     checked_data() | {"checked_name": "старое"},
                     checked_data() | {"checked_matches": True}):
            with self.subTest(data=data):
                callback = fake_callback("nc:create:begin")
                await handler.begin_creation(callback, FakeFSM(data))
                self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
                self.assert_no_creation()
        self.session_factory.assert_not_called()

    async def test_22_begin_creation_checks_application_and_asks_verification(self):
        state = FakeFSM(checked_data())
        callback = fake_callback("nc:create:begin")
        await handler.begin_creation(callback, state)
        self.assertEqual(state.current_state, NewCounterpartyStates.creation_method)
        self.client_for_review.assert_awaited_once_with(self.session, CLIENT_ID)
        self.self_guard.assert_called_once()
        self.assertIn(NAME, callback.message.answer.await_args.args[0])
        keyboard = callback.message.answer.await_args.kwargs["reply_markup"]
        actual = [row[0].callback_data for row in keyboard.inline_keyboard]
        for method in handler.VERIFICATION_METHODS:
            self.assertIn(f"nc:create:method:{method}", actual)
        self.assertIn("nc:name:cancel", actual)
        self.assert_no_creation()

    async def test_23_begin_creation_rejects_self_before_api(self):
        self.self_guard.side_effect = PermissionError("Самоодобрение запрещено")
        state = FakeFSM(checked_data())
        callback = fake_callback("nc:create:begin")
        await handler.begin_creation(callback, state)
        self.assertEqual(state.clear_count, 1)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.assert_no_creation()

    async def test_24_invalid_method_is_rejected(self):
        callback = fake_callback("nc:create:method:not-real")
        await handler.choose_method(callback, self.state)
        self.assertNotIn("verification_method", self.state.data)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_25_valid_method_moves_to_comment(self):
        callback = fake_callback(f"nc:create:method:{METHOD}")
        await handler.choose_method(callback, self.state)
        self.assertEqual(self.state.data["verification_method"], METHOD)
        self.assertEqual(self.state.current_state, NewCounterpartyStates.creation_comment)
        callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)

    async def test_26_comment_is_ignored_from_unauthorized_sender(self):
        self.is_admin.return_value = False
        message = fake_message(COMMENT, user_id=999)
        await handler.receive_comment(message, FakeFSM(complete_data()))
        message.answer.assert_not_awaited()
        self.assert_no_creation()

    async def test_27_short_command_and_long_comment_are_rejected(self):
        for comment in ("/approve", "коротко", "x" * 1001):
            with self.subTest(length=len(comment)):
                state = FakeFSM(complete_data())
                message = fake_message(comment)
                await handler.receive_comment(message, state)
                self.assertIn("от 10 до 1000", message.answer.await_args.args[0])
                self.assertIsNone(state.current_state)
                self.assert_no_creation()

    async def test_28_comment_needs_current_duplicate_check_and_method(self):
        cases = (checked_data(), complete_data() | {"checked_name": "старое"},
                 complete_data(matches=2) | {"duplicate_review_acknowledged": False})
        for data in cases:
            with self.subTest(data=data):
                state = FakeFSM(data)
                message = fake_message(COMMENT)
                await handler.receive_comment(message, state)
                self.assertEqual(state.clear_count, 1)
                self.assertIn("устарела", message.answer.await_args.args[0])
                self.assert_no_creation()

    async def test_29_comment_rejects_audit_over_1000_without_losing_state(self):
        data = complete_data(matches=2)
        data.pop("verification_comment")
        state = FakeFSM(data)
        message = fake_message("a" * 1000)
        await handler.receive_comment(message, state)
        self.assertIn("превышает 1000", message.answer.await_args.args[0])
        self.assertEqual(state.clear_count, 0)
        self.assertNotIn("verification_comment", state.data)

    async def test_30_comment_creates_final_confirmation_without_post(self):
        state = FakeFSM(complete_data())
        message = fake_message("  " + COMMENT + "  ")
        await handler.receive_comment(message, state)
        self.assertEqual(state.data["verification_comment"], COMMENT)
        self.assertEqual(state.current_state, NewCounterpartyStates.creation_confirmation)
        self.assertIn("ОКОНЧАТЕЛЬНОЕ ПОДТВЕРЖДЕНИЕ", message.answer.await_args.args[0])
        keyboard = message.answer.await_args.kwargs["reply_markup"]
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "nc:create:execute")
        self.assert_no_creation()

    async def test_31_duplicate_comment_shows_reason_on_final_confirmation(self):
        state = FakeFSM(complete_data(matches=2))
        message = fake_message(COMMENT)
        await handler.receive_comment(message, state)
        preview = message.answer.await_args.args[0]
        self.assertIn(DUPLICATE_REASON, preview)
        self.assertIn("Найдено совпадений: 2", preview)
        self.assert_no_creation()

    async def test_32_execute_rejects_incomplete_state_before_post(self):
        cases = (
            checked_data(),
            complete_data() | {"checked_name": "другое"},
            complete_data() | {"verification_method": "unknown"},
            complete_data() | {"verification_comment": "кратко"},
            complete_data(matches=2) | {"duplicate_override_reason": "кратко"},
        )
        for data in cases:
            with self.subTest(data=data):
                state = FakeFSM(data)
                callback = fake_callback()
                await handler.execute_creation(callback, state)
                self.assertEqual(state.clear_count, 1)
                self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
                self.assert_no_creation()
        self.session_factory.assert_not_called()

    async def test_33_execute_rejects_oversized_combined_audit_before_post(self):
        data = complete_data(matches=2)
        data["verification_comment"] = "a" * 1000
        state = FakeFSM(data)
        callback = fake_callback()
        await handler.execute_creation(callback, state)
        self.assertEqual(state.clear_count, 1)
        self.assertIn("Слишком длинный комментарий", callback.answer.await_args.args[0])
        self.assert_no_creation()

    async def test_34_execute_success_creates_and_activates_once(self):
        state = FakeFSM(complete_data())
        callback = fake_callback()
        await handler.execute_creation(callback, state)
        self.client_for_review.assert_awaited_once_with(self.session, CLIENT_ID)
        self.self_guard.assert_called_once_with(
            client_telegram_id=CLIENT_TG_ID, admin_telegram_id=ADMIN_ID
        )
        self.create.assert_awaited_once_with(NAME)
        self.activate.assert_awaited_once_with(
            session=self.session,
            client_id=CLIENT_ID,
            admin_telegram_id=ADMIN_ID,
            counterparty_id=CREATED_ID,
            counterparty_name=NAME,
            verification_method=METHOD,
            comment=COMMENT,
        )
        self.transaction.__aenter__.assert_awaited_once()
        self.transaction.__aexit__.assert_awaited_once()
        self.assertEqual(state.clear_count, 1)
        self.notify.assert_awaited_once_with(
            bot=callback.bot, client_id=CLIENT_ID, expected_status="active"
        )
        self.assertIn("регистрация подтверждена", callback.message.edit_text.await_args.args[0])
        self.assertIn(CREATED_ID, callback.message.edit_text.await_args.args[0])

    async def test_35_execute_duplicate_passes_audit_reason_to_service(self):
        callback = fake_callback()
        await handler.execute_creation(callback, FakeFSM(complete_data(matches=2)))
        audit_comment = self.activate.await_args.kwargs["comment"]
        self.assertIn(COMMENT, audit_comment)
        self.assertIn(DUPLICATE_REASON, audit_comment)
        self.assertIn("совпадения: 2", audit_comment.lower())
        self.create.assert_awaited_once_with(NAME)

    async def test_36_execute_self_approval_blocks_before_post(self):
        self.self_guard.side_effect = PermissionError("Нельзя подтвердить самого себя")
        state = FakeFSM(complete_data())
        callback = fake_callback()
        await handler.execute_creation(callback, state)
        self.assertEqual(state.clear_count, 1)
        self.assert_no_creation()
        self.assertIn("Карточка в МойСклад не создавалась",
                      callback.message.edit_text.await_args.args[0])

    async def test_37_execute_stale_application_blocks_post(self):
        self.client_for_review.side_effect = ValueError("Заявка обработана")
        state = FakeFSM(complete_data())
        callback = fake_callback()
        with self.assertLogs(handler.logger, level="ERROR"):
            await handler.execute_creation(callback, state)
        self.assertEqual(state.clear_count, 1)
        self.assert_no_creation()
        self.assertIn("Операция не завершена", callback.message.edit_text.await_args.args[0])

    async def test_38_http_status_error_never_activates_or_notifies(self):
        request = httpx.Request("POST", "https://api.moysklad.ru/api/remap/1.2/entity/counterparty")
        response = httpx.Response(409, request=request)
        self.create.side_effect = httpx.HTTPStatusError("conflict", request=request, response=response)
        state = FakeFSM(complete_data())
        callback = fake_callback()
        await handler.execute_creation(callback, state)
        self.create.assert_awaited_once_with(NAME)
        self.activate.assert_not_awaited()
        self.notify.assert_not_awaited()
        self.assertIn("HTTP 409", callback.message.edit_text.await_args.args[0])
        self.assertEqual(state.clear_count, 1)

    async def test_39_network_error_warns_possible_creation_and_no_retry(self):
        request = httpx.Request("POST", "https://api.moysklad.ru/api/remap/1.2/entity/counterparty")
        self.create.side_effect = httpx.ReadTimeout("timeout", request=request)
        callback = fake_callback()
        state = FakeFSM(complete_data())
        await handler.execute_creation(callback, state)
        self.create.assert_awaited_once_with(NAME)
        self.activate.assert_not_awaited()
        self.notify.assert_not_awaited()
        self.assertIn("МОГЛА быть создана", callback.message.edit_text.await_args.args[0])
        self.assertEqual(state.clear_count, 1)

    async def test_40_activation_failure_warns_about_orphan_moysklad_card(self):
        self.activate.side_effect = RuntimeError("DB failure")
        callback = fake_callback()
        state = FakeFSM(complete_data())
        with self.assertLogs(handler.logger, level="ERROR"):
            await handler.execute_creation(callback, state)
        self.create.assert_awaited_once_with(NAME)
        self.activate.assert_awaited_once()
        self.notify.assert_not_awaited()
        warning = callback.message.edit_text.await_args.args[0]
        self.assertIn("НЕ создавайте её повторно", warning)
        self.assertIn(CREATED_ID, warning)
        self.assertEqual(state.clear_count, 1)

    async def test_41_transaction_commit_failure_warns_and_does_not_notify(self):
        self.transaction.__aexit__.side_effect = RuntimeError("commit failed")
        callback = fake_callback()
        with self.assertLogs(handler.logger, level="ERROR"):
            await handler.execute_creation(callback, FakeFSM(complete_data()))
        self.create.assert_awaited_once()
        self.activate.assert_awaited_once()
        self.notify.assert_not_awaited()
        self.assertIn("НЕ создавайте её повторно",
                      callback.message.edit_text.await_args.args[0])

    async def test_42_failure_before_post_reports_no_confirmed_creation(self):
        self.client_for_review.side_effect = RuntimeError("DB disconnected")
        callback = fake_callback()
        with self.assertLogs(handler.logger, level="ERROR"):
            await handler.execute_creation(callback, FakeFSM(complete_data()))
        self.assert_no_creation()
        self.assertIn("Операция не завершена", callback.message.edit_text.await_args.args[0])

    async def test_43_notification_false_does_not_undo_activation(self):
        self.notify.return_value = False
        callback = fake_callback()
        await handler.execute_creation(callback, FakeFSM(complete_data()))
        self.activate.assert_awaited_once()
        self.notify.assert_awaited_once()
        self.assertIn("Уведомление клиенту не отправлено",
                      callback.message.edit_text.await_args.args[0])

    async def test_44_notification_exception_does_not_undo_activation(self):
        self.notify.side_effect = RuntimeError("Telegram unavailable")
        callback = fake_callback()
        with self.assertLogs(handler.logger, level="ERROR"):
            await handler.execute_creation(callback, FakeFSM(complete_data()))
        self.activate.assert_awaited_once()
        self.assertIn("Уведомление клиенту не отправлено",
                      callback.message.edit_text.await_args.args[0])

    async def test_45_commit_completed_before_notification_call(self):
        order = []

        async def on_commit(*args):
            order.append("commit")
            return False

        async def on_notify(*args, **kwargs):
            order.append("notification")
            return True

        self.transaction.__aexit__.side_effect = on_commit
        self.notify.side_effect = on_notify
        await handler.execute_creation(fake_callback(), FakeFSM(complete_data()))
        self.assertEqual(order, ["commit", "notification"])

    async def test_46_no_post_occurs_during_preparation_steps(self):
        state = FakeFSM(checked_data())
        await handler.begin_creation(fake_callback("nc:create:begin"), state)
        await handler.choose_method(fake_callback(f"nc:create:method:{METHOD}"), state)
        await handler.receive_comment(fake_message(COMMENT), state)
        self.assertEqual(state.current_state, NewCounterpartyStates.creation_confirmation)
        self.assert_no_creation()


if __name__ == "__main__":
    unittest.main()
