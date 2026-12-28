"""D7.1 guards are tested without Telegram or production data."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from app.core.production_pilot import PilotBoundary, PilotWriteDenied, guard_moysklad_write, PILOT_ACTIVATION
from app import production_bot as runtime


def message(user=11, chat=11, kind="private", is_bot=False):
    return NS(from_user=NS(id=user, is_bot=is_bot), chat=NS(id=chat, type=kind))


def method(name, **kwargs):
    return NS(__api_method__=name, **kwargs)


class PilotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guard = PilotBoundary(frozenset({11, 22}))

    async def test_unlisted_and_group_updates_never_hit_handler(self):
        handler = AsyncMock()
        for event in (NS(message=message(user=33, chat=33)),
                      NS(message=message(chat=-100, kind="supergroup")),
                      NS(message=message(chat=22)),
                      NS(message=message(is_bot=True)),
                      NS(edited_message=message())):
            await self.guard(handler, event, {})
        handler.assert_not_awaited()

    async def test_private_message_runs_handler(self):
        handler = AsyncMock(return_value="ok")
        event = NS(message=message())
        self.assertEqual(await self.guard(handler, event, {}), "ok")
        handler.assert_awaited_once_with(event, {})

    async def test_outgoing_recipient_and_methods(self):
        send = AsyncMock()
        for request in (method("sendMessage", chat_id=33), method("sendMessage", chat_id="11"),
                        method("editMessageText", chat_id=11, inline_message_id="a"),
                        method("setMyCommands"), method("deleteWebhook"), method("answerInlineQuery")):
            with self.assertRaises(PermissionError):
                await self.guard.outgoing(send, None, request)
        send.assert_not_awaited()
        request = method("sendPhoto", chat_id=22)
        await self.guard.outgoing(send, None, request)
        send.assert_awaited_once_with(None, request)
        self.assertTrue(self.guard.allowed_method(method("getUpdates")))

    async def test_inline_own_chat_and_context_only(self):
        async def handler(*args):
            self.assertTrue(self.guard.allowed_method(method("answerInlineQuery", inline_query_id="test",
                                                            is_personal=True, cache_time=0)))
            self.assertFalse(self.guard.allowed_method(method("answerInlineQuery", inline_query_id="test",
                                                             is_personal=False, cache_time=0)))
            self.assertFalse(self.guard.allowed_method(method("answerInlineQuery", inline_query_id="wrong",
                                                             is_personal=True, cache_time=0)))
        event = NS(inline_query=NS(from_user=NS(id=11, is_bot=False), id="test", chat_type="sender"))
        await self.guard(handler, event, {})
        self.assertFalse(self.guard.allowed_method(method("answerInlineQuery", inline_query_id="test",
                                                         is_personal=True, cache_time=0)))
        handler = AsyncMock()
        for chat in ("private", "group", "supergroup", "channel", None):
            event.inline_query.chat_type = chat
            await self.guard(handler, event, {})
        handler.assert_not_awaited()

    async def test_callback_requires_sender_and_current_query(self):
        async def handler(*args):
            self.assertTrue(self.guard.allowed_method(method("answerCallbackQuery", callback_query_id="q")))
            self.assertFalse(self.guard.allowed_method(method("answerCallbackQuery", callback_query_id="other")))
        event = NS(callback_query=NS(id="q", from_user=NS(id=11, is_bot=False), message=message()))
        await self.guard(handler, event, {})
        self.assertFalse(self.guard.allowed_method(method("answerCallbackQuery", callback_query_id="q")))
        handler = AsyncMock()
        event.callback_query.message = message(chat=-100, kind="group")
        await self.guard(handler, event, {})
        handler.assert_not_awaited()

    async def test_public_polling_without_activation_denied(self):
        with self.assertRaises(runtime.BotRuntimeError):
            await runtime.run(live=True)

    def test_pilot_participant_configuration(self):
        staff, admin = {22}, {11}
        for ids in ("", "11", "11,33", "11,22", "11,22,22,33"):
            with self.assertRaises(runtime.BotRuntimeError):
                runtime.validate_pilot_ids(admin, staff, {"ECZ_BOT_PILOT_IDS": ids})
        self.assertEqual(runtime.validate_pilot_ids(admin, staff, {"ECZ_BOT_PILOT_IDS": "11,22,33"}),
                         frozenset({11,22,33}))

    def test_ms_creation_blocked_in_pilot_but_not_local(self):
        with self.assertRaises(PilotWriteDenied):
            guard_moysklad_write({"ECZ_BOT_ACTIVATION": PILOT_ACTIVATION})
        guard_moysklad_write({})
