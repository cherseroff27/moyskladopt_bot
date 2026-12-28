# D5.2 — начальный снимок остатков

D5.1 на VPS подтвердил оба согласованных склада и доступ к API. В момент
проверки ассортимент содержал 4911 позиций, общий отчет остатков 2316, отчет
по складам 2302. Это не три одинаковых множества; совпадение количества строк
не является доказательством полноты. D5.2 отдельно проверяет согласованность.

## Алгоритм

* Только HTTPS GET, без redirects, повторов и переходов по ссылкам ответа.
* Две карточки согласованных складов, затем полные /report/stock/all и
  /report/stock/bystore (stockMode=all, для bystore groupBy=variant).
  Фиксированная пагинация 200 строк, максимум 100 страниц на отчёт, требуется
  стабильный meta.size, все UUID уникальны, размер тела страницы ограничен
  2 МиБ. Общий срок загрузки не больше 240 секунд.
* Сравниваются суммы stock и reserve **по всем складам**, а в БД сохраняются
  только две физические торговые точки. Отрицательные остатки не скрываются;
  свободно = max(stock - reserve, 0). Если один общий товар отсутствует
  в полном отчёте по складам, допускается только stock=reserve=0.
* Товар, присутствующий только в складском отчёте, допускается максимум для
  10 таких товаров: ненулевая физическая строка, нулевая суммарная величина,
  нулевой суммарный резерв, подтверждённая GET-карточка действующего товара.
* Несовпадающие суммы, неверная структура, неизвестные строки, неполная
  страница, отсутствие складских строк одного из двух складов, неверная
  точность количества — отказ без записи. Снимки API не являются
  транзакционным срезом одного мгновения; при активных движениях
  несогласованный результат необходимо повторить, а не обходить проверку.
* Уже перенесённый каталог/классификация не изменяются: остатки хранятся
  отдельно в stock_items, stock_warehouse_items и двух таблицах состояния.
  Номенклатура общего отчёта не приравнивается всему ассортименту.
* Проверяются роль PostgreSQL, серверная метка, версия 18, Alembic и схема.
  Стартовые рабочие таблицы должны быть пустыми. Перед записью повторно
  проверяется пустота внутри транзакции под общим advisory lock и блокировкой
  guarded tables. Повторный apply запрещён. Используются существующие
  sync_stock_snapshot и sync_warehouse_snapshot; начальные снимки не создают
  события. Проверяются точные значения всех строк, по две складские строки на
  каждый товар, состояние runs=1, отсутствие событий/уведомлений/клиентов.
  Commit только после всех проверок. При любом сбое rollback.
* Контейнер одноразовый, не публикует порты, не имеет томов, read-only FS,
  без токена Telegram, фотографий или списков сотрудников. Никаких внешних
  записей МойСклад, рассылок и запуска фоновых служб.

## Локальная приёмка

Из корня репозитория в PowerShell:

```powershell
python .\run_tests.py
$compose = @(
    '--env-file','.env.production.rehearsal',
    '-f','deploy/production/compose.yml',
    '-f','deploy/production/compose.stock-baseline.yml',
    '-p','ecz_bot_rehearsal'
)
docker compose @compose config --quiet
docker compose @compose up -d --wait ecz-postgres
docker compose @compose build stock-baseline
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' stock-baseline check
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' stock-baseline rehearse
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' stock-baseline check
docker compose @compose ps
```

Команда check проверяет пустую схему в транзакции READ ONLY. Rehearse создаёт
синтетический снимок 1 товара (100% локально), проверяет реальные ORM-записи,
состояние и отсутствие событий, затем **обязательно откатывает** транзакцию.
Повторный check подтверждает, что в БД не осталось пробных данных. Не
применять реальный токен локально. При неуспехе не переходить к VPS.

## VPS — только после приёмки кода, доставки проверенного архива

В /opt/ecz-bot:

```bash
compose=(sudo docker compose
    --env-file .env.production.server
    --env-file .env.production.moysklad
    -f deploy/production/compose.yml
    -f deploy/production/compose.stock-baseline.yml
    -p ecz_bot_production
)
"${compose[@]}" config --quiet &&
"${compose[@]}" build stock-baseline &&
"${compose[@]}" run --rm -T --no-deps -e MOYSKLAD_TOKEN= stock-baseline check &&
"${compose[@]}" run --rm -T --no-deps stock-baseline preview
```

**На этом остановиться и принять preview.** Preview не сохраняет ничего.
Показывает только количества строк, согласованных позиций и доступных SKU.
Orphan warning о запущенной веб-админке ожидаем при частичном наборе
Compose-файлов: никогда не использовать --remove-orphans.

После отдельного согласования результата preview и только для всё ещё
пустой production-БД:

```bash
"${compose[@]}" run --rm -T --no-deps stock-baseline apply --confirm initialize-empty-stock
"${compose[@]}" run --rm -T --no-deps -e MOYSKLAD_TOKEN= stock-baseline verify
```

Apply заново получает оба полных отчёта, а не использует устаревшие данные
preview. Verify читает PostgreSQL, не выполняет запросы к МойСклад. При
неопределённом результате commit проверить командой verify; не повторять
apply вслепую. Проверить состояние системы в кабинете и прежние health URL.
Не применять автоматический rollback БД или удаление данных после успешного
commit. Telegram polling, фоновые worker, уведомления остаются выключенными.
