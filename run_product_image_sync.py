"""Фоновая загрузка оригиналов МойСклад и регистрация первых фото в тестовом Telegram."""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TEST_DB = "moyskladopt_bot_test_db"
TOKEN_RE = re.compile(r"^(\d+):[A-Za-z0-9_-]{20,}$")


class ImageChannelError(RuntimeError):
    """Безопасное пояснение ошибки проверки технического канала."""


def configure() -> int | None:
    from dotenv import dotenv_values
    primary = dotenv_values(ROOT / ".env")
    manual = dotenv_values(ROOT / ".env.manual")
    production = TOKEN_RE.fullmatch((primary.get("BOT_TOKEN") or "").strip())
    testing = TOKEN_RE.fullmatch((manual.get("BOT_TOKEN") or "").strip())
    if not production or not testing or production.group(1) == testing.group(1):
        raise RuntimeError("Требуется отдельный действительный токен тестового бота")
    if not primary.get("MOYSKLAD_TOKEN"):
        raise RuntimeError("Не найден токен чтения МойСклад")
    raw_chat = (manual.get("TELEGRAM_MEDIA_CHAT_ID") or "").strip()
    if raw_chat and (not re.fullmatch(r"-100[0-9]{6,17}", raw_chat)):
        raise RuntimeError("TELEGRAM_MEDIA_CHAT_ID должен быть ID приватного канала -100...")
    for key in ("DB_USER", "DB_PASSWORD"):
        if not primary.get(key):
            raise RuntimeError(f"Не указан {key} в основном .env")
    os.environ.update({
        "DB_HOST": "localhost", "DB_PORT": "55432", "DB_NAME": TEST_DB,
        "DB_USER": primary["DB_USER"], "DB_PASSWORD": primary["DB_PASSWORD"],
        "BOT_TOKEN": manual["BOT_TOKEN"], "MOYSKLAD_TOKEN": primary["MOYSKLAD_TOKEN"],
    })
    return int(raw_chat) if raw_chat else None


async def catalog_ids(query: str | None = None) -> tuple[str, ...]:
    from sqlalchemy import text
    from app.db.database import engine
    try:
        async with engine.connect() as conn:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                name = await conn.scalar(text("SELECT current_database()"))
                if name != TEST_DB:
                    raise RuntimeError("Синхронизация фото разрешена только в тестовой БД")
                rows = (await conn.execute(text(
                    "SELECT item_id, name FROM classification_products ORDER BY item_id"
                ))).all()
                return tuple(item_id for item_id, name in rows
                             if query is None or query.casefold() in name.casefold())
    finally:
        await engine.dispose()


