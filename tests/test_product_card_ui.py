"""Контракт карточки и переходов: поиск, подборка, уведомление, фото и текст."""
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from aiogram.types import InlineKeyboardMarkup

from app.handlers import client_ui as ui
from app.integrations.moysklad.product_images import ProductImage
from app.integrations.moysklad.product_prices import ProductPrices
from app.services.product_card_service import ProductCard, WarehouseSnapshot
from app.services.purchase_profile_service import CatalogItem
from app.ui import product_card as view

ITEM_ID = str(UUID(int=1101))
NOW = datetime.now(timezone.utc)
PHOTO = ProductImage(b"photo", "product.png")
MARKUP = InlineKeyboardMarkup(inline_keyboard=[])


def card(*, ready=True, stamps=None, states=None):
    return ProductCard(
        ITEM_ID, "Соус <Острый> & мёд", "А&1", frozenset({"main"}), ready,
        {(ITEM_ID, "main"): Decimal("3.5"), (ITEM_ID, "sample"): Decimal(0)}, "кг", tuple(states or [
            WarehouseSnapshot(code, NOW) for code in ("main", "sample")]),
        CatalogItem(ITEM_ID, "Соус", "кг", {"main": Decimal("3.5"), "sample": Decimal(0)}),
        stamps if stamps is not None else {"main": NOW, "sample": NOW},
    )


def callback(*, photo=False):
    return SimpleNamespace(from_user=SimpleNamespace(id=321), message=SimpleNamespace(
        photo=[object()] if photo else [], edit_text=AsyncMock(), edit_media=AsyncMock(),
        edit_caption=AsyncMock(), answer=AsyncMock(), answer_photo=AsyncMock(), delete=AsyncMock(),
        edit_reply_markup=AsyncMock(),
    ))


class CardRenderingTests(unittest.IsolatedAsyncioTestCase):
    async def render(self, data=None, **kwargs):
        cb = callback()
        with patch.object(ui, "load_product_card", AsyncMock(return_value=data or card())) as load, \
                patch.object(ui, "show_product_card", AsyncMock()) as show:
            await ui._show_item(cb, ITEM_ID, **kwargs)
        return load, show.await_args.args[1], show.await_args.args[2]

    async def test_search_card_preserves_stock_text_and_buttons(self):
        load, text, markup = await self.render()
        load.assert_awaited_once_with(321, ITEM_ID, detailed_stock=False, include_image=True)
        self.assertIn("📦 <b>Соус &lt;Острый&gt; &amp; мёд</b>", text)
        self.assertIn("Артикул: <code>А&amp;1</code>", text)
        self.assertIn("8 Марта, 8: ✅ 3,5 кг", text)
        self.assertIn("Образцовый рынок: ❌ Нет в наличии", text)
        buttons = {b.callback_data: b.text for row in markup.inline_keyboard for b in row if b.callback_data}
        self.assertEqual(buttons[f"ux:toggle:main:{ITEM_ID}"], "🔕 Отписаться · 8 Марта, 8")
        self.assertIn(f"rq:new:{ITEM_ID}", buttons)
        self.assertIn("ux:back", buttons)
        self.assertIn("ux:subs:1", buttons)
        self.assertIn("ux:home", buttons)
        self.assertFalse(any(key.startswith("ux:original:") for key in buttons))
        self.assertTrue(any([b.callback_data for b in row] == ["ux:subs:1", "ux:home"]
                            for row in markup.inline_keyboard))
        with patch.object(ui.settings, "ecz_app_url_android", "https://example.org/android"), \
                patch.object(ui.settings, "ecz_app_url_ios", "https://example.org/ios"):
            _, compact = ui.render_item_card(card())
        self.assertTrue(any([b.url for b in row] == ["https://example.org/android", "https://example.org/ios"]
                            for row in compact.inline_keyboard))

    async def test_business_and_alert_keep_distinct_return_and_toggle_callbacks(self):
        for kwargs, prefix, back in (({"business_page": 3}, "btoggle", "ux:business:3"),
                                     ({"from_alert": True}, "ltoggle", None)):
            with self.subTest(kwargs=kwargs):
                load, text, markup = await self.render(**kwargs)
                load.assert_awaited_once_with(321, ITEM_ID, detailed_stock=True, include_image=True)
                callbacks = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
                suffix = ":3" if back else ""
                self.assertIn(f"ux:{prefix}:sample:{ITEM_ID}{suffix}", callbacks)
                self.assertEqual([c for c in callbacks if c in ("ux:back", "ux:business:3")], [back] if back else [])
                self.assertIn("8 Марта, 8 — 3,5 кг", text)

    async def test_prices_render_in_every_card_route(self):
        data = replace(card(), prices=ProductPrices(Decimal("1234.50"), Decimal("1100"), "₽"))
        for kwargs in ({}, {"business_page": 2}, {"from_alert": True}, {"refresh": True}):
            with self.subTest(kwargs=kwargs):
                _, text, _ = await self.render(data, **kwargs)
                self.assertIn("Цена продажи:</b> 1 234,50 ₽", text)
                self.assertIn("Цена САЙТ ЕЦЗ:</b> 1 100 ₽", text)

    async def test_prices_missing_equal_or_higher_are_not_shown_as_discount(self):
        for prices in (None, ProductPrices(), ProductPrices(available=False),
                       ProductPrices(Decimal(100), Decimal(100), "₽"),
                       ProductPrices(Decimal(100), Decimal(101), "₽"),
                       ProductPrices(Decimal(100), Decimal(0), "₽")):
            with self.subTest(prices=prices):
                _, text, _ = await self.render(replace(card(), prices=prices))
                self.assertIn("Цена продажи:", text)
                self.assertNotIn("Цена САЙТ ЕЦЗ:", text)
        _, text, _ = await self.render(replace(card(), prices=ProductPrices()))
        self.assertIn("не указана", text)
        _, text, _ = await self.render()
        self.assertIn("временно недоступна", text)

    async def test_missing_snapshot_does_not_claim_no_stock(self):
        _, text, _ = await self.render(card(ready=False))
        self.assertEqual(text.count("⌛ Нет актуального снимка"), 2)
        self.assertNotIn("Нет в наличии", text)

    async def test_stale_search_card_and_partial_business_snapshot_warn(self):
        _, text, _ = await self.render(card(states=[WarehouseSnapshot(c, NOW - timedelta(hours=1))
                                                  for c in ("main", "sample")]))
        self.assertIn("Количество необходимо уточнить", text)
        _, text, _ = await self.render(card(stamps={"main": NOW - timedelta(hours=1)}), business_page=1)
        self.assertIn("8 Марта, 8 — требуется обновление", text)
        self.assertIn("Образцовый рынок — нет данных", text)

    async def test_subscription_refresh_skips_image_reload(self):
        load, _, _ = await self.render(refresh=True)
        load.assert_awaited_once_with(321, ITEM_ID, detailed_stock=False, include_image=False)


class CardTelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_inline_button_sends_direct_photo_card_without_start(self):
        sent = SimpleNamespace(photo=[SimpleNamespace(file_id="photo-id")])
        bot = SimpleNamespace(send_photo=AsyncMock(return_value=sent), send_message=AsyncMock())
        with patch.object(view, "remember_photo") as remember:
            await view.send_product_card(bot, 321, "<b>Карточка</b>", MARKUP, PHOTO, item_id=ITEM_ID)
        self.assertEqual(bot.send_photo.await_args.args[0], 321)
        self.assertEqual(bot.send_photo.await_args.kwargs["caption"], "<b>Карточка</b>")
        bot.send_message.assert_not_awaited()
        remember.assert_called_once_with(ITEM_ID, sent)

    async def test_text_card_becomes_photo_with_complete_caption_and_markup(self):
        cb = callback()
        await view.show_product_card(cb, "<b>Товар</b>", MARKUP, PHOTO)
        args = cb.message.edit_media.await_args.kwargs
        self.assertEqual(args["media"].caption, "<b>Товар</b>")
        self.assertEqual(args["media"].media.data, PHOTO.content)
        self.assertIs(args["reply_markup"], MARKUP)
        cb.message.edit_text.assert_not_awaited()

    async def test_toggle_updates_caption_without_reupload(self):
        cb = callback(photo=True)
        await view.show_product_card(cb, "Подписка изменена", MARKUP, None, refresh=True)
        cb.message.edit_caption.assert_awaited_once_with(
            caption="Подписка изменена", reply_markup=MARKUP, parse_mode="HTML")
        cb.message.edit_media.assert_not_awaited()
        cb.message.delete.assert_not_awaited()

    async def test_back_from_photo_sends_text_before_removing_photo(self):
        cb = callback(photo=True)
        calls = []
        cb.message.answer.side_effect = lambda *args, **kwargs: calls.append("answer")
        cb.message.delete.side_effect = lambda: calls.append("delete")
        await ui._edit(cb, "Результаты поиска", MARKUP)
        self.assertEqual(calls, ["answer", "delete"])
        cb.message.edit_text.assert_not_awaited()

    async def test_old_photo_that_cannot_be_deleted_loses_its_buttons(self):
        cb = callback(photo=True)
        cb.message.delete.side_effect = TelegramBadRequest(method=EditMessageText(text="unit"), message="cannot delete")
        await view.edit_text(cb, "Подборка", MARKUP)
        cb.message.answer.assert_awaited_once()
        cb.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)

    async def test_missing_or_rejected_photo_keeps_full_text(self):
        for image in (None, PHOTO):
            with self.subTest(image=image):
                cb = callback()
                cb.message.edit_media.side_effect = TelegramBadRequest(
                    method=EditMessageText(text="unit"), message="PHOTO_INVALID_DIMENSIONS")
                await view.show_product_card(cb, "Полная карточка", MARKUP, image)
                cb.message.edit_text.assert_awaited_once_with(
                    "Полная карточка", reply_markup=MARKUP, parse_mode="HTML")

    async def test_long_card_keeps_photo_and_every_character_in_separate_text(self):
        cb = callback()
        text = "📦" * 600
        await view.show_product_card(cb, text, MARKUP, PHOTO)
        cb.message.answer_photo.assert_awaited_once()
        cb.message.answer.assert_awaited_once_with(text, reply_markup=MARKUP, parse_mode="HTML")
        cb.message.delete.assert_awaited_once()
        cb.message.edit_media.assert_not_awaited()
        # Подписка в длинной карточке не создаёт второго фото.
        await view.show_product_card(cb, text, MARKUP, None, refresh=True)
        cb.message.answer_photo.assert_awaited_once()

    async def test_not_modified_is_ignored_but_other_text_errors_propagate(self):
        cb = callback()
        cb.message.edit_text.side_effect = TelegramBadRequest(
            method=EditMessageText(text="unit"), message="message is not modified")
        await view.edit_text(cb, "Товар", MARKUP)
        cb.message.edit_text.side_effect = TelegramBadRequest(method=EditMessageText(text="unit"), message="can't parse entities")
        with self.assertRaises(TelegramBadRequest):
            await view.edit_text(cb, "Товар", MARKUP)
