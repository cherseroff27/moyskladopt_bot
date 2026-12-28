"""Public launch guards and notification boundary; no real API or DB."""
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch
import os

from app.core.production_pilot import PublicBoundary, guard_moysklad_write, PilotWriteDenied
from app import production_bot as bot
from app import production_notifications as notify


def config(**extra):
    return dict(ECZ_PRODUCTION_MODE="runtime", ECZ_NOTIFY_ACTIVATION=notify.ACTIVATION,
                ECZ_NOTIFY_MODE="canary", ECZ_NOTIFY_START_AFTER_ID="123",
                ECZ_NOTIFY_NOT_BEFORE=(datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat(),
                ECZ_NOTIFY_IDS="123,456", **extra)


class NotificationBoundaryTests(TestCase):
    def test_check_is_unarmed_and_has_no_token(self):
        self.assertIsNone(notify.validate("check", environ={"ECZ_PRODUCTION_MODE":"runtime"}))
        for key in ("BOT_TOKEN", "MOYSKLAD_TOKEN", "PRODUCT_THUMBNAIL_UPLOAD_TOKEN",
                    "ECZ_BOT_ACTIVATION", "ECZ_NOTIFY_ACTIVATION"):
            with self.assertRaises(notify.NotificationError):
                notify.validate("check", environ={"ECZ_PRODUCTION_MODE":"runtime", key:"secret"})

    def test_activation_and_once_confirmation(self):
        with self.assertRaises(notify.NotificationError):
            notify.validate("live", environ=config() | {"ECZ_NOTIFY_ACTIVATION":""})
        with self.assertRaises(notify.NotificationError):
            notify.validate("once", environ=config())
        self.assertEqual(notify.validate("once", notify.ACTIVATION, config()).event_id, 123)

    def test_no_default_watermark_time_or_mode(self):
        for key, value in (("ECZ_NOTIFY_START_AFTER_ID",""), ("ECZ_NOTIFY_START_AFTER_ID","-1"),
                           ("ECZ_NOTIFY_MODE",""), ("ECZ_NOTIFY_NOT_BEFORE",""),
                           ("ECZ_NOTIFY_NOT_BEFORE","2026-01-01T10:00:00"),
                           ("ECZ_NOTIFY_NOT_BEFORE",(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()),
                           ("ECZ_NOTIFY_IDS",""), ("ECZ_NOTIFY_IDS","1,2,3,4,5,6")):
            with self.subTest(key=key, value=value), self.assertRaises(notify.NotificationError):
                notify.validate("live", environ=config() | {key:value})

    def test_canary_intersects_only_active_and_public_excludes(self):
        active = {123,789}
        self.assertEqual(notify.validate("live", environ=config()).recipients(active), {123})
        env = config() | {"ECZ_NOTIFY_MODE":"public"}
        self.assertEqual(notify.validate("live", environ=env).recipients(active), {789})

    def test_ms_creation_requires_independent_gate(self):
        guard_moysklad_write({})
        env = {"ECZ_PRODUCTION_MODE":"runtime", "ECZ_BOT_ACTIVATION":bot.ACTIVATION}
        with self.assertRaises(PilotWriteDenied):
            guard_moysklad_write(env)
        guard_moysklad_write(env | {"ECZ_COUNTERPARTY_CREATION":"enable-counterparty-creation"})
        with self.assertRaises(PilotWriteDenied):
            guard_moysklad_write(env | {"ECZ_COUNTERPARTY_CREATION":"enable-counterparty-creation",
                                       "ECZ_BOT_ACTIVATION":"enable-pilot-polling"})


class PublicBoundaryTests(IsolatedAsyncioTestCase):
    def user(self):
        return NS(id=123, is_bot=False)

    def msg(self, id=123, type="private"):
        return NS(from_user=self.user(), chat=NS(id=id, type=type))

    async def test_unregistered_public_dm_reaches_registration_router(self):
        handler = AsyncMock(return_value="OK")
        boundary = PublicBoundary()
        self.assertEqual(await boundary(handler, NS(message=self.msg()), {}), "OK")
        handler.assert_awaited_once()

    async def test_group_and_other_chat_callbacks_never_reach_fsm(self):
        handler = AsyncMock()
        boundary = PublicBoundary()
        for event in (NS(message=self.msg(-1,"group")),
                      NS(message=self.msg(456)),
                      NS(callback_query=NS(from_user=self.user(), message=self.msg(-1,"supergroup"))),
                      NS(callback_query=NS(from_user=self.user(), inline_message_id="foo", data="admin:approve"))):
            await boundary(handler, event, {})
        handler.assert_not_awaited()

    async def test_inline_still_uses_authorized_router(self):
        handler = AsyncMock()
        boundary = PublicBoundary()
        for event in (NS(inline_query=NS(from_user=self.user(),chat_type="group")),
                      NS(callback_query=NS(from_user=self.user(), inline_message_id="foo", data="ux:inline:123"))):
            await boundary(handler, event, {})
        self.assertEqual(handler.await_count, 2)

    async def test_live_requires_explicit_pending_decision_before_imports(self):
        with patch.dict(os.environ, {"ECZ_BOT_ACTIVATION":bot.ACTIVATION, "ECZ_BOT_ACCEPT_PENDING":""}):
            with self.assertRaises(bot.BotRuntimeError):
                await bot.run(live=True)


class PublicRuntimeFlowTests(IsolatedAsyncioTestCase):
    async def test_live_runs_only_after_db_identity_telegram_and_lock(self):
        import sys
        from contextlib import asynccontextmanager
        from unittest.mock import MagicMock
        order = []

        async def db_check(engine):
            order.append("schema")

        async def telegram(_, id_):
            order.append("telegram")
            self.assertEqual(id_, 123)
            return 3

        @asynccontextmanager
        async def lock(engine, ids):
            self.assertIsNone(ids)
            order.append("lock")
            yield "live-lock"
            order.append("unlocked")

        async def supervise(connection, main):
            self.assertEqual(connection, "live-lock")
            order.append("polling")

        engine = NS(url=object(), dispose=AsyncMock())
        settings = NS(bot_token="123:" + "x"*35, admin_telegram_ids="1",
                      classification_staff_ids="", moysklad_token="value",
                      product_thumbnail_upload_token=None)
        with patch.dict(sys.modules, {
            "app.core.config": NS(settings=settings),
            "app.db.database": NS(engine=engine),
            "run_production_application": NS(check_database=db_check),
            "aiogram": NS(Bot=MagicMock()),
            "app.main": NS(main=AsyncMock()),
        }), patch.dict(os.environ, {"ECZ_BOT_ACTIVATION":bot.ACTIVATION,
                                    "ECZ_BOT_ACCEPT_PENDING":"accept"}), \
                patch.object(bot, "assert_runtime_url"), \
                patch.object(bot, "verify_telegram", side_effect=telegram), \
                patch.object(bot, "polling_lock", side_effect=lock), \
                patch.object(bot, "supervise_polling", side_effect=supervise):
            await bot.run(live=True)
        self.assertEqual(order, ["schema", "telegram", "lock", "polling", "unlocked"])
        engine.dispose.assert_awaited_once()

    async def test_lost_lock_stops_public_polling(self):
        import asyncio
        import sys
        from unittest.mock import MagicMock
        conn = MagicMock()
        conn.scalar = AsyncMock(return_value=False)
        stopped = asyncio.Event()

        async def public(**kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch.dict(sys.modules, {"sqlalchemy":NS(text=lambda query:query)}), \
                patch.object(bot.asyncio, "sleep", AsyncMock()):
            with self.assertRaises(bot.BotRuntimeError):
                await bot.supervise_polling(conn, public)
        self.assertTrue(stopped.is_set())
