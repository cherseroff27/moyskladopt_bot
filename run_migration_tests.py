"""Проверяет миграции в новых временных БД; существующие таблицы не очищает.

Нужен CREATEDB у локального тестового пользователя. Создаёт и удаляет только
базы moyskladopt_migration_<случайный UUID>, созданные этим запуском.
"""
import argparse
import unittest

from run_schema_audit import select_test_database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    select_test_database()
    suite = unittest.defaultTestLoader.loadTestsFromName("tests.migration_cases")
    result = unittest.TextTestRunner(verbosity=2 if args.verbose else 1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
