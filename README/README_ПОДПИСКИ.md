# ЕЦЗ — подписки на товары. Этап 2

## Что готово

- Поиск по названию / артикулу **среди 2343 синхронизированных товарных строк** в `stock_items` (`/find моцарелла`).
- Просмотр и удаление личных подписок (`/subscriptions`, страницы `/subscriptions 2` и т.д.).
- Подписка доступна **только клиентам со статусом `active`**, в личном чате Telegram.
- Нажатие кнопки подписки безопасно при повторе: уникальное ограничение в PostgreSQL исключает дубли.
- Данные привязываются к ID клиента (`clients.id`) и UUID товара (`stock_items.moysklad_id`).
- **Нет вызовов API МойСклад, Telegram-рассылок или изменений существующего каталога.**

⚠️ Подписка **пока не вызывает автоматическое сообщение** о поступлении. Это этап создания управляемого пользователем списка интересов. Следующий этап — сопоставление с `stock_events`, очередь отправки и защита от повторных сообщений.

⚠️ Остатки импортированы **сразу по всем складам**. Не используйте их как обещание клиенту о доступности к отгрузке, пока не определён отгрузочный склад/склады ЕЦЗ. `free_on_hand` = `max(stock - reserve, 0)`.

## Установка (Windows, PyCharm, корень проекта)

1. Сохраните незакоммиченные изменения/проверьте `git status`. Остановите `run_manual_bot.py`, если он запущен.
2. Распакуйте архив **в корень `moyskladopt_bot`**, сохраняя структуру `app/`, `alembic/`, `tests/`. Существующие Python-модули не перезаписываются: в архиве только новые файлы и скрипт подключения.
3. Выполните:

```powershell
python apply_stock_subscriptions.py
```

Скрипт аккуратно добавляет две строки в `app/main.py` (импорт и `dp.include_router`) и одну строку в `app/models/__init__.py` (регистрация модели). Скрипт идемпотентен; при несовпадении исходных строк прекращает работу, не пытаясь угадать содержимое других файлов. **Не копируйте полный `main.py` из старого архива.**

4. Примените новую миграцию **только к тестовой базе**. База `moyskladopt_bot_test_db` уже содержит первый снимок из 2343 товаров:

```powershell
$env:DB_NAME = "moyskladopt_bot_test_db"
python -m alembic current
python -m alembic upgrade head
python -m alembic current
Remove-Item Env:DB_NAME
```

Ожидаемая новая ревизия: `20261102_01` (родитель `20261031_01`). Если команда миграции упала, не запускайте бот: сначала разберитесь с ошибкой и снимите PowerShell-override командой `Remove-Item Env:DB_NAME -ErrorAction SilentlyContinue`.

5. Проверьте таблицу:

```powershell
docker exec -it moyskladopt_bot psql -U bot_user -d moyskladopt_bot_test_db -c "SELECT to_regclass('public.stock_subscriptions');"
```

Ожидается `stock_subscriptions`.

6. Запустите тесты:

```powershell
python run_tests.py -v
```

Если прежде было ровно **203** теста, теперь ожидаем **228** (25 новых). В конце должно быть **`OK`**.

## Ручная проверка через тестового Telegram-бота

```powershell
python run_manual_bot.py --check
python run_manual_bot.py
```

Бот должен использовать **отдельный токен** и **тестовую PostgreSQL**. Модуль подписок не обращается к «МойСклад», поэтому `MOYSKLAD_READ_ONLY` может оставаться `0`.

Из Telegram-аккаунта **с уже подтверждённой регистрацией (`active`)**:

1. `/find молоко` — появится список с кнопками 🔔; поиск выдаёт до 8 совпадений за запрос.
2. Нажмите кнопку 🔔 для выбранного товара. Должно появиться «Подписка добавлена».
3. Нажмите её ещё раз. Должно появиться «Вы уже подписаны».
4. `/subscriptions` — товар должен присутствовать в списке.
5. Нажмите 🔕 для удаления. Обновите `/subscriptions`: товара не должно быть.
6. Из аккаунта со статусом `rejected` или `pending` вызовите `/find молоко`: доступ должен быть закрыт.

**SQL-проверка после добавления подписки:**

```powershell
docker exec -it moyskladopt_bot psql -U bot_user -d moyskladopt_bot_test_db -c "SELECT s.id, c.telegram_id, i.name, i.free_on_hand FROM stock_subscriptions s JOIN clients c ON c.id=s.client_id JOIN stock_items i ON i.moysklad_id=s.moysklad_id ORDER BY s.id DESC LIMIT 10;"
```

## Новые файлы

- `app/models/stock_subscription.py` — модель таблицы `stock_subscriptions`.
- `app/services/stock_subscription_service.py` — поиск, право доступа, добавление и удаление подписки.
- `app/handlers/stock_subscriptions.py` — команды `/find`, `/subscriptions` и кнопки.
- `alembic/versions/20261102_01_stock_subscriptions.py` — миграция.
- `tests/test_stock_subscriptions.py` — 25 автономных тестов без реального API/Telegram/БД.
- `apply_stock_subscriptions.py` — минимальное подключение новых обработчика и модели.

## Коммит после успешного запуска

`feat(stock): add opt-in product subscriptions and Telegram search`

Не включайте в коммит `.env`, `.env.manual`, токены и реальные данные клиентов.

## Что следующим шагом

1. Определить, какие склады и типы номенклатуры участвуют в отгрузках ЕЦЗ.
2. Подобрать `active`-клиентов, которые **подписаны** на товары события `became_available`.
3. Сформировать устойчивую очередь уведомлений (`stock_notification_outbox`) с уникальностью `(client_id, event_id)`, статусами доставки, повторными попытками и ограничением частоты.
4. Сначала протестировать рассылку только тестовым Telegram-пользователям. Производственную рассылку разрешать отдельно.
