"""UI кнопки и HTML заявок; выполняется в полном наборе в пользовательском .venv."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from app.ui import client as kb
from app.handlers import supply_requests as rq_ui
from app.handlers import supply_requests_admin as adm_ui

class SupplyRequestUITests(unittest.TestCase):
    def test_regular_menu_and_admin_menu(self):
        standard = {b.text for row in kb.main_keyboard().keyboard for b in row}
        admin = {b.text for row in kb.main_keyboard(True).keyboard for b in row}
        self.assertIn(kb.BTN_REQUEST, standard)
        self.assertIn(kb.BTN_MY_REQUESTS, standard)
        self.assertNotIn(kb.BTN_ADMIN_REQUESTS, standard)
        self.assertIn(kb.BTN_ADMIN_REQUESTS, admin)

    def test_callback_data_with_uuid_under_telegram_limit(self):
        callback = "rq:new:f325caf9-20b0-11ee-0a80-13e3000ff1d2"
        self.assertLessEqual(len(callback.encode()), 64)

    def test_summary_escapes_html(self):
        data = dict(rq_name="<script>", rq_quantity="1.250000", rq_unit="кг",
                    rq_warehouse="main", rq_comment="abc & xyz")
        result = rq_ui.summary(data)
        self.assertIn("&lt;script&gt;", result)
        self.assertIn("abc &amp; xyz", result)
        self.assertIn("1,25 кг", result)
        self.assertNotIn("<script>", result)

    def test_staff_buttons_follow_allowed_transitions(self):
        req = SimpleNamespace(id=20, status="new")
        buttons = [b.callback_data for row in adm_ui.action_keyboard(req).inline_keyboard for b in row]
        self.assertIn("rqa:change:20:reviewing", buttons)
        self.assertNotIn("rqa:change:20:ordered", buttons)
        req.status = "ordered"
        buttons = [b.callback_data for row in adm_ui.action_keyboard(req).inline_keyboard for b in row]
        self.assertIn("rqa:change:20:fulfilled", buttons)


class SupplyRequestConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_latest_confirmation_submits_the_draft(self):
        data = dict(rq_token="a" * 32, rq_name="Кофе", rq_quantity="1", rq_unit="кг",
                    rq_warehouse="main")

        async def update_data(**kwargs):
            data.update(kwargs)
            return data.copy()

        message = SimpleNamespace(answer=AsyncMock())
        state = SimpleNamespace(update_data=update_data, set_state=AsyncMock(),
                                get_data=AsyncMock(side_effect=lambda: data.copy()), clear=AsyncMock())

        async def confirmation_button(note):
            await rq_ui.confirm_screen(message, state, note)
            markup = message.answer.await_args.kwargs["reply_markup"]
            return markup.inline_keyboard[0][0].callback_data

        old_button = await confirmation_button("Первый вариант")
        current_button = await confirmation_button("Исправленный вариант")
        self.assertNotEqual(old_button, current_button)
        self.assertLessEqual(len(current_button.encode()), 64)
        self.assertNotIn(data["rq_token"], current_button)

        callback = SimpleNamespace(data=old_button, message=message,
                                   from_user=SimpleNamespace(id=123), answer=AsyncMock())
        factory = MagicMock()
        session = factory.return_value.__aenter__.return_value = MagicMock()
        with (patch.object(rq_ui, "private_callback", return_value=True),
              patch.object(rq_ui, "async_session_factory", factory),
              patch.object(rq_ui, "create_request", new_callable=AsyncMock, return_value=(23, False)) as save):
            await rq_ui.confirm_request(callback, state)
            factory.assert_not_called()
            state.clear.assert_not_awaited()
            callback.answer.assert_awaited_once_with(rq_ui.EXPIRED_CONFIRMATION, show_alert=True)

            callback.data = current_button
            await rq_ui.confirm_request(callback, state)
            save.assert_awaited_once()
            self.assertIs(save.await_args.args[0], session)
            self.assertEqual(save.await_args.kwargs["comment"], "Исправленный вариант")
            self.assertEqual(save.await_args.kwargs["token"], data["rq_token"])
            state.clear.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
