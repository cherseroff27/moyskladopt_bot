# D6.2 — автономный image-worker

D6.1 принята на VPS: три оригинала успешно скачаны через
`s3.ru-6.storage.selcloud.ru` и декодированы. D6.2 не меняет работающие web,
stock-worker, Phoenix Service или Telegram. Для чтения имён и UUID используется
отдельная проверяемая production-БД PostgreSQL 18 в транзакции READ ONLY.
Секреты Telegram и старого uploader запрещены. Бот не запускается.

## Состав и ограничения

- Один непривилегированный (UID 10001) worker, отдельный Docker Volume
  `image_cache` в /var/lib/ecz-images. Инициализирующий маркер в образе
  переносится в новый named volume, writer проверяет маркер и доступ на запись.
  Запись файлов только в этот том (и tmpfs). Блокировка flock не позволяет
  запустить два writer на одном томе. Не запускать одновременно прежний
  тестовый uploader, публикующий в то же HTTPS-хранилище.
- Полная коллекция (до 20 фото и 50 MiB на товар), запросы последовательно.
  Отдельный GET коллекции до и после скачивания непустой галереи проверяет
  состав и порядок. Не подтверждённое отсутствие метаданных или неполный
  альбом считается ошибкой, не пустой галереей. Каждый оригинал JPEG/PNG/статический WebP
  ≤10 MiB/25 млн пикселей декодируется Pillow до изменения манифеста.
- Том не использует хэш секретов. Структура:
  `items/<uuid>/manifest.json`, `items/<uuid>/<sha256>.png|jpg|webp`,
  `status.json`. Манифест содержит порядок галереи, SHA-256, размер,
  подтверждённую дату, следующую попытку и отдельный факт публикации.
  Сначала записываются неизменяемые blobs, затем атомарно заменяется
  манифест (fsync); старые незадействованные blobs удаляются только после
  этого. При перезапуске очищаются только собственные временные/осиротевшие
  файлы. Невалидный манифест не позволяет проводить уборку.
- До 8192 MiB файлов по умолчанию (настройка 256–16384 MiB), резерв свободного
  места на диске 2 GiB. Лимит контролирует приложение, это не файловая квота
  ОС; место под временную запись, журналы и манифесты ограничивается.
  При достижении лимита безопасная остановка текущего цикла, старые фото
  не вытесняются. Товары, ушедшие из рабочего каталога, не удаляются
  автоматически. Фактический объём и длительность первоначальной загрузки
  зависят от количества и размера фотографий.
- Свежие галереи не скачиваются повторно 24 часа; непроверенные — первыми.
  При плановой перепроверке скачиваются и сравниваются оригиналы, а не
  только URL: семантика метаданных версии картинки не подтверждена.
  Неизменившиеся blobs не переписываются. Нет неверного предположения,
  что неизменная ссылка означает неизменное изображение.
- Отдельные повторные попытки загрузки (30 минут) и публикации (5 минут).
  Публикация подтверждается HTTP 204 + маркером и контрольным публичным
  GET с совпадением байтов. Повторное подтверждение не реже 7 дней.
  DELETE только при подтверждённо пустой галерее и наличии записи о
  ранее опубликованной этим worker миниатюре. Отказ не считается удалением.
  Существующий thumbnail-store при успешном PUT заменяет предыдущую
  миниатюру товара: возможен короткий разрыв между заменой на сервере и
  локальным подтверждением (например, при падении после PUT). Повторная
  попытка идемпотентна. Локальный оригинал остаётся в кеше.
- До 40 товаров за цикл, интервал 3 минуты (2–60, лимит 1–100), не менее
  секунды между товарами, одна загрузка одновременно. При трёх сбоях
  подряд цикл прекращается и позже возобновляется. При недоступности
  HTTPS health цикл не начинает публикацию или изменение галерей.
  При TERM заканчивается ограниченная по времени текущая операция.
- Статус цикла в журнале и атомарном `status.json` (catalog, known,
  with_photos, empty, missing_files, current, published, pending,
  bytes/quota, ошибки, завершённость и время). `published_this_cycle`
  отдельно от всех подтверждённых текущих миниатюр. Проверка файлов в
  краткой сводке проверяет наличие и размер, SHA-256 проверяется при чтении.
  Подключение к разделу «Состояние системы» и кэш читателей только в D6.3;
  в D6.2 работающие интерфейсы не изменяются.
