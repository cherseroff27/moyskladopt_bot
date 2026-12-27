"""Проверки подбора и навигации раздела «Для вашего бизнеса»."""
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from app.handlers import client_ui as ui
from app.services.purchase_profile_service import CatalogItem, build_profile
from app.ui.client import BTN_BUSINESS, main_keyboard

NOW = datetime(2026, 11, 13, 7, tzinfo=timezone.utc)
PRODUCT_ID = str(UUID(int=1))


def profile_for(names, *, stamps=None, business="Ресторан"):
    catalog = {}
    for index, name in enumerate(names, 1):
        item_id = str(UUID(int=index))
        catalog[item_id] = CatalogItem(item_id, name, "шт", {"main": Decimal(3), "sample": Decimal(0)})
    return build_profile(today=date(2026, 11, 13), business_type=business, snapshot_status="loaded",
                         snapshot_period=(date(2026, 5, 18), date(2026, 11, 14)), lines=[], catalog=catalog,
                         warehouse_snapshots=stamps or {}, limit=20)


class BusinessViewTests(unittest.TestCase):
    def test_real_examples_match_product_type(self):
        profile = profile_for(["Дрожжи для кулича", "Горбуша в томат соусе 250гр ГОСТ",
                               "Вилка Крафт Био 52165", "Соус томатный", "Контейнер крафт",
                               "Соусник с крышкой", "Рисовая бумага для спринг-роллов"])
        recommendations = {entry.product.name: entry.reason for entry in profile.recommendations}
        self.assertNotIn("Вилка Крафт Био 52165", recommendations)
        self.assertIn("Мясо, рыба и морепродукты", recommendations["Горбуша в томат соусе 250гр ГОСТ"])
        self.assertIn("Соусы и заправки", recommendations["Соус томатный"])
        self.assertIn("Упаковка для еды", recommendations["Контейнер крафт"])
        self.assertIn("Упаковка для еды", recommendations["Соусник с крышкой"])
        self.assertNotIn("Рисовая бумага для спринг-роллов", recommendations)

    def test_generic_food_production_avoids_specialty_ingredients(self):
        profile = profile_for(["Дрожжи для кулича", "Горбуша в томате", "Соус томатный",
                               "Контейнер крафт"], business="Пищевое производство")
        self.assertEqual([item.product.name for item in profile.recommendations], ["Контейнер крафт"])

    def test_button_added_to_active_menu(self):
        self.assertIn(BTN_BUSINESS, {button.text for row in main_keyboard().keyboard for button in row})

    def test_fresh_stock_per_warehouse_and_escaped_name(self):
        profile = profile_for(["Соус <Острый> & мёд"], stamps={"main": NOW, "sample": NOW})
        rendered, keyboard = ui._business_view(profile, 1, now=NOW)
        self.assertIn("Соус &lt;Острый&gt; &amp; мёд", rendered)
        self.assertIn("8 Марта, 8 — 3 шт", rendered)
        self.assertIn("Образцовый рынок — нет в наличии", rendered)
        self.assertIn("10:00 МСК", rendered)
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, f"ux:bitem:{PRODUCT_ID}:1")

    def test_stale_stock_and_missing_snapshot_are_distinct(self):
        profile = profile_for(["Соус"], stamps={"main": NOW - timedelta(minutes=31)})
        rendered, _ = ui._business_view(profile, 1, now=NOW)
        self.assertIn("8 Марта, 8 — требуется обновление", rendered)
        self.assertIn("Образцовый рынок — нет данных", rendered)
        self.assertNotIn("3 шт", rendered)

    def test_second_page_keeps_return_page_in_product_button(self):
        profile = profile_for([f"Соус {i}" for i in range(5)])
        rendered, keyboard = ui._business_view(profile, 2, now=NOW)
        self.assertIn("Страница 2 из 2", rendered)
        self.assertTrue(keyboard.inline_keyboard[0][0].callback_data.endswith(":2"))
        self.assertEqual(keyboard.inline_keyboard[1][0].callback_data, "ux:business:1")
        self.assertLessEqual(len(f"ux:btoggle:sample:{PRODUCT_ID}:5".encode()), 64)

    def test_empty_profile_links_to_catalog(self):
        rendered, keyboard = ui._business_view(profile_for(["Дрожжи"], business="Другое"), 1, now=NOW)
        self.assertIn("подборки пока нет", rendered)
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "ux:business:refresh")
        self.assertEqual(keyboard.inline_keyboard[1][0].callback_data, "ux:search")


class BusinessNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_menu_uses_authenticated_profile(self):
        message = SimpleNamespace(text=BTN_BUSINESS, from_user=SimpleNamespace(id=321), answer=AsyncMock())
        state = SimpleNamespace(set_state=AsyncMock())
        with patch.object(ui, "_private_message", return_value=True), \
                patch.object(ui, "require_active_client", new_callable=AsyncMock) as access, \
                patch.object(ui, "async_session_factory") as factory, \
                patch.object(ui, "load_manual_business_profile", new_callable=AsyncMock) as load:
            factory.return_value.__aenter__.return_value = AsyncMock()
            access.return_value = SimpleNamespace(id=172)
            load.return_value = profile_for(["Соус"])
            state.get_data = AsyncMock(return_value={})
            state.update_data = AsyncMock()
            await ui.menu_button(message, state)
        self.assertEqual(access.await_args.args[1], 321)
        self.assertEqual(load.await_args.args[1], 172)
        self.assertEqual(load.await_args.kwargs["selected_ids"], None)
        self.assertEqual(len(state.update_data.await_args.kwargs["ux_business_ids"]), 1)
        self.assertIn("Для вашего бизнеса", message.answer.await_args.args[0])

    async def test_access_denied_stops_profile_query(self):
        message = SimpleNamespace(text=BTN_BUSINESS, from_user=SimpleNamespace(id=321), answer=AsyncMock())
        state = SimpleNamespace(set_state=AsyncMock())
        with patch.object(ui, "_private_message", return_value=True), \
                patch.object(ui, "require_active_client", new_callable=AsyncMock) as access, \
                patch.object(ui, "async_session_factory") as factory, \
                patch.object(ui, "load_manual_business_profile", new_callable=AsyncMock) as load:
            factory.return_value.__aenter__.return_value = AsyncMock()
            access.side_effect = ui.SubscriptionAccessError("Доступ закрыт")
            await ui.menu_button(message, state)
        load.assert_not_awaited()
        self.assertIn("подтверждения регистрации", message.answer.await_args.args[0])

    async def test_group_callback_cannot_open_profile(self):
        callback = SimpleNamespace(data="ux:business:1", answer=AsyncMock())
        with patch.object(ui, "_private_callback", return_value=False), \
                patch.object(ui, "_show_business", new_callable=AsyncMock) as show:
            await ui.paginate_business(callback, None)
        show.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_product_page_passes_through_to_existing_card(self):
        callback = SimpleNamespace(data=f"ux:bitem:{PRODUCT_ID}:3", answer=AsyncMock())
        state = SimpleNamespace(set_state=AsyncMock())
        with patch.object(ui, "_private_callback", return_value=True), \
                patch.object(ui, "_show_item", new_callable=AsyncMock) as show:
            await ui.open_item(callback, state)
        show.assert_awaited_once_with(callback, PRODUCT_ID, business_page=3)

    async def test_invalid_page_rejected_before_loading(self):
        callback = SimpleNamespace(data="ux:business:100", answer=AsyncMock())
        with patch.object(ui, "_private_callback", return_value=True), \
                patch.object(ui, "_show_business", new_callable=AsyncMock) as show:
            await ui.paginate_business(callback, None)
        show.assert_not_awaited()
        self.assertTrue(callback.answer.await_args.kwargs["show_alert"])

    async def test_page_reuses_selection_and_refresh_requests_new_selection(self):
        state = SimpleNamespace(set_state=AsyncMock())
        with patch.object(ui, "_private_callback", return_value=True), \
                patch.object(ui, "_show_business", new_callable=AsyncMock) as show:
            for value in ("ux:business:2", "ux:business:refresh"):
                callback = SimpleNamespace(data=value, answer=AsyncMock())
                await ui.paginate_business(callback, state)
            self.assertEqual(show.await_args_list[0].args[1:], (2, state))
            self.assertFalse(show.await_args_list[0].kwargs['refresh'])
            self.assertEqual(show.await_args_list[1].args[1:], (1, state))
            self.assertTrue(show.await_args_list[1].kwargs['refresh'])
