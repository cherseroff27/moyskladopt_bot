"""Create the ignored production Telegram env once, with hidden token input."""
from __future__ import annotations

import getpass
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.production_bot import BotRuntimeError, validate_configuration

FILENAME = ".env.production.bot"


def write_env(path, token, admins, staff=""):
    path = Path(path)
    if path.name != FILENAME:
        raise BotRuntimeError("Допустим только .env.production.bot")
    _, admin_ids, staff_ids = validate_configuration(SimpleNamespace(
        bot_token=token, admin_telegram_ids=admins, classification_staff_ids=staff,
        moysklad_token="", product_thumbnail_upload_token=None,
    ))
    lines = (
        f"ECZ_BOT_TOKEN={token}\n"
        f"ECZ_ADMIN_TELEGRAM_IDS={','.join(map(str, sorted(admin_ids)))}\n"
        f"ECZ_CLASSIFICATION_STAFF_IDS={','.join(map(str, sorted(staff_ids)))}\n"
        "ECZ_BOT_ACTIVATION=disabled\n"
        "ECZ_BOT_ACCEPT_PENDING=\n"
    )
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as output:
        output.write(lines)


def main():
    path = Path(FILENAME)
    if path.exists() or path.is_symlink():
        print("ОШИБКА: .env.production.bot уже существует; не перезаписываем", file=sys.stderr)
        return 1
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        print("ОШИБКА: требуется интерактивный терминал", file=sys.stderr)
        return 1
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Токен нового бота @ECZ_Phoenix_bot (скрытый ввод): ").strip()
        admins = input("Telegram ID администраторов через запятую: ")
        staff = input("Telegram ID классификаторов (Enter, если нет): ")
        write_env(path, token, admins, staff)
    except (BotRuntimeError, OSError, getpass.GetPassWarning, EOFError, KeyboardInterrupt) as exc:
        # Never output the submitted values or an exception containing the filesystem inputs.
        print(f"ОШИБКА: файл не создан / проверьте настройки ({type(exc).__name__})", file=sys.stderr)
        return 1
    print("OK: создан .env.production.bot; токен не отображается, публичный polling отключён")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
