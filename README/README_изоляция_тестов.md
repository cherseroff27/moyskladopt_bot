# Изоляция unittest от основной PostgreSQL

В архиве находятся **8 файлов**, которые нужно скопировать в корень проекта
`moyskladopt_bot`, сохраняя структуру папок:

- `run_tests.py` — запускает все тесты, предварительно устанавливая `DB_NAME`
  для текущего процесса Python и проверяя реальную БД.
- `tests/db_safety.py` — общая защита: разрешены только
  `localhost` / `127.0.0.1` / `::1`, порт `55432`,
  база `moyskladopt_bot_test_db`.
- Шесть обновленных `tests/test_*.py`: client_repository,
  registration_service, registration_review, revoke_approval,
  revoke_rejection, submit_registration. Они теперь останавливаются
  ДО первого SQL-запроса, если их запустить напрямую на основной БД.

**Другие test_*.py не заменяйте и не удаляйте.**

В PowerShell, из корня проекта:

    python run_tests.py -v

Ожидается 56 тестов (`OK`).

Проверка страховки (должна отказать на основной базе, и это нормально):

    python -m unittest tests.test_client_repository -v

После установки патча старую общую команду
`python -m unittest discover -s tests -p "test_*.py" -v`
не используйте: она не выбирает тестовую БД, и шесть DB-модулей
преднамеренно будут вызывать RuntimeError до SQL-запросов.

Внимание: тестовая БД находится в том же сервере PostgreSQL, но данные
из основной БД не копируются. Существующие 56 тестов используют
ROLLBACK либо моки внешнего API, поэтому COMMIT не требуется.
