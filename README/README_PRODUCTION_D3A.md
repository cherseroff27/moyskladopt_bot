# D3a — образ приложения и изолированная проверка

D2b принят: отдельный PostgreSQL 18 на VPS, схема 20261204_03,
каталог 4911/14, 4911 состояний, 20 назначений, 145 историй, 21 пустая таблица.
До и после импорта Phoenix Service HTTP 303, thumbnail store HTTP 204.

## Что меняется

- Отдельный Dockerfile.app на Python 3.12: зафиксированные зависимости,
  Pillow для миниатюр, непривилегированный UID 10001, только нужные исходники.
  Dockerfile.app.dockerignore — разрешающий список, без .env, runtime, экспортов и дампов.
- compose.application.yml дополняет (не заменяет) D2 compose.yml. Сервис
  app-check доступен только по профилю/явному имени, не публикует порты,
  не использует общую сеть Phoenix, не имеет внешних токенов и подключён лишь к
  существующей внутренней backend-сети. Корневая файловая система read-only.
- check отклоняет неправильные host, database, user, port и mode до подключения.
  На сервере проверяет маркер БД, роль, PostgreSQL 18 и схему в транзакции
  SET TRANSACTION READ ONLY. Использует тот же серверный guard, что и D2, но
  отдельный runtime mode не даёт разрешения на миграции.
- Импортирует реальные модули приложения, проверяет Pillow, строит aiohttp
  application без слушающего сокета и проверяет маршруты/статические ресурсы.
  Ни polling, ни складские запросы, ни отправки, ни публикации миниатюр не запускаются.
- Старые тестовые worker и image-sync входят в проверку импорта, но их защитные
  ограничения не снимаются; это ещё не production worker. Реальные entrypoints
  и внешние секреты подключаются отдельными этапами после приёмки.

## Репетиция Windows

Ветка feature/deploy-d3a-app-image, существующий локальный D2 rehearsal.
Не генерировать новые пароли и не удалять том.

```powershell
python .\run_tests.py
$compose = @('--env-file','.env.production.rehearsal','-f','deploy/production/compose.yml','-f','deploy/production/compose.application.yml','-p','ecz_bot_rehearsal')
docker compose @compose config --quiet
docker compose @compose up -d --wait ecz-postgres
docker compose @compose build app-check
docker compose @compose run --rm -T --no-deps app-check check
docker compose @compose ps
```

Ожидается итог [APP CHECK] OK, схема 20261204_03, импорт модулей и проверка
14 ресурсов. В ps снова только здоровый postgres. Не применять up для
других сервисов, не использовать --remove-orphans, down -v или bootstrap повторно.
Если возникает ошибка — остановиться, прислать вывод без секретов.
Только после локального теста и реальной сборки допускается перенос принятой
версии образа/конфигурации на VPS. Не перезаписывать .env.production.server,
существующий том PostgreSQL или каталожный экспорт.

## Дальше

D3b: контролируемые точки входа runtime-сервисов и проверка конфигурации
нового бота, не включая пользовательские уведомления.
D4: публичный HTTPS-кабинет и проверка авторизации.
D5: безопасный старт остатков/фото и отсечение исторических событий.
