"""UI кнопки и HTML заявок; выполняется в полном наборе в пользовательском .venv."""
import unittest
from types import SimpleNamespace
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
        data = dict(rq_name="<script>", rq_quantity="1", rq_unit="кг",
                    rq_warehouse="main", rq_comment="abc & xyz")
        result = rq_ui.summary(data)
        self.assertIn("&lt;script&gt;", result)
        self.assertIn("abc &amp; xyz", result)
        self.assertNotIn("<script>", result)

    def test_staff_buttons_follow_allowed_transitions(self):
        req = SimpleNamespace(id=20, status="new")
        buttons = [b.callback_data for row in adm_ui.action_keyboard(req).inline_keyboard for b in row]
        self.assertIn("rqa:change:20:reviewing", buttons)
        self.assertNotIn("rqa:change:20:ordered", buttons)
        req.status = "ordered"
        buttons = [b.callback_data for row in adm_ui.action_keyboard(req).inline_keyboard for b in row]
        self.assertIn("rqa:change:20:fulfilled", buttons)


if __name__ == "__main__":
    unittest.main()
