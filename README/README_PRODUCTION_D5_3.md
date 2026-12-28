# D5.3 — постоянная синхронизация остатков, без отправки Telegram

D5.2.1 принят на VPS 28.12.2026: 2313 позиций общего снимка, 4626
складских строк, main=1147 и sample=620 доступных SKU, completed_runs=1,
событий и уведомлений 0, независимый verify успешен.

## Границы этапа

* Старый run_stock_worker.py остаётся тестовым. Новый отдельный production
  контейнер использует исключительно app.production_stock_worker.
* Источник — проверенный алгоритм D5.2.1: две полные детализированные
  выдачи и строгая проверка расхождений, включая дополнительные краткие
  GET-отчёты для внешних резервов. Никаких записей в МойСклад.
* Перед обновлением требуется уже успешно инициализированный снимок,
  проверяются серверная идентичность, роль, PostgreSQL 18, схема Alembic,
  состав строк и поколения общего и обоих складских состояний.
* Сессионная advisory-блокировка не позволяет запустить две копии
  worker. Перед записью проверяется, что соединение с блокировкой не
  заменилось. Общий transaction lock существующих сервисов + повторная
  проверка поколения защищают от конкурентного сохранения устаревшего
  снимка. Загрузка API выполняется вне транзакции записи.
* Существующие sync_stock_snapshot/sync_warehouse_snapshot обновляют
  оба снимка атомарно. Защита от массового исчезновения не обходится
  (при таком отказе требуется отдельная диагностика); исторические
  строки остаются с нулевым stock/reserve/free_on_hand и прежней датой.
  Перед commit сравниваются все свежие строки с API и проверяется
  нулевое состояние старых записей, число строк, оба склада и счётчики.
* Сохраняются реальные события остатков и окна поступлений существующих
  сервисов, но **не** создаются записи доставки, не загружаются документы
  поступлений и не отправляются уведомления. Перед активацией будущей
  рассылки отдельно зафиксировать watermark исторических событий.
  Не подключать токен Telegram к этому контейнеру.
* Интервал 10 минут между началами успешных циклов (минимум 60 секунд
  отдыха после слишком длинного цикла). При ошибке целиком повторяется
  цикл через 60/120/240/480/600 секунд, но не чаще и не дольше интервала.
  Неполные/несогласованные отчёты не сохраняются. Сетевой дедлайн D5.2.1
  остаётся 240 секунд; частичные страницы не переиспользуются.
* Веб-кабинет показывает факт успешного обновления по времени в PostgreSQL.
  Статус локального supervisor пока не подключён к VPS, поэтому блок
  «Плановые задачи» может по-прежнему не иметь данных. Для процесса
  использовать docker compose ps/logs; запуск stock-worker не включает
  bot или image worker.
* Контейнер без опубликованных портов и томов, read-only FS, отдельная
  сеть egress, только токен МойСклад и ограниченная роль production БД.
  Live запуск требует отдельного ECZ_STOCK_WORKER_ACTIVATION и --confirm.

## Локальная приёмка (пустой rehearsal, после D5.2 rehearsal)

В PowerShell, из корня проекта:

```powershell
python .\run_tests.py
$compose = @(
    '--env-file','.env.production.rehearsal',
    '-f','deploy/production/compose.yml',
    '-f','deploy/production/compose.stock-worker.yml',
    '-p','ecz_bot_rehearsal'
)
docker compose @compose config --quiet
docker compose @compose up -d --wait ecz-postgres
docker compose @compose build stock-worker
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' stock-worker rehearse
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' stock-worker check
docker compose @compose ps
```

Rehearse выполняет начальную и последующую синтетическую синхронизации
в одной транзакции, проверяет второе поколение, реальные значения,
обнуление одного склада, затем откатывает всё, включая события.
Повторная проверка пустоты выполняется автоматически внутри rehearse.
Последующий check должен **отказать** из-за отсутствующего начального
снимка (код 1) — worker не имеет права стартовать без D5.2.
Не использовать реальный API или токен локально.

## VPS — после приёмки кода и доставки архива

В новом shell в /opt/ecz-bot:

```bash
compose=(sudo docker compose
    --env-file .env.production.server
    --env-file .env.production.moysklad
    -f deploy/production/compose.yml
    -f deploy/production/compose.stock-worker.yml
    -p ecz_bot_production
)
"${compose[@]}" config --quiet &&
"${compose[@]}" build stock-worker &&
"${compose[@]}" run --rm -T --no-deps -e MOYSKLAD_TOKEN= stock-worker check &&
"${compose[@]}" run --rm -T --no-deps stock-worker preview
```

Остановиться после preview для приёмки. Не применять --remove-orphans:
web запущен с другим overlay и должен продолжать работу.

После отдельного согласования результата и **до запуска loop**,
одиночная проверка реального обновления, затем check:

```bash
"${compose[@]}" run --rm -T --no-deps \
    -e ECZ_STOCK_WORKER_ACTIVATION=refresh-confirmed-stock \
    stock-worker once --confirm refresh-confirmed-stock
"${compose[@]}" run --rm -T --no-deps -e MOYSKLAD_TOKEN= stock-worker check
```

Второе поколение, текущие строки и события проверяются перед COMMIT.
Если соединение прервалось, сначала проверяем check и логи; не повторяем
вслепую. Затем после отдельной приёмки один раз создаём файл активации
без секретов (права 600) и добавляем его в compose:

```bash
umask 077
printf '%s\n' 'ECZ_STOCK_WORKER_ACTIVATION=refresh-confirmed-stock' > .env.production.stock-worker
compose=(sudo docker compose
    --env-file .env.production.server
    --env-file .env.production.moysklad
    --env-file .env.production.stock-worker
    -f deploy/production/compose.yml
    -f deploy/production/compose.stock-worker.yml
    -p ecz_bot_production
)
"${compose[@]}" config --quiet &&
"${compose[@]}" up -d --no-deps stock-worker
"${compose[@]}" ps
"${compose[@]}" logs --tail 60 stock-worker
```

Проверить минимум два штатных цикла, новый last_completed_at в кабинете,
health URL Phoenix, ECZ и миниатюр. Для остановки:
`"${compose[@]}" stop stock-worker` (не down, не remove-orphans).
