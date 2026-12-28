"""Install the existing thumbnail-store key separately, never echo it."""
from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import sys
import warnings

FILENAME = ".env.production.images"
HOST = "s3.ru-6.storage.selcloud.ru"
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")


def token_from_inspect(raw):
    if len(raw) > 65536:
        raise ValueError("Invalid input")
    values = json.loads(raw)
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError("Invalid input")
    tokens = [v.split("=", 1)[1] for v in values if v.startswith("ECZ_UPLOAD_TOKEN=")]
    if len(tokens) != 1 or not TOKEN.fullmatch(tokens[0]):
        raise ValueError("Invalid token")
    return tokens[0]


def write_env(path, token):
    path = Path(path)
    if path.name != FILENAME or not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("Invalid token or file")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as output:
        output.write(f"ECZ_IMAGE_UPLOAD_TOKEN={token}\n"
                     f"ECZ_IMAGE_STORAGE_HOSTS={HOST}\nECZ_IMAGE_CACHE_MIB=8192\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-store-stdin", action="store_true",
                        help="read docker inspect JSON environment from pipe without echo")
    args = parser.parse_args(argv)
    path = Path(FILENAME)
    if path.exists() or path.is_symlink():
        print("ОШИБКА: .env.production.images уже существует; не перезаписываем", file=sys.stderr)
        return 1
    try:
        if args.from_store_stdin:
            if sys.stdin.isatty():
                raise ValueError("Expected pipe")
            token = token_from_inspect(sys.stdin.read(65537))
        else:
            if not sys.stdin.isatty() or not sys.stderr.isatty():
                raise ValueError("Expected interactive terminal")
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("Токен существующего thumbnail-store (скрытый ввод): ").strip()
        write_env(path, token)
    except (ValueError, OSError, getpass.GetPassWarning, EOFError, KeyboardInterrupt) as exc:
        print(f"ОШИБКА: настройка публикации не создана ({type(exc).__name__})", file=sys.stderr)
        return 1
    print("OK: создан .env.production.images; токен не отображается; worker не активирован")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
