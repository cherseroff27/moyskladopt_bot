"""Совместимые импорты общей защиты БД и маркер интеграционных тестов."""
from app.db.safety import ALLOWED_HOSTS, TEST_DB_NAME, TEST_DB_PORT, assert_test_database


def database_test(cls):
    """Помечает класс, которому нужна настоящая изолированная PostgreSQL."""
    cls.requires_database = True
    return cls


__all__ = ["ALLOWED_HOSTS", "TEST_DB_NAME", "TEST_DB_PORT", "assert_test_database", "database_test"]
