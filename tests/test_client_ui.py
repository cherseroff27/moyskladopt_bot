"""Регрессионные тесты нового клиентского интерфейса ЕЦЗ.

Запускаются в общем безопасном наборе: python run_tests.py -v.
Внешние API в этих тестах не вызываются.
"""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.core.app_links import ANDROID_APP_URL, IOS_APP_URL, manual_app_links_environment
from app.handlers import client_ui as ui
from app.ui import client as kb


class ClientUIPureTests(unittest.TestCase):
    def test_menu_has_main_working_actions(self):
        keyboard = kb.main_keyboard()
        labels = {button.text for row in keyboard.keyboard for button in row}
        self.assertEqual(labels, kb.MENU_LABELS)
        self.assertTrue(keyboard.resize_keyboard)

    def test_unsafe_app_links_are_not_accepted(self):
        for value in (None, "", "http://example.org/app", "javascript:alert(1)",
                      "https://user:pass@example.org/app", "https://example.org/a b", "https://"):
            with self.subTest(value=value):
                self.assertIsNone(kb.verified_app_url(value))

    def test_https_app_link_is_accepted(self):
        url = "https://example.org/app"
        self.assertEqual(kb.verified_app_url(url), url)
        self.assertEqual(kb.app_keyboard(url).inline_keyboard[0][0].url, url)

    def test_not_configured_app_link_does_not_show_url_button(self):
        self.assertTrue(all(button.url is None for row in kb.app_keyboard(None).inline_keyboard for button in row))

    def test_platform_buttons_and_overrides(self):
        android_override = "https://example.org/android"
        ios_override = "https://example.org/ios"
        env = manual_app_links_environment(
            {"ECZ_APP_URL_ANDROID": android_override, "ECZ_APP_URL_IOS": IOS_APP_URL},
            {"ECZ_APP_URL_IOS": ios_override},
        )
        self.assertEqual(env, {"ECZ_APP_URL_ANDROID": android_override, "ECZ_APP_URL_IOS": ios_override})
        rows = kb.app_keyboard(android_override, ios_override).inline_keyboard
        self.assertEqual(
            [(row[0].text, row[0].url) for row in rows if row[0].url],
            [(kb.BTN_APP_ANDROID, android_override), (kb.BTN_APP_IOS, ios_override)],
        )
        self.assertEqual(manual_app_links_environment({}, {})["ECZ_APP_URL_ANDROID"], ANDROID_APP_URL)
        labels = [button.text for row in kb.main_keyboard().keyboard for button in row]
        self.assertIn(kb.BTN_APP_ANDROID, labels)
        self.assertIn(kb.BTN_APP_IOS, labels)
        self.assertNotIn(kb.BTN_APP, labels)

    def test_invalid_platform_does_not_hide_other_platform(self):
        rows = kb.app_link_rows("http://example.org/android", IOS_APP_URL)
        self.assertEqual([(row[0].text, row[0].url) for row in rows], [(kb.BTN_APP_IOS, IOS_APP_URL)])

    def test_menu_contains_replenishment_requests(self):
        self.assertIn(kb.BTN_REQUEST, kb.MENU_LABELS)
        self.assertIn(kb.BTN_MY_REQUESTS, kb.MENU_LABELS)
        self.assertNotIn(kb.BTN_ADMIN_REQUESTS, kb.MENU_LABELS)

    def test_query_fingerprint_is_short_and_repeatable(self):
        self.assertEqual(ui._key("сливки"), ui._key("сливки"))
        self.assertEqual(len(ui._key("сливки")), 10)
        self.assertNotEqual(ui._key("молоко"), ui._key("сливки"))

    def test_basic_customer_phrases(self):
        self.assertEqual(ui.normalize_customer_text("Есть сливки 33%?"), "сливки 33%")
        self.assertEqual(ui.normalize_customer_text("Найдите  сыр   моцарелла!"), "сыр моцарелла")
        self.assertEqual(ui.normalize_customer_text("молоко"), "молоко")

    def test_html_is_escaped(self):
        self.assertEqual(ui._safe("Сыр <Острый> & мёд"), "Сыр &lt;Острый&gt; &amp; мёд")

    def test_two_correct_warehouses(self):
        self.assertEqual(ui.DISPLAY_WAREHOUSE_NAMES["sample"], "Образцовый рынок")
        self.assertEqual(ui.DISPLAY_WAREHOUSE_NAMES["main"], "8 Марта, 8")

    def test_fresh_states(self):
        t = datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc)
        rows = [SimpleNamespace(warehouse_code=c, last_completed_at=t) for c in ("main", "sample")]
        text, good = ui._freshness(rows, t + timedelta(minutes=10))
        self.assertTrue(good)
        self.assertIn("11.11.2026 10:00 МСК", text)

    def test_stale_state_shows_warning(self):
        t = datetime(2026, 11, 11, 7, 0, tzinfo=timezone.utc)
        rows = [SimpleNamespace(warehouse_code=c, last_completed_at=t) for c in ("main", "sample")]
        text, good = ui._freshness(rows, t + timedelta(minutes=31))
        self.assertFalse(good)
        self.assertIn("устаревшими", text)

    def test_missing_warehouse_is_not_fresh(self):
        rows = [SimpleNamespace(warehouse_code="main", last_completed_at=datetime.now(timezone.utc))]
        text, good = ui._freshness(rows)
        self.assertFalse(good)
        self.assertIn("загружаются", text)

    def test_uuid_callback_is_shorter_than_telegram_limit(self):
        example = "f325caf9-20b0-11ee-0a80-13e3000ff1d2"
        self.assertLessEqual(len(f"ux:del:sample:{example}:200".encode("utf-8")), 64)
        self.assertLessEqual(len(f"ux:toggle:sample:{example}".encode("utf-8")), 64)


class ClientUIAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_sent_inline_prompt_searches_query_without_own_bot_name(self):
        message = SimpleNamespace(
            text="@socPublicUpdatebot Моцарелла",
            bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="socPublicUpdatebot"))),
        )
        self.assertEqual(await ui.normalize_message_search(message), "Моцарелла")
        message.text = "@anotherbot Моцарелла"
        self.assertEqual(await ui.normalize_message_search(message), "@anotherbot Моцарелла")

    async def test_search_handlers_accept_accidentally_sent_inline_prompt(self):
        message = SimpleNamespace(
            text="@socPublicUpdatebot Моцарелла", from_user=SimpleNamespace(id=1),
            bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="socPublicUpdatebot"))),
        )
        state = SimpleNamespace()
        for handler in (ui.enter_search_query, ui.friendly_fallback):
            with self.subTest(handler=handler.__name__), \
                    patch.object(ui, "_private_message", return_value=True), \
                    patch.object(ui, "_show_search", AsyncMock()) as search:
                await handler(message, state)
            search.assert_awaited_once_with(message, state, "Моцарелла", 1)

    async def test_selected_inline_card_is_not_searched_as_text(self):
        message = SimpleNamespace(text="📦 Моцарелла\n8 Марта, 8: 148 кг",
                                  via_bot=SimpleNamespace(id=42))
        with patch.object(ui, "_private_message", return_value=True), \
                patch.object(ui, "_show_search", AsyncMock()) as search:
            await ui.friendly_fallback(message, SimpleNamespace())
            await ui.enter_search_query(message, SimpleNamespace())
        search.assert_not_awaited()

    async def test_platform_menu_and_old_button_open_expected_links(self):
        for text, expected in (
            (kb.BTN_APP_ANDROID, [ANDROID_APP_URL]),
            (kb.BTN_APP_IOS, [IOS_APP_URL]),
            (kb.BTN_APP, [ANDROID_APP_URL, IOS_APP_URL]),
        ):
            with self.subTest(text=text), patch.object(ui, "settings", SimpleNamespace(
                ecz_app_url_android=ANDROID_APP_URL, ecz_app_url_ios=IOS_APP_URL,
            )), patch.object(ui, "_check_access", AsyncMock()):
                message = SimpleNamespace(text=text, answer=AsyncMock(), from_user=SimpleNamespace(id=1))
                state = SimpleNamespace(set_state=AsyncMock())
                await ui._dispatch_menu(message, state)
                keyboard = message.answer.await_args.kwargs["reply_markup"]
                self.assertEqual([row[0].url for row in keyboard.inline_keyboard if row[0].url], expected)

    async def test_old_search_page_rejected_after_new_query(self):
        callback = SimpleNamespace(
            data="ux:pg:wrongkey:2", from_user=SimpleNamespace(id=123),
            answer=AsyncMock(), message=SimpleNamespace(),
        )
        state = SimpleNamespace(get_data=AsyncMock(return_value={"ux_query": "сливки"}))
        with patch.object(ui, "_private_callback", return_value=True):
            await ui.paginate_search(callback, state)
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])
        self.assertIn("устарел", callback.answer.await_args.args[0])

    async def test_search_asking_sets_correct_state(self):
        message = SimpleNamespace(answer=AsyncMock())
        state = SimpleNamespace(set_state=AsyncMock())
        await ui._ask_search(message, state)
        state.set_state.assert_awaited_once_with(ui.CatalogStates.waiting_query)
        self.assertIn("Поиск", message.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
