"""D3a: validate the production application image without starting live services."""
from __future__ import annotations

import argparse
import asyncio
import importlib
import os
from pathlib import Path
import sys

from app.db.production_safety import (
    ProductionSafetyError, assert_runtime_connection, assert_runtime_url,
)

ASSETS = (
    "admin.html", "admin.css", "admin.js", "admin_supply.js",
    "admin_registration.js", "admin_system.js", "classification.html",
    "classification.css", "classification.js", "experience.css", "experience.js",
    "vendor-gsap-3.13.0.min.js", "vendor-animate-4.1.1.min.css", "vendor-lucide-icons.js",
)
CHECK_MODULES = (
    "app.main", "app.web.classification_app", "run_stock_worker",
    "run_product_image_sync", "app.integrations.product_thumbnails",
    "PIL.Image",
)
SECRET_ENV = ("BOT_TOKEN", "MOYSKLAD_TOKEN", "PRODUCT_THUMBNAIL_UPLOAD_TOKEN",
              "ADMIN_TELEGRAM_IDS", "CLASSIFICATION_STAFF_IDS")


class AppCheckError(RuntimeError):
    """Fixed diagnostic only; not a dump of settings or credentials."""


def assert_no_external_credentials(settings):
    # Compose supplies explicit empty values. Also guard direct invocation.
    if any(os.environ.get(key) for key in SECRET_ENV) or any(
        getattr(settings, key.lower(), None) for key in SECRET_ENV
    ):
        raise AppCheckError("Проверка образа требует пустых внешних токенов и списков доступа")


def check_assets(root: Path):
    for filename in ASSETS:
        asset = root / filename
        if not asset.is_file() or asset.stat().st_size == 0:
            raise AppCheckError(f"В образе отсутствует ресурс: {filename}")


def check_schema(connection):
    from app.db.schema_audit import inspect_schema
    assert_runtime_connection(connection)
    report = inspect_schema(connection)
    if not report["ok"] or report["read_only"] != "on":
        raise AppCheckError("Схема production-БД не соответствует приложению или транзакция не read-only")
    return report["alembic_current"]


async def check_database(engine):
    from sqlalchemy import text
    assert_runtime_url(engine.url)  # Reject incorrect host/name/mode before network.
    try:
        async with engine.connect() as connection:
            async with connection.begin():
                await connection.execute(text("SET TRANSACTION READ ONLY"))
                return await connection.run_sync(check_schema)
    finally:
        await engine.dispose()


def check_application_imports(import_module=importlib.import_module):
    for module in CHECK_MODULES:
        import_module(module)
    # Construct only; do not bind a socket or invoke requests/authentication.
    web_module = import_module("app.web.classification_app")
    app = web_module.build_app()
    if not {"/classification", "/supply-requests", "/registrations", "/system", "/api/me"} <= {
            route.resource.canonical for route in app.router.routes()}:
        raise AppCheckError("В образе отсутствуют обязательные разделы веб-кабинета")
    check_assets(web_module.ASSETS)


async def check():
    from app.core.config import settings
    from app.db.database import engine
    assert_no_external_credentials(settings)
    revisions = await check_database(engine)
    check_application_imports()
    print("[APP CHECK] PostgreSQL 18: проверены роль, метка и read-only транзакция", flush=True)
    print(f"[APP CHECK] Alembic: {', '.join(revisions)}; схема соответствует образу", flush=True)
    print("[APP CHECK] Импорт бота, worker, фото, веб-кабинета и Pillow: OK", flush=True)
    print(f"[APP CHECK] Веб-ресурсы: {len(ASSETS)}; обязательные маршруты: OK", flush=True)
    print("[APP CHECK] OK: Telegram, МойСклад, HTTP-сервер и отправка не запускались", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["check"])
    parser.parse_args(argv)
    try:
        asyncio.run(check())
    except (AppCheckError, ProductionSafetyError) as error:
        print(f"[APP CHECK] ОШИБКА: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        # Many libraries include connection strings, URLs or inputs in exceptions.
        print(f"[APP CHECK] ОШИБКА: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
