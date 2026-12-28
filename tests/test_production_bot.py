"""D3b: verify the bot launch boundary without real Telegram or database."""
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.production_bot_guard import guard_polling, _POLLING_PERMIT
from app.db import production_safety as safety
from app import production_bot as runtime

def url(**changes):
    return SimpleNamespace(**(dict(host=safety.HOST, port=safety.PORT,
        database=safety.DATABASE, username=safety.USER,
        drivername="postgresql+asyncpg") | changes))

def settings(**changes):
    return SimpleNamespace(**(dict(bot_token="123456789:" + "x"*35,
        admin_telegram_ids="111, 222", classification_staff_ids="333",
        moysklad_token="", product_thumbnail_upload_token=None) | changes))


class BotBoundaryTests(unittest.TestCase):
    def test_local_polling_remains_allowed(self):
        with patch.dict(os.environ, {safety.MODE:""}):
            guard_polling(url(host="localhost", port=55432,
                              database="moyskladopt_bot_test_db", username="local"))

    def test_direct_runtime_is_denied(self):
        with patch.dict(os.environ, {safety.MODE:safety.RUNTIME}):
            for permit in (None, True, object()):
                with self.assertRaises(safety.ProductionSafetyError):
                    guard_polling(url(), permit)
            guard_polling(url(), _POLLING_PERMIT)
            with self.assertRaises(safety.ProductionSafetyError):
                guard_polling(url(host="wrong"), _POLLING_PERMIT)
        with patch.dict(os.environ, {safety.MODE:safety.BOOTSTRAP}):
            with self.assertRaises(safety.ProductionSafetyError):
                guard_polling(url(), _POLLING_PERMIT)

    def test_check_accepts_separate_staff_lists(self):
        self.assertEqual(runtime.validate_configuration(settings()),
                         (123456789, frozenset({111,222}), frozenset({333})))
        self.assertEqual(runtime.parse_ids("", required=False), frozenset())

    def test_bad_tokens_and_ids_rejected_with_fixed_diagnostic(self):
        for changed in ({"bot_token":"private-value"}, {"admin_telegram_ids":""},
                        {"admin_telegram_ids":"1,1"}, {"admin_telegram_ids":"1,"},
                        {"admin_telegram_ids":"-123"}, {"classification_staff_ids":"abc"},
                        {"admin_telegram_ids":str(2**63)}, {"admin_telegram_ids":"0"}):
            with self.subTest(changed=changed), self.assertRaises(runtime.BotRuntimeError) as error:
                runtime.validate_configuration(settings(**changed))
            self.assertNotIn("private-value", str(error.exception))

    def test_live_requires_explicit_activation_and_moysklad(self):
        with self.assertRaises(runtime.BotRuntimeError):
            runtime.validate_configuration(settings(moysklad_token="value"), live=True, environ={})
        enable = {"ECZ_BOT_ACTIVATION":runtime.ACTIVATION}
        with self.assertRaises(runtime.BotRuntimeError):
            runtime.validate_configuration(settings(), live=True, environ=enable)
        runtime.validate_configuration(settings(moysklad_token="value"), live=True, environ=enable)

    def test_preflight_has_no_moysklad_and_thumbnail_upload_secrets(self):
        for field in ("moysklad_token","product_thumbnail_upload_token"):
            with self.assertRaises(runtime.BotRuntimeError):
                runtime.validate_configuration(settings(**{field:"private-value"}))

    def test_stock_gate_requires_both_warehouses_and_verified_identity(self):
        conn = MagicMock()
        stock_codes = conn.execute.return_value.scalars.return_value.all
        with patch.dict(sys.modules, {"sqlalchemy":SimpleNamespace(text=lambda sql:sql)}), \
                patch.object(runtime, "assert_runtime_connection") as verify:
            for codes in ([], ["main"], ["sample"]):
                stock_codes.return_value = codes
                with self.assertRaises(runtime.BotRuntimeError):
                    runtime.assert_stock_ready(conn)
            stock_codes.return_value = ["main","sample"]
            runtime.assert_stock_ready(conn)
            self.assertEqual(verify.call_count,4)
            self.assertIn("30 minutes", conn.execute.call_args.args[0])


class TelegramCheckTests(unittest.IsolatedAsyncioTestCase):
    def bot(self, **changes):
        bot = MagicMock()
        bot.get_me = AsyncMock(return_value=SimpleNamespace(
            **(dict(id=123456789, username="ECZ_Phoenix_bot", is_bot=True)|changes)))
        bot.get_webhook_info = AsyncMock(return_value=SimpleNamespace(
            url="", pending_update_count=2))
        return bot

    async def test_only_read_only_telegram_calls(self):
        bot = self.bot()
        self.assertEqual(await runtime.verify_telegram(bot,123456789),2)
        bot.get_me.assert_awaited_once_with()
        bot.get_webhook_info.assert_awaited_once_with()
        self.assertEqual(bot.mock_calls, [unittest.mock.call.get_me(),
                                         unittest.mock.call.get_webhook_info()])

    async def test_wrong_bot_is_denied_before_webhook(self):
        for changed in ({"username":"Wrong_bot"}, {"id":222}, {"is_bot":False}):
            bot = self.bot(**changed)
            with self.assertRaises(runtime.BotRuntimeError):
                await runtime.verify_telegram(bot,123456789)
            bot.get_webhook_info.assert_not_called()

    async def test_existing_webhook_never_deleted_or_exposed(self):
        bot = self.bot()
        bot.get_webhook_info.return_value.url = "https://private-value.example/path"
        with self.assertRaises(runtime.BotRuntimeError) as error:
            await runtime.verify_telegram(bot,123456789)
        self.assertNotIn("private-value",str(error.exception))
        bot.delete_webhook.assert_not_called()

    async def test_invalid_pending_count_refused(self):
        bot = self.bot()
        bot.get_webhook_info.return_value.pending_update_count = -1
        with self.assertRaises(runtime.BotRuntimeError):
            await runtime.verify_telegram(bot,123456789)


