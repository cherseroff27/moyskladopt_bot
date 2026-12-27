"""Shared connection guard for commands restricted to the local test database.

This module does not load settings or create an engine, so it can be imported
before a CLI selects its environment.
"""

TEST_DB_NAME = "moyskladopt_bot_test_db"
ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
TEST_DB_PORT = 55432


def assert_test_database(engine) -> None:
    """Validate the already-created engine before any database connection."""
    url = engine.url
    if (
        url.database != TEST_DB_NAME
        or url.host not in ALLOWED_HOSTS
        or url.port != TEST_DB_PORT
    ):
        raise RuntimeError(
            "ОПАСНЫЙ ЗАПУСК: подключение к БД заблокировано. "
            f"Ожидается локальная БД '{TEST_DB_NAME}' "
            f"на порту {TEST_DB_PORT}, фактически: "
            f"host={url.host!r}, port={url.port!r}, "
            f"database={url.database!r}."
        )
