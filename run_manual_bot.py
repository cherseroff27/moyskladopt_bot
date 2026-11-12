"""Изолированный ручной запуск Telegram-бота.

Примеры:
    python run_manual_bot.py --check
    python run_manual_bot.py

Не меняет .env, app/main.py, app/core/config.py или основную PostgreSQL.
"""

import argparse
import asyncio
import logging
import os
import re
import sys
from pathlib import Path

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent
MANUAL_CONFIG = PROJECT_ROOT / ".env.manual"
MAIN_CONFIG = PROJECT_ROOT / ".env"
TEST_DB = "moyskladopt_bot_test_db"
TEST_HOST = "localhost"
TEST_PORT = "55432"
TOKEN_PATTERN = re.compile(r"^(\d+):[A-Za-z0-9_-]{20,}$")


def _abort(message: str) -> None:
    raise RuntimeError(f"ОСТАНОВЛЕНО: {message}")


def _read_configs() -> tuple[dict, dict]:
    if not MAIN_CONFIG.is_file():
        _abort("Не найден основной .env; проверьте папку запуска.")
    if not MANUAL_CONFIG.is_file():
        _abort("Не найден .env.manual. Скопируйте .env.manual.example и заполните его.")
    return dict(dotenv_values(MAIN_CONFIG)), dict(dotenv_values(MANUAL_CONFIG))


def _set_manual_environment() -> None:
    # До этого места запрещены любые импорты app.*, поскольку settings и engine
    # создаются при импорте модулей.
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        _abort("Настройки приложения уже импортированы до выбора тестового режима.")

    main_env, manual_env = _read_configs()
    prod_token = (main_env.get("BOT_TOKEN") or "").strip()
    test_token = (manual_env.get("BOT_TOKEN") or "").strip()
    prod_match = TOKEN_PATTERN.fullmatch(prod_token)
    test_match = TOKEN_PATTERN.fullmatch(test_token)

    if not prod_match:
        _abort("В основном .env нет корректного BOT_TOKEN для проверки отличия ботов.")
    if not test_match:
        _abort("В .env.manual должен быть токен ОТДЕЛЬНОГО бота от BotFather.")
    if test_match.group(1) == prod_match.group(1):
        _abort("Тестовый и основной токены относятся к одному Telegram-боту!")

    admins = (manual_env.get("ADMIN_TELEGRAM_IDS") or "").strip()
    admin_parts = [p.strip() for p in admins.split(",") if p.strip()]
    if not admin_parts or not all(p.isdecimal() and int(p) > 0 for p in admin_parts):
        _abort("Укажите свои числовые Telegram ID в ADMIN_TELEGRAM_IDS файла .env.manual.")

    read_live = (manual_env.get("MOYSKLAD_READ_ONLY") or "0").strip()
    if read_live not in ("0", "1"):
        _abort("MOYSKLAD_READ_ONLY допускает только 0 или 1.")

    # Исключаем любые переопределения окружения из PowerShell или основного .env.
    overrides = {
        "DB_HOST": TEST_HOST,
        "DB_PORT": TEST_PORT,
        "DB_NAME": TEST_DB,
        "BOT_TOKEN": test_token,
        "ADMIN_TELEGRAM_IDS": admins,
        "ECZ_APP_URL": (manual_env.get("ECZ_APP_URL") or main_env.get("ECZ_APP_URL") or "").strip(),
        # По умолчанию ни один запрос к МойСклад не сможет авторизоваться.
        "MOYSKLAD_TOKEN": (main_env.get("MOYSKLAD_TOKEN") or "") if read_live == "1" else "",
    }
    if read_live == "1" and not overrides["MOYSKLAD_TOKEN"]:
        _abort("Для чтения МойСклад требуется MOYSKLAD_TOKEN в основном .env.")
    os.environ.update(overrides)

    # Контракт: только локальная тестовая БД. Пользователь/пароль остаются из
    # основного .env, поскольку обе локальные БД созданы одним владельцем.
    from app.core.config import settings
    if (
        settings.DB_HOST != TEST_HOST
        or settings.DB_PORT != int(TEST_PORT)
        or settings.DB_NAME != TEST_DB
        or settings.bot_token != test_token
        or settings.admin_ids != frozenset(int(p) for p in admin_parts)
    ):
        _abort("Pydantic Settings вернул настройки, отличающиеся от тестового режима.")

    print(f"[MANUAL] PostgreSQL: {settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}")
    print(f"[MANUAL] Режим МойСклад: {'только GET, запись запрещена' if read_live == '1' else 'отключён'}")
    print("[MANUAL] Токены не выводятся на экран.")