class LockTests(unittest.IsolatedAsyncioTestCase):
    def setup_engine(self, *, acquired=True, released=True):
        engine = MagicMock(url=url())
        conn = MagicMock()
        engine.connect.return_value.__aenter__.return_value = conn
        conn.execute = AsyncMock()
        conn.run_sync = AsyncMock()
        conn.scalar = AsyncMock(side_effect=[acquired, released])
        conn.invalidate = AsyncMock()
        return engine, conn

    async def test_lock_released_after_exception(self):
        engine,conn = self.setup_engine()
        with patch.dict(os.environ,{safety.MODE:safety.RUNTIME}), \
                patch.dict(sys.modules,{"sqlalchemy":SimpleNamespace(text=lambda sql:sql)}):
            with self.assertRaisesRegex(ValueError,"body"):
                async with runtime.polling_lock(engine):
                    raise ValueError("body")
        self.assertEqual(conn.scalar.await_args_list, [
            unittest.mock.call("SELECT pg_try_advisory_lock(:key)",{"key":runtime.POLLING_LOCK_ID}),
            unittest.mock.call("SELECT pg_advisory_unlock(:key)",{"key":runtime.POLLING_LOCK_ID}),
        ])
        conn.invalidate.assert_not_called()

    async def test_lock_conflict_never_enters_polling(self):
        engine,conn = self.setup_engine(acquired=False)
        with patch.dict(os.environ,{safety.MODE:safety.RUNTIME}), \
                patch.dict(sys.modules,{"sqlalchemy":SimpleNamespace(text=lambda sql:sql)}):
            with self.assertRaises(runtime.BotRuntimeError):
                async with runtime.polling_lock(engine):
                    self.fail("Entered polling despite lock conflict")
        conn.invalidate.assert_awaited_once()

    async def test_release_failure_discards_connection(self):
        engine,conn = self.setup_engine(released=False)
        with patch.dict(os.environ,{safety.MODE:safety.RUNTIME}), \
                patch.dict(sys.modules,{"sqlalchemy":SimpleNamespace(text=lambda sql:sql)}):
            with self.assertRaises(runtime.BotRuntimeError):
                async with runtime.polling_lock(engine):
                    pass
        conn.invalidate.assert_awaited_once()


class BotEnvTests(unittest.TestCase):
    def load_generator(self):
        import importlib.util
        from pathlib import Path
        path = Path(__file__).resolve().parents[1] / "deploy/production/create-bot-env.py"
        spec = importlib.util.spec_from_file_location("d3b_bot_env", path)
        module = importlib.util.module_from_spec(spec)
        # Script adds project root for a direct invocation.
        with patch.object(sys, "path", list(sys.path)):
            spec.loader.exec_module(module)
        return module

    def test_create_once_with_activation_disabled(self):
        import tempfile
        from pathlib import Path
        generator = self.load_generator()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / generator.FILENAME
            generator.write_env(path, settings().bot_token, "222,111", "")
            content = path.read_text()
            self.assertIn("ECZ_ADMIN_TELEGRAM_IDS=111,222",content)
            self.assertIn("ECZ_BOT_ACTIVATION=disabled",content)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                generator.write_env(path,settings().bot_token,"444","")
            self.assertEqual(path.read_text(),content)

    def test_invalid_input_does_not_create_file(self):
        import tempfile
        from pathlib import Path
        generator = self.load_generator()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / generator.FILENAME
            with self.assertRaises(runtime.BotRuntimeError):
                generator.write_env(path, "invalid", "111", "")
            self.assertFalse(path.exists())


class RuntimeFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_preflight_validates_database_before_reading_telegram(self):
        engine = MagicMock(url=url())
        engine.dispose = AsyncMock()
        bot_factory = MagicMock()
        bot = bot_factory.return_value.__aenter__.return_value
        order = []

        async def db_check(_):
            order.append("db")

        async def verify(_, expected_id):
            self.assertEqual(expected_id,123456789)
            order.append("telegram")
            return 0

        modules = {
            "app.core.config":SimpleNamespace(settings=settings()),
            "app.db.database":SimpleNamespace(engine=engine),
            "run_production_application":SimpleNamespace(check_database=db_check),
            "aiogram":SimpleNamespace(Bot=bot_factory),
            "app.main":SimpleNamespace(main=AsyncMock()),
        }
        with patch.dict(sys.modules,modules), \
                patch.dict(os.environ,{safety.MODE:safety.RUNTIME}), \
                patch.object(runtime,"verify_telegram",side_effect=verify) as telegram:
            await runtime.run()
            telegram.assert_awaited_once_with(bot,123456789)
        self.assertEqual(order,["db","telegram"])
        modules["app.main"].main.assert_not_called()
        engine.dispose.assert_awaited_once()

    async def test_database_failure_never_constructs_telegram_client(self):
        engine = MagicMock(url=url())
        bot_factory = MagicMock()
        modules = {
            "app.core.config":SimpleNamespace(settings=settings()),
            "app.db.database":SimpleNamespace(engine=engine),
            "run_production_application":SimpleNamespace(
                check_database=AsyncMock(side_effect=RuntimeError("db"))),
            "aiogram":SimpleNamespace(Bot=bot_factory),
        }
        with patch.dict(sys.modules,modules), \
                patch.dict(os.environ,{safety.MODE:safety.RUNTIME}):
            with self.assertRaises(RuntimeError):
                await runtime.run()
        bot_factory.assert_not_called()
