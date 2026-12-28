"""Generate two independent hex passwords in a new local env file; never print them."""
import argparse
import os
from pathlib import Path
import secrets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    path = parser.parse_args().path
    if not path.name.startswith(".env.production."):
        parser.error("Use an ignored .env.production.* file")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write("ECZ_POSTGRES_ADMIN_PASSWORD=" + secrets.token_hex(32) + "\n")
        f.write("ECZ_DB_PASSWORD=" + secrets.token_hex(32) + "\n")
    print("OK: new database credentials created (not displayed)")


if __name__ == "__main__":
    main()