def _install_http_write_blocker() -> None:
    """Fail closed: запрет всех модифицирующих запросов через httpx."""
    import httpx

    original_async_send = httpx.AsyncClient.send
    original_sync_send = httpx.Client.send
    allowed = frozenset({"GET", "HEAD", "OPTIONS"})

    async def protected_async_send(self, request, *args, **kwargs):
        if request.method.upper() not in allowed:
            _abort(f"HTTP {request.method.upper()} заблокирован в ручном тестовом режиме.")
        return await original_async_send(self, request, *args, **kwargs)

    def protected_sync_send(self, request, *args, **kwargs):
        if request.method.upper() not in allowed:
            _abort(f"HTTP {request.method.upper()} заблокирован в ручном тестовом режиме.")
        return original_sync_send(self, request, *args, **kwargs)

    httpx.AsyncClient.send = protected_async_send
    httpx.Client.send = protected_sync_send

    # Дополнительная защита в месте непосредственного вызова из обработчика.
    # Даже если реализация API изменится, создание через эту кнопку запрещено.
    from app.handlers.admin import new_counterparty

    async def blocked_create_counterparty(_name):
        _abort("Создание контрагентов отключено для ручного тестирования.")

    new_counterparty.create_counterparty = blocked_create_counterparty


async def _preflight() -> None:
    from aiogram import Bot
    from sqlalchemy import text
    from app.core.config import settings
    from app.db.database import engine

    try:
        async with engine.connect() as conn:
            real_name = await conn.scalar(text("SELECT current_database()"))
            if real_name != TEST_DB:
                _abort(f"PostgreSQL ответил именем базы {real_name!r}, ожидалось {TEST_DB!r}.")
            for table in ("clients", "registration_decisions", "alembic_version"):
                exists = await conn.scalar(
                    text("SELECT to_regclass(:table_name) IS NOT NULL"),
                    {"table_name": f"public.{table}"},
                )
                if not exists:
                    _abort(f"В тестовой PostgreSQL отсутствует таблица {table}.")
    finally:
        await engine.dispose()

    async with Bot(token=settings.bot_token) as bot:
        me = await bot.get_me()
        token_bot_id = int(settings.bot_token.split(":", 1)[0])
        if me.id != token_bot_id:
            _abort("Telegram вернул ID, который не совпадает с токеном тестового бота.")
        print(f"[MANUAL] Telegram: @{me.username} (ID {me.id})")

    print("[MANUAL] Проверки безопасности пройдены.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Ручная проверка Telegram-бота на тестовой БД")
    parser.add_argument("--check", action="store_true", help="Проверить настройки и выйти, без polling")
    args = parser.parse_args()

    try:
        _set_manual_environment()
        _install_http_write_blocker()
        asyncio.run(_preflight())
        if args.check:
            return 0
        print("[MANUAL] Запускаем polling тестового бота. Остановка: Ctrl+C.")
        # Важно: только после настройки окружения и защитных проверок.
        from app.main import main as run_bot
        asyncio.run(run_bot())
        return 0
    except KeyboardInterrupt:
        print("\n[MANUAL] Остановлено пользователем.")
        return 0
    except Exception as exc:
        logging.exception("Ручной тестовый запуск завершился ошибкой: %s", exc)
        return 2


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    raise SystemExit(main())