- Никаких внешних API в `check` и `rehearse`; реальные секреты запрещены.
  `rehearse` создаёт временный подкаталог на томе, выполняет синтетический
  PUT/GET через MockTransport, проверяет повторное открытие и удаляет
  тестовые данные. Не изменяет рабочие манифесты. Внешняя публикация
  разрешена только `once/loop` с двумя явными ключами активации.

## 1. Локальная приёмка (PowerShell)

Из корня репозитория в .venv, D2 репетиционная БД уже заполнена каталогом.

```powershell
python .\run_tests.py

$compose = @(
    '--env-file','.env.production.rehearsal',
    '-f','deploy/production/compose.yml',
    '-f','deploy/production/compose.image-worker.yml',
    '-p','ecz_bot_rehearsal'
)

docker compose @compose config --quiet
docker compose @compose up -d --wait ecz-postgres
docker compose @compose build image-worker

docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' -e 'ECZ_IMAGE_UPLOAD_TOKEN=' image-worker check
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' -e 'ECZ_IMAGE_UPLOAD_TOKEN=' image-worker rehearse
docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' -e 'ECZ_IMAGE_UPLOAD_TOKEN=' image-worker check

docker compose @compose run --rm -T --no-deps -e 'MOYSKLAD_TOKEN=' -e 'ECZ_IMAGE_UPLOAD_TOKEN=' image-worker once --confirm sync-product-images
if ($LASTEXITCODE -ne 1) { throw 'Expected refusal without activation' }

docker compose @compose ps
```

Первая и последняя CHECK: на новом томе known/with_photos/published = 0.
REHEARSE: один синтетический товар с WebP/PNG/JPEG и подтверждение
публикации JPEG; затем
временные файлы удалены. Постоянный worker не запущен. Тест блокировки
flock выполняется в Linux, на Windows пропускается; реальный контейнер
работает на Linux и использует flock в режиме rehearse.

## 2. VPS (после локальной приёмки)

После передачи и проверки SHA256 архива поправить права ТОЛЬКО на
поставленные исходники, Dockerfile и конфигурацию Compose (не секреты!).

```bash
cd /opt/ecz-bot
chmod 644 app/production_image_worker.py app/services/production_image_cache.py \
    deploy/production/Dockerfile.app deploy/production/compose.image-worker.yml \
    deploy/production/create-image-env.py README/README_PRODUCTION_D6_2.md

compose=(sudo docker compose
    --env-file .env.production.server
    -f deploy/production/compose.yml
    -f deploy/production/compose.image-worker.yml
    -p ecz_bot_production
)
"${compose[@]}" config --quiet &&
"${compose[@]}" build image-worker &&
"${compose[@]}" run --rm -T --no-deps -e MOYSKLAD_TOKEN= -e ECZ_IMAGE_UPLOAD_TOKEN= image-worker check &&
"${compose[@]}" run --rm -T --no-deps -e MOYSKLAD_TOKEN= -e ECZ_IMAGE_UPLOAD_TOKEN= image-worker rehearse
```

Не использовать --remove-orphans: работающие web и stock-worker в других
файлах Compose. Не выполнять down или down -v. Не менять существующий
thumb-store или Caddy. Переход к реальной записи — отдельное подтверждение.

## 3. Реальная публикация (только после успешной проверки тома)

Подтвердить, что прежний тестовый загрузчик не пишет в это же хранилище.
Введённый ранее токен ECZ_UPLOAD_TOKEN уже есть в контейнере thumbnails.
Новый файл использует тот же секрет только для writer; токен не показывать,
не отправлять в чат и не передавать на локальную машину. Вариант скрытого
копирования через pipe (явно вызванный пользователем, без вывода значения):

```bash
sudo docker inspect --format '{{json .Config.Env}}' ecz-thumbnail-store-thumbnails-1 |
    python3 deploy/production/create-image-env.py --from-store-stdin
```

