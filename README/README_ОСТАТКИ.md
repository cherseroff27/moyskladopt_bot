# Этап 1. Синхронизация остатков «МойСклад» → тестовая PostgreSQL

## Что это делает

- **Только GET:** читает полный отчёт `/api/remap/1.2/report/stock/all` с параметром `stockMode=all`, загружая все страницы.
- Сохраняет название товара, артикул, фактический остаток `stock`, резерв `reserve` и **физически свободный остаток** `max(stock - reserve, 0)`.
- После второго успешного снимка создаёт события `became_available` (ранее было 0, сейчас больше 0) и `availability_increased` (свободного количества стало больше).
- **Первый снимок — базовый, без событий.** При повторном запуске без изменений новых событий не появится.
- Пока **не отправляет сообщений**, не создаёт новых товаров в МойСклад, не изменяет основную PostgreSQL.

ВНИМАНИЕ: событие `availability_increased` ещё не доказывает поставку, так как товар мог освободиться из резерва. В будущем для подтверждения фактических приходов добавим анализ проведённых документов приёмки.

## Куда скопировать

Распаковать архив в **корень** проекта `moyskladopt_bot`, сохранив дерево папок.

Новые файлы:

- `app/integrations/moysklad/stock.py`
- `app/models/stock.py`
- `app/services/stock_detection.py`
- `app/services/stock_sync_service.py`
- `alembic/versions/20261031_01_stock_monitoring.py`
- `run_stock_sync.py`
- `tests/test_stock_monitoring.py`

**Заменяется один существующий файл:** `app/models/__init__.py` — добавлена регистрация новых SQLAlchemy-моделей для Alembic. Сохраняет импорты существующих моделей `Client` и `RegistrationDecision`.

Если ранее самостоятельно добавляли модели в `app/models/__init__.py`, **не перезаписывайте его вслепую**: добавьте только строку `from app.models.stock import StockItem, StockEvent, StockSyncState`.

## Шаг 1. Проверить миграции в тестовой БД

> НЕ выполняйте миграции на основной БД. Остановка тестового polling на время миграции предпочтительна.

В терминале PyCharm / PowerShell **из корня проекта**:

```powershell
$env:DB_NAME = "moyskladopt_bot_test_db"
python -m alembic current
python -m alembic upgrade head
python -m alembic current
Remove-Item Env:DB_NAME
```

Ожидаемый `head`: `20261031_01`. Последняя команда удаляет override, чтобы обычный запуск не попал в тестовую БД. Никаких данных клиентов миграция не удаляет.

Проверить три новые таблицы:

```powershell
docker exec -it moyskladopt_bot psql -U bot_user -d moyskladopt_bot_test_db -c "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename LIKE 'stock_%' ORDER BY tablename;"
```

## Шаг 2. Запустить новые тесты

```powershell
python run_tests.py -v
```

Ожидается **203 теста** (175 предыдущих + 28 новых), если состав ранее созданного набора не менялся. Финальный результат — `OK`.

## Шаг 3. Пробное чтение API без записи в БД

Убедитесь, что `MOYSKLAD_TOKEN` настроен в обычном `.env`; **не отправляйте токен в чат**.

```powershell
python run_stock_sync.py
```

Скрипт принудительно выбирает `moyskladopt_bot_test_db`, проверяет через `SELECT current_database()` и наличие новых таблиц. Затем отправляет **только GET** в «МойСклад», показывает число товаров и предлагаемые события. В этом режиме **PostgreSQL не изменяется**.

Пример (цифры условные):

```text
[STOCK] Подключение: moyskladopt_bot_test_db
[STOCK] API МойСклад: только GET /report/stock/all
[STOCK] Получено 1850 строк отчёта
[STOCK] Режим: ПРОСМОТР БЕЗ ЗАПИСИ
[STOCK] Первый снимок: да — события не формируются
[STOCK] Событий доступности: 0
[STOCK] Сообщений в Telegram отправлено: 0
```

Если API вернёт неизвестную структуру, недостаток прав, неверные данные или неполный отчёт — скрипт остановится **до записи**. Пришлите текст ошибки без токенов/персональных данных, чтобы уточнить формат ответа.

## Шаг 4. Сохранить первый базовый снимок (только тестовая БД)

```powershell
python run_stock_sync.py --apply
```

Скрипт добавит/обновит `stock_items`, создаст запись `stock_sync_state`, не сформирует событий при первом запуске.

Проверка:

```powershell
docker exec -it moyskladopt_bot psql -U bot_user -d moyskladopt_bot_test_db -c "SELECT count(*) AS items FROM stock_items;"
docker exec -it moyskladopt_bot psql -U bot_user -d moyskladopt_bot_test_db -c "SELECT completed_runs, last_item_count, last_completed_at FROM stock_sync_state;"
```

Второй запуск с `--apply` сравнит доступность с первым снимком и создаст события только по изменениям. Вывести последние 20 событий:

```powershell
docker exec -it moyskladopt_bot psql -U bot_user -d moyskladopt_bot_test_db -c "SELECT e.id, i.name, e.event_type, e.quantity_before, e.quantity_after, e.detected_at FROM stock_events e JOIN stock_items i ON i.moysklad_id=e.moysklad_id ORDER BY e.id DESC LIMIT 20;"
```

**Важно:** первые два снимка могут не выявить изменений — это корректно, если остатки не менялись. Для проверки именно события следующий шаг — контролируемый тест с фиктивным источником данных, без модификации реального «МойСклад».

## Ограничения этапа

- Пока нет подписок клиентов, персональных фильтров, фонового расписания, очереди сообщений, переходов в приложение и самого механизма Telegram-уведомлений.
- Остатки суммируются по всем складам: прежде чем включать клиентские уведомления, определим, из каких складов ЕЦЗ реально отгружает заказы.
- Отсутствие товара в очередном ответе не интерпретируется как ноль: это защищает от ложных оповещений при изменении каталога.
- Страницы отчёта запрашиваются последовательно, а не как атомарный снимок на стороне API. При изменении количества строк во время выгрузки операция прерывается, однако не все виды изменений между страницами выявляются. Пока запуск ручной, без параллельных процессов.
- Для продакшена далее понадобятся стратегии идемпотентности, повторных попыток, расписание и мониторинг.
- Не коммитьте `.env` и `.env.manual`.
