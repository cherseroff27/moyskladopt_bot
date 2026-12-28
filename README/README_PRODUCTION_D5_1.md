# D5.1 — безопасная проверка API МойСклад на VPS

D4 (кабинет по HTTPS) не изменяется. D5.1 не активирует Telegram polling,
уведомления, синхронизацию, импорт остатков или запись в production БД.
Не вызывает API создания/изменения документов и контрагентов МойСклад.
Это предварительная диагностика, не полный снимок остатков.

## Изоляция

Контейнер `moysklad-check` (профиль с таким же именем) получает ровно один
секрет, `MOYSKLAD_TOKEN`, из переменной Compose `ECZ_MOYSKLAD_TOKEN`.
Он не подключён к backend PostgreSQL или общей сети Caddy, не публикует порты,
не имеет постоянных томов, выполняется непривилегированным пользователем
образа приложения с read-only файловой системой. После запуска
`compose run --rm` удаляется. Не использовать `up` всего проекта.

Пять последовательных GET-запросов к HTTPS API, без перенаправлений,
без повторов при ошибке, без переходов на ссылки из ответа:
- Две карточки складов по согласованным UUID (проверяются имя, UUID, активность).
  - main — ОСНОВНОЙ склад (597d79fe-a94b-11ed-0a80-0e7e001434de),
    торговая точка «8 Марта, 8».
  - sample — Образцовый 2 ФЕНИКС (381130f4-5c06-11f1-0a80-0caf00173abd),
    торговая точка «Образцовый рынок».
- Первая страница /entity/assortment с реальными параметрами чтения каталога.
- Первая страница /report/stock/all с stockMode=all.
- Первая страница /report/stock/bystore с stockMode=all, groupBy=variant.

В каждом списке максимум 5 строк; тело ответа до 2 МиБ. Проверяются
метаданные, структура, UUID, числовые stock/reserve. Не выводятся названия
товаров, цены, остатки в штуках, данные клиентов, произвольные ответы API,
заголовки или токен. Успех подтверждает доступ к конкретным GET, но не
доказывает полноту каталога, наличие строк обоих складов в первой странице
или недоступность операций записи у токена. Полная проверка остатков отдельно.

## Локальная приёмка (PowerShell)

Из корня репозитория после переключения на ветку D5.1:

```powershell
python .\run_tests.py
$compose = @(
    '--env-file','.env.production.rehearsal',
    '-f','deploy/production/compose.yml',
    '-f','deploy/production/compose.moysklad.yml',
    '-p','ecz_bot_rehearsal'
)
docker compose @compose config --quiet
docker compose @compose build moysklad-check
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' moysklad-check check
if ($LASTEXITCODE -ne 1) { throw 'Expected refusal without token' }
docker compose @compose ps
```

Ожидается контролируемая ошибка `[MS CHECK] ОШИБКА: Не задан корректный токен МойСклад`.
Реальные токены не требуются. Полный тестовый прогон использует тестовую БД,
а проверки D5.1 — исключительно локальный MockTransport.

## Проверка на VPS после принятия кода и доставки проверенного архива

В новом SSH-сеансе, из /opt/ecz-bot:
```bash
cd /opt/ecz-bot
python3 deploy/production/create-moysklad-env.py
```

Ввести токен скрыто, не передавать его в сообщениях или командах shell.
Предпочтительно выделить подходящую учётную запись с минимальными правами
на чтение товаров, складов и остатков. Утилита создаёт только
`.env.production.moysklad` с правами 0600, не перезаписывает существующий файл.
Не выводить `docker compose config` без --quiet и не печатать файл секретов.
Не добавлять его в Git или архив исходников.

```bash
cd /opt/ecz-bot
compose=(sudo docker compose
    --env-file .env.production.server
    --env-file .env.production.moysklad
    -f deploy/production/compose.yml
    -f deploy/production/compose.moysklad.yml
    -p ecz_bot_production
)
"${compose[@]}" config --quiet &&
"${compose[@]}" build moysklad-check &&
"${compose[@]}" run --rm -T --no-deps moysklad-check check
```

Успешная проверка заканчивается `[MS CHECK] OK: только 5 GET-запросов; БД,
Telegram и запись в МойСклад не использовались`. При ошибке не переходить к
D5.2: HTTP 401 — проверить токен, HTTP 403 — права, HTTP 429 — лимиты,
ошибка UUID/имени — согласовать склад, ошибка формата — проверить совместимость
с фактическим API. Ни один сбой не запускает дальнейшие внешние операции.

Работающие контейнеры не пересоздаются. D5.2 будет отдельным этапом полной
проверки начального снимка двух торговых точек без рассылки уведомлений.
