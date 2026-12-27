"""Inline searches cannot bypass registration; image IDs are optional."""
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from aiogram.types import InlineQueryResultArticle

from app.handlers import inline_search as ui
from app.services.inline_catalog_search import InlineItem, InlinePage

ITEM = InlineItem(str(UUID(int=42)), "Сыр <Моцарелла>", "S-42", "кг",
                  {"main": Decimal(4), "sample": Decimal(0)})


class InlineSearchTests(unittest.IsolatedAsyncioTestCase):
    def test_article_always_has_title_with_or_without_thumbnail(self):
        with patch.object(ui, "thumbnail_url", return_value=None):
            row = ui.build_results((ITEM,), stock_fresh=True)[0]
            self.assertIsInstance(row, InlineQueryResultArticle)
            self.assertIn("&lt;Моцарелла&gt;", row.input_message_content.message_text)
            self.assertIn("8 Марта, 8: 4 кг", row.description)
            self.assertEqual(row.reply_markup.inline_keyboard[0][0].callback_data,
                             f"ux:inline:{ITEM.item_id}")
        with patch.object(ui, "thumbnail_url", return_value="https://media.example.org/image.jpg"):
            row = ui.build_results((ITEM,), stock_fresh=False)[0]
            self.assertIsInstance(row, InlineQueryResultArticle)
            self.assertEqual(row.title, ITEM.name)
            self.assertEqual(row.thumbnail_url, "https://media.example.org/image.jpg")
            self.assertIn("требуют обновления", row.description)

    async def test_unapproved_client_sees_no_catalogue(self):
        from app.services.stock_subscription_service import SubscriptionAccessError
        query = SimpleNamespace(from_user=SimpleNamespace(id=1), query="сыр", offset="", answer=AsyncMock())
        with patch.object(ui, "load_inline_page", AsyncMock(side_effect=SubscriptionAccessError("Закрыто"))):
            await ui.search_inline(query)
        query.answer.assert_awaited_once_with([], cache_time=0, is_personal=True)

    async def test_authorized_request_answers_personally_without_moysklad_calls(self):
        query = SimpleNamespace(from_user=SimpleNamespace(id=1), query="сыр", offset="", answer=AsyncMock(),
                                bot=SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot"))))
        with patch.object(ui, "load_inline_page", AsyncMock(return_value=InlinePage((ITEM,), "", True))) as load, \
                patch.object(ui, "thumbnail_url", return_value=None):
            await ui.search_inline(query)
        load.assert_awaited_once_with(1, "сыр", offset="")
        self.assertEqual(query.answer.await_args.kwargs["cache_time"], 0)
        self.assertTrue(query.answer.await_args.kwargs["is_personal"])
        self.assertEqual(query.answer.await_args.args[0][0].id, ITEM.item_id)

    async def test_inline_button_opens_card_in_private_chat_without_start(self):
        callback = SimpleNamespace(
            data=f"ux:inline:{ITEM.item_id}", from_user=SimpleNamespace(id=42),
            bot=SimpleNamespace(), message=None, inline_message_id="inline-message",
            answer=AsyncMock(),
        )
        card = SimpleNamespace(image=None)
        with patch.object(ui, "load_product_card", AsyncMock(return_value=card)) as load, \
                patch.object(ui, "render_item_card", return_value=("Карточка", "buttons")), \
                patch.object(ui, "send_product_card", AsyncMock()) as send:
            await ui.open_inline_card(callback)
        load.assert_awaited_once_with(42, ITEM.item_id, detailed_stock=True)
        send.assert_awaited_once_with(callback.bot, 42, "Карточка", "buttons", None,
                                      item_id=ITEM.item_id)
        callback.answer.assert_awaited_once()
