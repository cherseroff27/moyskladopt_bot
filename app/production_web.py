"""D4: isolated HTTP preflight and explicitly enabled HTTPS-proxied staff cabinet."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys

from app.db.production_safety import ProductionSafetyError, assert_runtime_url
from app.production_bot import BOT_USERNAME, BotRuntimeError, validate_configuration, verify_telegram
from run_production_application import AppCheckError, assert_no_external_credentials, check_database, check_assets

PUBLIC_HOST = "ecz-admin.biznes-zakupki.ru"
PUBLIC_ORIGIN = f"https://{PUBLIC_HOST}"
ACTIVATION = "enable-staff-cabinet"
CHECK_TOKEN = "check-only-not-a-real-bot-token"


class WebRuntimeError(RuntimeError):
    """Fixed diagnostic only; do not reproduce request data or credentials."""


def require_activation(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("ECZ_WEB_ACTIVATION") != ACTIVATION:
        raise WebRuntimeError("Рабочий веб-кабинет не разрешён; сначала пройдите приёмку")


def create_app(token):
    from app.web.classification_app import ASSETS, build_app
    check_assets(ASSETS)
    return build_app(token=token, public_origin=PUBLIC_ORIGIN,
                     widget_username=BOT_USERNAME, external_reads_enabled=False,
                     client_actions_enabled=False, production_images=True)


async def verify_http():
    """Only loopback requests, no real credentials, no sessions, no writes."""
    from aiohttp import ClientSession, ClientTimeout, web
    runner = web.AppRunner(create_app(CHECK_TOKEN), access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        base = f"http://127.0.0.1:{port}"
        async with ClientSession(timeout=ClientTimeout(total=10), trust_env=False) as client:
            cases = [
                ("GET", "/health", 204),
                ("GET", "/", 200),
                ("GET", "/api/login-config", 200),
                ("GET", "/api/me", 403),
                ("GET", "/api/items/00000000-0000-0000-0000-000000000001/photo", 403),
                ("GET", "/api/items/00000000-0000-0000-0000-000000000001/photos/" + "a" * 64, 403),
                ("GET", "/classification", 302),
                ("GET", "/supply-requests", 302),
                ("GET", "/registrations", 302),
                ("GET", "/system", 302),
                ("GET", "/dev-login?ticket=check-only", 403),
                ("POST", "/api/classification/batch", 403),
                ("POST", "/api/login-widget/start", 200),
            ]
            for method, path, status in cases:
                async with client.request(
                    method, base + path, allow_redirects=False,
                    headers={"Host": PUBLIC_HOST, "Origin": PUBLIC_ORIGIN},
                    json={} if method == "POST" else None,
                ) as response:
                    if response.status != status:
                        raise WebRuntimeError(f"HTTP-проверка {method} {path}: ожидался {status}, получен {response.status}")
                    if response.headers.get("Cache-Control") != "no-store":
                        raise WebRuntimeError("Отсутствует запрет кеширования HTTP-ответов")
                    if path == "/api/login-config" and await response.json() != {
                        "telegram": True, "widget_username": BOT_USERNAME, "local": False,
                    }:
                        raise WebRuntimeError("Неверная конфигурация входа Telegram")
                    if path == "/" and not response.headers.get("Content-Security-Policy"):
                        raise WebRuntimeError("Отсутствует политика безопасности страницы")
            async with client.get(base + "/health", headers={"Host": "invalid.example"}) as response:
                if response.status != 403:
                    raise WebRuntimeError("HTTP-проверка: не отклонён посторонний Host")
            async with client.post(base + "/api/login", json={"init_data": ""},
                                   headers={"Host": PUBLIC_HOST, "Origin": "https://invalid.example"}) as response:
                if response.status != 403 or (await response.json()).get("error") != "Неверный источник запроса":
                    raise WebRuntimeError("HTTP-проверка: не отклонён посторонний Origin")
    finally:
        await runner.cleanup()


async def serve_http(app):
    from aiohttp import web
    runner = web.AppRunner(app, access_log=None)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGTERM, signal.SIGINT)
    await runner.setup()
    try:
        for sig in signals:
            loop.add_signal_handler(sig, stop.set)
        await web.TCPSite(runner, "0.0.0.0", 8080).start()
        print("[WEB LIVE] Кабинет готов: внутренний HTTP 8080; клиентские операции отключены", flush=True)
        await stop.wait()
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)
        await runner.cleanup()


async def run(*, live=False):
    if live:
        require_activation()
    from app.core.config import settings
    from app.db.database import engine

    try:
        assert_runtime_url(engine.url)
        if not live:
            assert_no_external_credentials(settings)
            revisions = await check_database(engine)
            await verify_http()
            print(f"[WEB CHECK] Alembic: {', '.join(revisions)}; production-схема проверена", flush=True)
            print("[WEB CHECK] HTTP loopback: страницы, вход, роли, Host и защита маршрутов — OK", flush=True)
            print("[WEB CHECK] OK: реальные токены, внешние API, polling, отправка и запись в БД не использовались", flush=True)
            return
        from aiogram import Bot
        bot_id, admins, staff = validate_configuration(settings)
        await check_database(engine)
        async with Bot(settings.bot_token) as bot:
            await verify_telegram(bot, bot_id)
        print(f"[WEB LIVE] Telegram: @{BOT_USERNAME}; администраторов: {len(admins)}; классификаторов: {len(staff)}", flush=True)
        await serve_http(create_app(settings.bot_token))
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["check", "serve"])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(run(live=args.mode == "serve"))
    except (ProductionSafetyError, BotRuntimeError, AppCheckError, WebRuntimeError) as error:
        print(f"[WEB CHECK] ОШИБКА: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"[WEB CHECK] ОШИБКА: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
