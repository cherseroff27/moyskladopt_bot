"""Поведение поиска до и после переноса загрузки данных в сервис."""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

from aiogram.types import CallbackQuery, User

from app.handlers import client_ui as ui
from app.services import catalog_search_service as backend
from app.ui.formatting import format_msk

NOW = datetime.now(timezone.utc)
IDS = [str(UUID(int=2100 + index)) for index in range(6)]


def callback(data="ux:back"):
    return CallbackQuery(id="unit", from_user=User(id=321, is_bot=False, first_name="Клиент"),
                         chat_instance="unit", data=data)


class SearchViewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = SimpleNamespace(from_user=SimpleNamespace(id=321), answer=AsyncMock())
        self.state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        self.items = [SimpleNamespace(moysklad_id=IDS[0], name="Сыр <Острый> & мёд"),
                      SimpleNamespace(moysklad_id=IDS[1], name="Сыр второй")]
        self.session = AsyncMock()
        self.states = [SimpleNamespace(warehouse_code=code, last_completed_at=NOW)
                       for code in ("main", "sample")]
        result = MagicMock()
        result.all.side_effect = lambda: self.states
        self.session.scalars.return_value = result
        self.factory = MagicMock()
        self.factory.return_value.__aenter__.return_value = self.session
        self.find = AsyncMock(side_effect=lambda *args, **kwargs: self.items)
        self.ready = AsyncMock(return_value=True)
        self.access = AsyncMock()
        self.quantities = AsyncMock(return_value={(IDS[0], "main"): Decimal("2.5"),
                                                 (IDS[0], "sample"): Decimal(1)})
        self.units = AsyncMock(return_value={IDS[0]: "кг"})
        for name, value in (("async_session_factory", self.factory), ("require_active_client", self.access),
                            ("warehouse_snapshot_ready", self.ready), ("find_items", self.find),
                            ("get_warehouse_quantities", self.quantities), ("get_unit_labels", self.units)):
            p = patch.object(backend, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def render(self, query="  сыр  &  ", page=1):
        await ui._show_search(self.message, self.state, query, page)
        call = self.message.answer.await_args
        return call.args[0], call.kwargs["reply_markup"]

    async def test_result_text_units_escaping_buttons_and_saved_search(self):
        text, keyboard = await self.render()
        self.assertEqual(text,
            "🔎 <b>Результаты поиска: сыр &amp;</b>\n"
            "Страница 1 · нажмите на товар, чтобы узнать детали.\n\n"
            "<b>1. Сыр &lt;Острый&gt; &amp; мёд</b>\n"
            "   🏬 8 Марта, 8: 2,5 кг · 📍 Образцовый рынок: 1 кг\n\n"
            "<b>2. Сыр второй</b>\n"
            "   🏬 8 Марта, 8: 0 ед. учёта · 📍 Образцовый рынок: 0 ед. учёта\n\n"
            f"Обновлено: {format_msk(NOW)}")
        self.assertEqual([row[0].callback_data for row in keyboard.inline_keyboard],
                         [f"ux:item:{IDS[0]}", f"ux:item:{IDS[1]}", "ux:search", "ux:home"])
        self.state.update_data.assert_awaited_once_with(ux_query="сыр &", ux_page=1, ux_key=ui._key("сыр &"))
        self.state.set_state.assert_awaited_once_with(None)
        self.assertEqual(self.message.answer.await_args.kwargs["parse_mode"], "HTML")

    async def test_sixth_item_only_controls_next_page_and_max_page_is_bounded(self):
        self.items = [SimpleNamespace(moysklad_id=IDS[i], name=f"Сыр {i}") for i in range(6)]
        for page, expected_number, expected_pager in (
            (1, 1, ["Далее ▶️"]), (2, 6, ["◀️ Назад", "Далее ▶️"]), (200, 996, ["◀️ Назад"]),
        ):
            with self.subTest(page=page):
                text, keyboard = await self.render("сыр", page)
                self.assertIn(f"<b>{expected_number}. Сыр 0</b>", text)
                self.assertNotIn("Сыр 5", text)
                product_buttons = [b for row in keyboard.inline_keyboard for b in row
                                   if (b.callback_data or "").startswith("ux:item:")]
                self.assertEqual(len(product_buttons), 5)
                pager = [b for row in keyboard.inline_keyboard for b in row
                         if (b.callback_data or "").startswith("ux:pg:")]
                self.assertEqual([b.text for b in pager], expected_pager)
                self.assertTrue(all(b.callback_data.startswith(f"ux:pg:{ui._key('сыр')}:") for b in pager))

    async def test_empty_first_page_and_exhausted_later_page_keep_distinct_messages(self):
        self.items = []
        text, keyboard = await self.render()
        self.assertEqual(text, "🔎 По запросу <b>сыр &amp;</b> ничего не найдено.\nПопробуйте другое название или артикул.")
        self.assertEqual([row[0].callback_data for row in keyboard.inline_keyboard], ["ux:search", "ux:home"])
        text, keyboard = await self.render("сыр", 2)
        self.assertEqual(text, "На этой странице товаров больше нет. Вернитесь назад.")
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, f"ux:pg:{ui._key('сыр')}:1")

    async def test_incomplete_stock_snapshot_preserves_search_state_and_does_not_query_catalog(self):
        self.ready.return_value = False
        text, _ = await self.render()
        self.assertEqual(text, "⌛ Остатки ещё загружаются. Попробуйте поиск немного позже.")
        with patch.object(ui, "_edit", AsyncMock()) as edit:
            cb = callback()
            await ui._show_search(cb, self.state, "сыр", 1)
            self.assertEqual(edit.await_args.args[1], text)
        self.find.assert_not_awaited()
        self.units.assert_not_awaited()
        self.quantities.assert_not_awaited()
        self.state.update_data.assert_not_awaited()
        self.state.set_state.assert_not_awaited()

    async def test_stale_snapshot_and_unknown_unit_remain_visible(self):
        self.states = [SimpleNamespace(warehouse_code=code, last_completed_at=NOW - timedelta(hours=1))
                       for code in ("main", "sample")]
        text, _ = await self.render()
        self.assertIn("⚠️ Данные могут быть устаревшими.", text)
        self.assertIn("0 ед. учёта", text)

    async def test_callback_edits_the_same_result_that_message_search_sends(self):
        text, keyboard = await self.render("сыр")
        with patch.object(ui, "_edit", AsyncMock()) as edit:
            cb = callback()
            await ui._show_search(cb, self.state, "сыр", 1)
            edit.assert_awaited_once_with(cb, text, keyboard)

    async def test_access_denied_never_loads_search_data_or_changes_fsm(self):
        self.access.side_effect = ui.SubscriptionAccessError("Закрыт")
        with self.assertRaises(ui.SubscriptionAccessError):
            await self.render()
        self.find.assert_not_awaited()
        self.ready.assert_not_awaited()
        self.state.update_data.assert_not_awaited()
        self.message.answer.assert_not_awaited()

    async def test_bad_query_or_page_is_rejected_before_opening_database(self):
        for query, page in (("x", 1), ("сыр", 0), ("сыр", 201), ("сыр", "2")):
            with self.subTest(query=query, page=page), self.assertRaises(ValueError):
                await self.render(query, page)
        self.factory.assert_not_called()


class SearchNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_find_command_and_customer_phrase_keep_search_entry_points(self):
        message = SimpleNamespace(text="/find сыр", from_user=SimpleNamespace(id=321), answer=AsyncMock())
        state = SimpleNamespace(set_state=AsyncMock())
        with patch.object(ui, "_private_message", return_value=True), \
                patch.object(ui, "_check_access", AsyncMock()), patch.object(ui, "_show_search", AsyncMock()) as show:
            await ui.command_find(message, state)
            show.assert_awaited_once_with(message, state, "сыр", 1)
            show.reset_mock()
            message.text = "Есть сыр моцарелла?"
            await ui.enter_search_query(message, state)
            show.assert_awaited_once_with(message, state, "сыр моцарелла", 1)
            show.reset_mock()
            message.text = "Найди сыр!"
            await ui.friendly_fallback(message, state)
            show.assert_awaited_once_with(message, state, "сыр", 1)

    async def test_valid_next_page_uses_saved_query_and_fingerprint(self):
        cb = callback(f"ux:pg:{ui._key('сыр')}:2")
        state = SimpleNamespace(get_data=AsyncMock(return_value={"ux_query": "сыр"}))
        with patch.object(ui, "_private_callback", return_value=True), \
                patch.object(ui, "_show_search", AsyncMock()) as show, \
                patch.object(CallbackQuery, "answer", AsyncMock()):
            await ui.paginate_search(cb, state)
        show.assert_awaited_once_with(cb, state, "сыр", 2)

    async def test_back_from_product_preserves_query_and_page(self):
        cb = callback()
        state = SimpleNamespace(get_data=AsyncMock(return_value={"ux_query": "сыр", "ux_page": 3}))
        with patch.object(ui, "_private_callback", return_value=True), \
                patch.object(ui, "_show_search", AsyncMock()) as show, \
                patch.object(CallbackQuery, "answer", AsyncMock()):
            await ui.back_to_search(cb, state)
        show.assert_awaited_once_with(cb, state, "сыр", 3)
