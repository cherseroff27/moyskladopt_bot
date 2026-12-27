"""Контракт раздела «Мои подписки»: текст, склады, страницы и удаление."""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

from aiogram.types import CallbackQuery, User

from app.handlers import client_ui as ui
from app.services import subscription_list_service as backend
from app.ui.client import BTN_SUBSCRIPTIONS
from app.ui.formatting import format_msk

NOW = datetime.now(timezone.utc)
IDS = [str(UUID(int=3100 + index)) for index in range(11)]


def callback(data="ux:subs:1"):
    return CallbackQuery(id="unit", from_user=User(id=321, is_bot=False, first_name="Клиент"),
                         chat_instance="unit", data=data)


def entry(index, warehouse="main", name=None):
    return (SimpleNamespace(warehouse_code=warehouse),
            SimpleNamespace(moysklad_id=IDS[index], name=name or f"Товар {index}"))


class SubscriptionListViewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.message = SimpleNamespace(from_user=SimpleNamespace(id=321), answer=AsyncMock())
        self.entries = [entry(0, name="Сыр <Острый> & мёд"), entry(0, "sample", "Сыр <Острый> & мёд")]
        self.session = AsyncMock()
        self.states = [SimpleNamespace(warehouse_code=code, last_completed_at=NOW)
                       for code in ("main", "sample")]
        rows = MagicMock()
        rows.all.side_effect = lambda: self.states
        self.session.scalars.return_value = rows
        self.factory = MagicMock()
        self.factory.return_value.__aenter__.return_value = self.session
        self.listing = AsyncMock(side_effect=lambda *args, **kwargs: self.entries)
        self.ready = AsyncMock(return_value=True)
        self.quantities = AsyncMock(return_value={(IDS[0], "main"): Decimal("2.5")})
        self.units = AsyncMock(return_value={IDS[0]: "кг"})
        for name, value in (("async_session_factory", self.factory), ("list_subscriptions", self.listing),
                            ("warehouse_snapshot_ready", self.ready), ("get_warehouse_quantities", self.quantities),
                            ("get_unit_labels", self.units)):
            p = patch.object(backend, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def render(self, page=1):
        await ui._show_subscriptions(self.message, page)
        call = self.message.answer.await_args
        return call.args[0], call.kwargs["reply_markup"]

    async def test_exact_text_and_separate_delete_buttons_for_same_product_on_two_warehouses(self):
        text, keyboard = await self.render()
        self.assertEqual(text,
            "🔔 <b>Мои подписки</b> · страница 1\n\n"
            "<b>1. Сыр &lt;Острый&gt; &amp; мёд</b>\n   8 Марта, 8 · ✅ 2,5 кг\n\n"
            "<b>2. Сыр &lt;Острый&gt; &amp; мёд</b>\n   Образцовый рынок · ❌ Нет в наличии\n\n"
            f"Обновлено: {format_msk(NOW)}")
        self.assertEqual([row[0].callback_data for row in keyboard.inline_keyboard],
                         [f"ux:del:main:{IDS[0]}:1", f"ux:del:sample:{IDS[0]}:1", "ux:search", "ux:home"])
        self.assertEqual(self.message.answer.await_args.kwargs["parse_mode"], "HTML")

    async def test_incomplete_snapshot_and_stale_dates_keep_distinct_warnings(self):
        self.ready.return_value = False
        text, _ = await self.render()
        self.assertEqual(text.count("⌛ Остатки загружаются"), 2)
        self.assertNotIn("Нет в наличии", text)
        self.quantities.assert_not_awaited()
        self.ready.return_value = True
        self.states = [SimpleNamespace(warehouse_code=code, last_completed_at=NOW - timedelta(hours=1))
                       for code in ("main", "sample")]
        self.units.return_value = {}
        text, _ = await self.render()
        self.assertIn("✅ 2,5 ед. учёта", text)
        self.assertIn("⚠️ Данные могут быть устаревшими.", text)

    async def test_lookahead_controls_pager_without_becoming_a_visible_subscription(self):
        self.entries = [entry(index) for index in range(11)]
        for page, first_number, expected in ((1, 1, ["Следующая ▶️"]),
                                              (2, 11, ["◀️ Предыдущая", "Следующая ▶️"]),
                                              (200, 1991, ["◀️ Предыдущая"])):
            with self.subTest(page=page):
                text, keyboard = await self.render(page)
                self.assertIn(f"<b>{first_number}. Товар 0</b>", text)
                self.assertNotIn("Товар 10", text)
                deletes = [b for row in keyboard.inline_keyboard for b in row
                           if (b.callback_data or "").startswith("ux:del:")]
                self.assertEqual(len(deletes), 10)
                self.assertTrue(all(b.callback_data.endswith(f":{page}") for b in deletes))
                pager = [b for row in keyboard.inline_keyboard for b in row
                         if (b.callback_data or "").startswith("ux:subs:")]
                self.assertEqual([b.text for b in pager], expected)

    async def test_empty_list_and_exhausted_page_return_to_first_page(self):
        self.entries = []
        text, keyboard = await self.render()
        self.assertIn("Здесь пока нет подписок.", text)
        self.assertNotIn("Обновлено", text)
        self.assertEqual([row[0].callback_data for row in keyboard.inline_keyboard], ["ux:search", "ux:home"])
        self.listing.reset_mock()
        text, _ = await self.render(200)
        self.assertIn("страница 1", text)
        self.assertEqual([c.kwargs["page"] for c in self.listing.await_args_list], [200, 1])

    async def test_callback_edits_the_same_list_as_message_entry(self):
        text, keyboard = await self.render()
        cb = callback()
        with patch.object(ui, "_edit", AsyncMock()) as edit:
            await ui._show_subscriptions(cb, 1)
            edit.assert_awaited_once_with(cb, text, keyboard)

    async def test_denied_access_and_invalid_pages_do_not_send_list(self):
        for page in (0, 201, "2"):
            with self.subTest(page=page), self.assertRaises(ValueError):
                await self.render(page)
        self.factory.assert_not_called()
        self.listing.side_effect = ui.SubscriptionAccessError("Закрыт")
        with self.assertRaises(ui.SubscriptionAccessError):
            await self.render()
        self.ready.assert_not_awaited()
        self.message.answer.assert_not_awaited()


class SubscriptionListNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_menu_and_pagination_preserve_their_entry_points(self):
        message = SimpleNamespace(text="/subscriptions 2", from_user=SimpleNamespace(id=321), answer=AsyncMock())
        state = SimpleNamespace(set_state=AsyncMock())
        with patch.object(ui, "_private_message", return_value=True), \
                patch.object(ui, "_private_callback", return_value=True), \
                patch.object(ui, "_check_access", AsyncMock()), \
                patch.object(ui, "_show_subscriptions", AsyncMock()) as show, \
                patch.object(CallbackQuery, "answer", AsyncMock()):
            await ui.command_subscriptions(message, state)
            show.assert_awaited_once_with(message, 2)
            show.reset_mock()
            message.text = BTN_SUBSCRIPTIONS
            await ui.menu_button(message, state)
            show.assert_awaited_once_with(message, 1)
            show.reset_mock()
            cb = callback("ux:subs:3")
            await ui.paginate_subscriptions(cb, state)
            show.assert_awaited_once_with(cb, 3)

    async def test_delete_uses_authenticated_user_and_warehouse_then_refreshes_current_page(self):
        for removed, expected in ((True, "Подписка удалена"), (False, "Подписка уже удалена")):
            cb = callback(f"ux:del:sample:{IDS[0]}:2")
            factory = MagicMock()
            session = AsyncMock()
            session.begin = MagicMock()
            factory.return_value.__aenter__.return_value = session
            with self.subTest(removed=removed), patch.object(ui, "_private_callback", return_value=True), \
                    patch.object(ui, "async_session_factory", factory), \
                    patch.object(ui, "remove_subscription", AsyncMock(return_value=removed)) as remove, \
                    patch.object(ui, "_show_subscriptions", AsyncMock()) as show, \
                    patch.object(CallbackQuery, "answer", AsyncMock()) as answer:
                await ui.delete_subscription(cb)
                self.assertEqual(remove.await_args.args[1:], (321, IDS[0]))
                self.assertEqual(remove.await_args.kwargs, {"warehouse_code": "sample"})
                show.assert_awaited_once_with(cb, 2)
                answer.assert_awaited_once_with(expected)

    async def test_group_and_invalid_delete_buttons_cannot_mutate_subscription(self):
        with patch.object(ui, "_private_callback", return_value=False), \
                patch.object(ui, "remove_subscription", AsyncMock()) as remove, \
                patch.object(CallbackQuery, "answer", AsyncMock()):
            await ui.delete_subscription(callback(f"ux:del:main:{IDS[0]}:1"))
        remove.assert_not_awaited()
        with patch.object(ui, "_private_callback", return_value=True), \
                patch.object(ui, "async_session_factory") as factory, \
                patch.object(CallbackQuery, "answer", AsyncMock()):
            await ui.delete_subscription(callback(f"ux:del:bad:{IDS[0]}:1"))
        factory.assert_not_called()
