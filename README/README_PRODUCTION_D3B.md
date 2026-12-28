# D3b — защищённый runtime рабочего Telegram-бота

D3a принят на двух окружениях: 786 тестов, реальная сборка и APP CHECK как на Windows,
так и на VPS. Производственная БД, Phoenix Service и thumbnail store продолжают работать.

## Границы этапа

- Новый compose.bot.yml объединяется с compose.yml (и при необходимости
  compose.application.yml) под прежним именем проекта. Профили bot-check и bot-live
  разделены. Обычный up не включает ни один из этих сервисов. Нет проброса портов,
  доступной извне админки или подключения к сети Phoenix. Отдельная bridge-сеть
  bot_egress нужна для исходящих запросов HTTPS к Telegram.
- Telegram-проверка: валидные числовые ID администраторов и классификаторов,
  отдельный токен, точное имя @ECZ_Phoenix_bot и ID из токена, отсутствие webhook.
  До запросов к Telegram — проверка DB identity + схемы read-only из D3a.
  Только getMe и getWebhookInfo; не удаляет webhook, не сбрасывает накопившиеся
  обновления и не начинает polling или рассылку. Секреты МойСклад и загрузки
  миниатюр в bot-check явно пустые.
- Публичный polling подготовлен в отдельном профиле, но отключён по умолчанию.
  Прямой запуск app.main на production запрещён; локальный тестовый запуск остаётся.
  Запуск требует явной активации, токена МойСклад и свежих ненулевых снимков
  двух складов (не старше 30 минут), отдельного решения при ненулевой очереди
  Telegram. Session-level advisory lock защищает от второго polling с этой БД,
  пока удерживается соединение. При отказе или неясном результате освобождения
  блокировки соединение не возвращается в пул.
- Реальный public polling не входит в ручную приёмку D3b. Для него сначала нужны
  D4, D5, общий runtime для фото/телеметрии и резервная копия; запуск D7.
  Worker и image-sync всё ещё тестовые entrypoints; их не запускаем на production.
- Генератор create-bot-env.py работает из интерактивного SSH, ввод токена без эха,
  формат ID проверяется и .env.production.bot создаётся с 0600 без перезаписи.
  Файл не передаётся в Git/архивы или образ. Не выводить его содержимое и полный
  compose config/inspect в чат. При запуске контейнера токен передаётся через
  переменные окружения, доступные администратору Docker.

## D3b.1 локальная репетиция (без токена)

```powershell
python .\run_tests.py
$compose = @('--env-file','.env.production.rehearsal','-f','deploy/production/compose.yml','-f','deploy/production/compose.application.yml','-f','deploy/production/compose.bot.yml','-p','ecz_bot_rehearsal')
docker compose @compose config --quiet
docker compose @compose build bot-check
docker compose @compose run --rm -T --no-deps -e 'BOT_TOKEN=' -e 'ADMIN_TELEGRAM_IDS=' -e 'CLASSIFICATION_STAFF_IDS=' bot-check check
if ($LASTEXITCODE -eq 0) { throw 'Unexpected success without token' }
```

Ожидается ненулевой код 1, [BOT CHECK] ОШИБКА: Не задан корректный BOT_TOKEN
рабочего бота. Это преднамеренная проверка fail-closed, а не неуспешная приёмка.
Не вводите реальный токен локально для этого теста, не запускайте bot.
APP CHECK можно повторить с тем же compose (пересборка app-check).

## D3b.2 VPS (только после приёмки D3b.1 и переноса принятого кода)

Из /opt/ecz-bot выполнить python3 deploy/production/create-bot-env.py
в интерактивном терминале. Ввести токен нового бота, числовые Telegram ID
администраторов, при необходимости отдельно ID сотрудников классификации.
Никому не передавать содержимое файла. Открытый ввод ID не печатает токен.
Не перезаписывать .env.production.server.

```bash
cd /opt/ecz-bot
compose=(sudo docker compose --env-file .env.production.server --env-file .env.production.bot -f deploy/production/compose.yml -f deploy/production/compose.application.yml -f deploy/production/compose.bot.yml -p ecz_bot_production)
"${compose[@]}" config --quiet
"${compose[@]}" build bot-check
"${compose[@]}" run --rm -T --no-deps bot-check check
"${compose[@]}" ps
```

Ожидается подтверждение имени бота, webhook отсутствует, счётчик ожидающих
обновлений и количество сотрудников, [BOT CHECK] OK. Ненулевая очередь не удаляется
и требует решения перед будущим live. Только postgres остаётся запущенным.
При ошибке не повторять с другим ботом без выяснения причины; не присылать креды.