Альтернатива: `python3 deploy/production/create-image-env.py`, скрытый
интерактивный ввод того же токена. Файл .env.production.images создаётся
однократно с правами 600 и без активации. Только точный подтверждённый
S3 endpoint, без wildcard.

```bash
compose=(sudo docker compose
    --env-file .env.production.server
    --env-file .env.production.moysklad
    --env-file .env.production.images
    -f deploy/production/compose.yml
    -f deploy/production/compose.image-worker.yml
    -p ecz_bot_production
)
"${compose[@]}" config --quiet &&
"${compose[@]}" run --rm -T --no-deps \
    -e ECZ_IMAGE_WORKER_ACTIVATION=sync-product-images \
    image-worker once --confirm sync-product-images --query Победа --limit 3
```

Эта команда уже записывает оригиналы в том и публикует реальные миниатюры
(заменяет старую миниатюру для каждого успешно обработанного товара).
Ожидается selected/processed 3, with_photos 3, published 3, без ошибок.
При ошибке не вызывать DELETE вручную, собрать журнал. После исправления
причины повторная попытка по сохранённому расписанию; не стирать том.

Повторить check с пустыми токенами. После приёмки реальной публикации и
согласования постоянного режима записать отдельный файл активации:

```bash
(umask 077; printf '%s\n' 'ECZ_IMAGE_WORKER_ACTIVATION=sync-product-images' > .env.production.image-activation)
compose=(sudo docker compose
    --env-file .env.production.server
    --env-file .env.production.moysklad
    --env-file .env.production.images
    --env-file .env.production.image-activation
    -f deploy/production/compose.yml
    -f deploy/production/compose.image-worker.yml
    -p ecz_bot_production
)
"${compose[@]}" config --quiet &&
"${compose[@]}" up -d --no-deps image-worker
"${compose[@]}" logs --tail 50 image-worker
```

Остановить только worker: `"${compose[@]}" stop image-worker`. Том остаётся.
Не запускать второй writer, не удалять Docker Volume. D6.3 отдельно
подключит читателей read-only и статус; текущие web и bot не используют
этот cache автоматически.


## D6.2 — исправление WebP после первой автономной загрузки

На VPS при 6 завершённых циклах получено 31 ошибку из 240 попыток,
из них 29 — отказ формата PNG/JPEG. Диагностика пяти проблемных товаров
показала 6 оригиналов WebP. Поддержка добавлена только для статического WebP:
проверка RIFF/WEBP, декодирование Pillow с прежними ограничениями размеров,
точные SHA-256 исходных байтов, расширение `.webp` в манифесте и на диске.
PNG/JPEG сохраняются по прежним правилам. Невалидные файлы и анимированные
WebP отклоняются с сохранением прежнего состояния. Остальные форматы не
разрешены автоматически. Публичный PUT/GET остаётся JPEG 160 px; прежние
URL и правила подтверждения публикации не меняются.

Существующий том v1 совместим с новым кодом: миграция, очистка и скачивание
всего каталога заново не требуются. Старый worker не понимает новые WebP
манифесты, поэтому после первой WebP-записи нельзя просто откатить код к
предыдущей версии. При необходимости остановить только image-worker и
диагностировать проблему, сохранив том; не запускать старый writer на нём.

После локальной приёмки перенести три изменённых Python-модуля и README
на VPS, выставить 644 только на исходники. Собрать новый image-worker,
затем остановить только прежний image-worker (не web/stock-worker), выполнить
`check` и `rehearse` с пустыми токенами. `rehearse` использует writer_lock,
поэтому выполняется только после остановки фонового writer. После успеха
пересоздать только `image-worker` с прежним файлом активации и прежним томом
через `up -d --no-deps --force-recreate image-worker`. Ранее отклонённые
товары снова попадут в обработку по сохранённому 30-минутному расписанию;
не сбрасывать вручную retry_at и не запускать параллельный writer.
Проверить несколько последующих CYCLE и отдельный `check`: нет ошибок
публикации/отсутствующих файлов, счётчик known растёт, проблемные WebP
появляются в манифестах. Возможные сетевые сбои (HTTP 502 и т. п.) остаются
отдельной категорией и обрабатываются штатными повторами.
