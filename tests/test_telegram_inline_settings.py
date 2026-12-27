"""Проверка настройки живого поиска без обращения к Telegram."""

import unittest
from unittest.mock import AsyncMock

from app.integrations.telegram_inline_settings import SetMyInlineSettings, enable_inline_search


class InlineSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_enable_inline_search_uses_bot_api_and_placeholder(self):
        bot = AsyncMock(return_value=True)
        await enable_inline_search(bot)
        method = bot.await_args.args[0]
        self.assertIsInstance(method, SetMyInlineSettings)
        self.assertEqual(method.__api_method__, "setMySettings")
        self.assertTrue(method.supports_inline_queries)
        self.assertIn("название", method.inline_query_placeholder)


if __name__ == "__main__":
    unittest.main()
