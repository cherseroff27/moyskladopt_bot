# D6.1 — безопасная проверка пути фотографий

D5.3 (stock-worker) продолжает работать независимо. D6.1 — одноразовый
контейнер `images-check`, не worker. Он не меняет ни одну таблицу,
не публикует/удаляет файлы, не запускает Telegram, не читает клиентские данные.
МойСклад используется исключительно через GET. Данные оригинала и миниатюры
живут в памяти до завершения проверки.

- `check`: без токена и внешних API, проверяет identity PostgreSQL 18,
  соответствие Alembic и моделей, read-only транзакцию, выборку рабочего каталога
  и синтетическую конвертацию PNG/JPEG/WebP → JPEG (WebP добавлен в D6.2).
- `preview`: та же проверка, затем HTTPS health существующего хранилища и
  получение первой фотографии нескольких товаров по UUID из рабочего каталога.
  По умолчанию 5 товаров, максимум 10; можно ограничить выборку подстрокой имени
  через `--query`. В отчёте только счётчики и диагностические сообщения;
  токены, тела API и подписанные ссылки не выводятся.
- Отсутствие или изменение метаданных не трактуется как отсутствие фотографии.
  Пустая коллекция должна быть подтверждена отдельным GET. Если все выбранные
  товары без фото или возникла ошибка, exit code 1: нужна другая выборка или
  диагностика.
- Только HTTPS. Токен передаётся только точному API МойСклад. Перенаправления
  ручные (до 4 запросов); хосты под moysklad.ru разрешены после проверки
  публичного DNS, сторонние хосты требуют явного списка точных имён
  `ECZ_IMAGE_STORAGE_HOSTS`. DNS-проверка не является закреплением IP
  соединения; не добавлять неизвестные хосты. При неизвестном хосте выводится
  только его имя, дальнейший GET не выполняется.
- На этапе /download API получает `Accept: application/json;charset=utf-8`
  и `Accept-Encoding: gzip`, как в существующем клиенте фотографий.
  Хранилище получает `Accept: image/*` и `Accept-Encoding: identity`, без
  токена МойСклад. HTTP-ошибки для двух этапов различаются. Сжатое HTTP-тело
  конечного ответа по-прежнему отклоняется до чтения изображения.
- Оригинал PNG/JPEG/статический WebP ≤10 MiB и ≤25 млн пикселей; миниатюра JPEG ≤160 px по
  каждой стороне и ≤65536 байт. Ограничены выборка, частота запросов
  (последовательно), таймауты и память контейнера.
- HTTPS health проверяется по HTTP 204 и заголовку X-ECZ-Thumbnail-Store: 1.
  Это не проверка действительности токена загрузки. На D6.1 токен публикации
  категорически не требуется. Существующее хранилище и Phoenix Service
  не перенастраиваются.

## Локальная репетиция (PowerShell)

Из корня репозитория в активной .venv:

```powershell
python .\run_tests.py
$compose = @(
    '--env-file','.env.production.rehearsal',
    '-f','deploy/production/compose.yml',
    '-f','deploy/production/compose.images-check.yml',
    '-p','ecz_bot_rehearsal'
)
docker compose @compose config --quiet
docker compose @compose up -d --wait ecz-postgres
docker compose @compose build images-check
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' images-check check
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' images-check preview
if ($LASTEXITCODE -ne 1) { throw 'Expected refusal without token' }
docker compose @compose ps
```

D2 уже должна быть выполнена в rehearsal-БД. Не запускать настоящий preview
с рабочими секретами на тестовой машине.

## VPS — только после локальной приёмки

После доставки и проверки контрольной суммы обновления нормализовать права
только на поставленные исходники (не .env); при `umask 077` tar может
создать их с правами 600, а образ запускается от UID 10001:

```bash
cd /opt/ecz-bot
chmod 644 app/production_image_check.py \
    deploy/production/compose.images-check.yml \
    README/README_PRODUCTION_D6_1.md
```

Далее из /opt/ecz-bot:

```bash
compose=(sudo docker compose
    --env-file .env.production.server
    --env-file .env.production.moysklad
    -f deploy/production/compose.yml
    -f deploy/production/compose.images-check.yml
    -p ecz_bot_production
)
"${compose[@]}" config --quiet &&
"${compose[@]}" build images-check &&
"${compose[@]}" run --rm -T --no-deps -e MOYSKLAD_TOKEN= images-check check
```

Если офлайн-проверка успешна, запустить отдельно:

```bash
"${compose[@]}" run --rm -T --no-deps images-check preview --query Победа --limit 3
```

Если появится отказ неизвестного DNS-имени, не обходить проверку:
зафиксировать только имя и согласовать его происхождение отдельно.
Не передавать `.env.production.moysklad` или токен загрузки в чат.
Не использовать --remove-orphans: работающий web и stock-worker могут быть
отмечены orphan, поскольку в данном Compose описаны только разовая проверка
и PostgreSQL.

## Следующий этап D6.2

Только после проверки реального пути и форматов: отдельный worker с
ограничением объёма, интервалами, повторными попытками, производственным
пространством кэша, безопасной публикацией миниатюр и общим кэшем читателей
(веб и бот — только чтение), проверка атомарной замены и отказоустойчивости.
До приёмки D6.1 постоянный worker/публикация не активируются.
