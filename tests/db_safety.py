"""Защитные проверки для интеграционных тестов PostgreSQL.

Этот модуль специально НЕ называется test_*.py: это общая утилита,
а не самостоятельный тест.
"""

TEST_DB_NAME = "moyskladopt_bot_test_db"
ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
TEST_DB_PORT = 55432


def assert_test_database(engine) -> None:
    """Останавливает тест ДО первого SQL-запроса при неверной БД.

    Важно проверять URL уже созданного SQLAlchemy engine, а не только
    переменную DB_NAME: engine мог быть создан раньше её изменения.
    """
    url = engine.url
    if (
        url.database != TEST_DB_NAME
        or url.host not in ALLOWED_HOSTS
        or url.port != TEST_DB_PORT
    ):
        raise RuntimeError(
            "ОПАСНЫЙ ЗАПУСК: интеграционный тест заблокирован. "
            f"Ожидается локальная БД '{TEST_DB_NAME}' "
            f"на порту {TEST_DB_PORT}, фактически: "
            f"host={url.host!r}, port={url.port!r}, "
            f"database={url.database!r}. "
            "Используйте 'python run_tests.py -v'."
        )