async def sync_once(channel: int | None, limit: int, query: str | None = None) -> dict[str, int]:
    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError
    from aiogram.types import BufferedInputFile
    from app.core.config import settings
    from app.integrations.moysklad.product_images import ImageSyncFetchError, fetch_product_images_strict
    from app.integrations.product_image_store import (
        defer, due, has_image_record, photo_id, read_image, save_gallery, upload_due,
        remember_photo_id, refresh_priority,
    )

    from app.integrations.product_thumbnail_publish import remote_configuration, publish_pending

    remote = remote_configuration()
    # При HTTP-миниатюрах технический Telegram-канал больше не требуется.
    if remote is not None:
        channel = None
    ids = await catalog_ids(query)
    selected = sorted(
        (item_id for item_id in ids if query is not None or due(item_id)
         or (channel is not None and has_image_record(item_id)
             and not photo_id(item_id) and upload_due(item_id))),
        key=refresh_priority,
    )[:limit]
    print(f"[IMAGES] Каталог: {len(ids)}; в этом цикле: {len(selected)}; "
          f"Telegram: {'приватный канал' if channel is not None else 'канал не настроен'}", flush=True)
    counts = {"catalog_count": len(ids), "selected_count": len(selected),
              "downloaded": 0, "empty": 0, "unchanged": 0, "uploaded": 0, "errors": 0}
    async with Bot(settings.bot_token) as bot:
        if channel is not None:
            try:
                me = await bot.get_me()
                membership = await bot.get_chat_member(channel, me.id)
                if getattr(membership, "status", None) != "administrator" or not getattr(
                        membership, "can_post_messages", False):
                    raise ImageChannelError(
                        "Тестовый бот должен быть администратором приватного канала с правом публикации"
                    )
            except (TelegramAPIError, ImageChannelError) as exc:
                reason = str(exc) if isinstance(exc, ImageChannelError) else type(exc).__name__
                print(f"[IMAGES] Канал недоступен: {reason}; продолжаем локальную синхронизацию", flush=True)
                counts["errors"] += 1
                channel = None
        for position, item_id in enumerate(selected, start=1):
            try:
                if query is not None or due(item_id):
                    images = await fetch_product_images_strict(item_id)
                    changed = save_gallery(item_id, images)
                    counts["downloaded" if changed else "unchanged"] += 1
                    if not images:
                        counts["empty"] += 1
                if channel is not None and read_image(item_id) is not None and not photo_id(item_id):
                    image = read_image(item_id)
                    try:
                        sent = await bot.send_photo(
                            chat_id=channel, photo=BufferedInputFile(image.content, image.filename),
                            disable_notification=True,
                        )
                        if not sent.photo:
                            raise RuntimeError("Telegram не вернул идентификатор фото")
                        remember_photo_id(item_id, sent.photo[-1].file_id)
                        counts["uploaded"] += 1
                        await asyncio.sleep(3)  # Без пачек сообщений в закрытый канал.
                    except (TelegramAPIError, RuntimeError) as exc:
                        defer(item_id, upload=True)
                        counts["errors"] += 1
                        print(f"[IMAGES] Telegram: товар={item_id}; ошибка={type(exc).__name__}", flush=True)
            except ImageSyncFetchError as exc:
                defer(item_id)
                counts["errors"] += 1
                print(f"[IMAGES] МойСклад: товар={item_id}; ошибка={exc.kind}; "
                      f"этап={exc.stage}; сервер={exc.host}; HTTP={exc.status}; "
                      f"код_МС={exc.api_code}; попыток={exc.attempts}", flush=True)
            except (OSError, ValueError, TimeoutError, RuntimeError) as exc:
                defer(item_id)
                counts["errors"] += 1
                print(f"[IMAGES] МойСклад/диск: товар={item_id}; ошибка={type(exc).__name__}", flush=True)
            except Exception as exc:
                # Сетевые httpx.HTTPError наследуются от Exception. Ничего не сохраняем
                # после оборванной загрузки и не выводим URL с подписью хранилища.
                import httpx
                if not isinstance(exc, httpx.HTTPError):
                    raise
                defer(item_id)
                counts["errors"] += 1
                print(f"[IMAGES] МойСклад: товар={item_id}; ошибка={type(exc).__name__}", flush=True)
            await asyncio.sleep(0.5)
            if position % 10 == 0 or position == len(selected):
                print(f"[IMAGES] Обработано {position}/{len(selected)}; "
                      f"загружено в Telegram: {counts['uploaded']}; ошибок: {counts['errors']}", flush=True)
    if remote is not None:
        media_counts = await publish_pending(ids, limit, remote)
        counts.update(media_counts)
        counts["errors"] += media_counts["publish_errors"]
    print(f"[IMAGES] Итог: {counts}; оригиналы лежат только в локальном runtime/product_images", flush=True)
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    parser.add_argument("--limit", type=int, default=80)
    parser.add_argument("--interval-minutes", type=int, default=10)
    parser.add_argument("--query", help="Только с --once: проверить фото товаров по части названия")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 100 or not 5 <= args.interval_minutes <= 1440:
        parser.error("--limit: 1..100; --interval-minutes: 5..1440")
    if args.query is not None and (not args.once or not 2 <= len(args.query.strip()) <= 100):
        parser.error("--query указывается только с --once и содержит 2..100 символов")
    try:
        channel = configure()
        if args.check:
            from app.integrations.product_thumbnail_publish import remote_configuration
            remote = remote_configuration()
            print(f"[IMAGES] Публикация миниатюр на VPS: {'настроена' if remote else 'не настроена'}")
            print(f"[IMAGES] Настройки безопасны; канал: {'настроен' if channel else 'не настроен'}; "
                  "сеть и БД не запрашивались")
            return 0
        reporter = None
        if args.loop:
            from app.core.runtime_status import CycleReporter
            reporter = CycleReporter("images", args.interval_minutes)
            print("[IMAGES] Начало загрузки через 90 с после запуска склада", flush=True)
            time.sleep(90)
        while True:
            started = time.monotonic()
            if reporter:
                reporter.begin()
            try:
                counts = asyncio.run(sync_once(channel, args.limit, args.query.strip() if args.query else None))
                if reporter:
                    reporter.finish("partial" if counts["errors"] else "ok", counts)
            except ImageChannelError as exc:
                if reporter:
                    reporter.finish("error")
                print(f"[IMAGES] Цикл не завершён: {exc}", file=sys.stderr, flush=True)
                if args.once:
                    return 1
            except Exception as exc:
                if reporter:
                    reporter.finish("error")
                print(f"[IMAGES] Цикл не завершён: {type(exc).__name__}", file=sys.stderr, flush=True)
                if args.once:
                    return 1
            if not args.loop:
                return 1 if counts["errors"] else 0
            time.sleep(max(0, args.interval_minutes * 60 - (time.monotonic() - started)))
    except KeyboardInterrupt:
        print("[IMAGES] Остановлено")
        return 0
    except (RuntimeError, ValueError) as exc:
        print(f"[IMAGES] Ошибка настройки: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
