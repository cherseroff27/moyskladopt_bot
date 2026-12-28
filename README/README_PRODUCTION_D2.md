# D2. Изолированная production-БД ЕЦЗ

D1 принят: 758 тестов, 4911 товаров и состояний, 14 видов бизнеса, 20 назначений и 145 записей истории.
Рабочий бот: @ECZ_Phoenix_bot; DNS: ecz-admin.biznes-zakupki.ru → 48.102.10.40. Ни токен, ни URL МойСклад этому этапу не нужны.

## Архитектура и ограничения

- Compose `ecz_bot_production`: PostgreSQL 18, закрытая backend-сеть, собственный том, без публикации порта. Путь тома для PostgreSQL 18 — /var/lib/postgresql.
- Временный db-tool (profile tools) не запускается обычным up. Непривилегированный пользователь контейнера; read-only root filesystem. Не подключается к Phoenix frontend, Telegram, МойСклад, сервису миниатюр или интернету во время работы.
- PostgreSQL создаёт отдельные роли ecz_bootstrap (администрирование выделенного экземпляра) и ecz_db_owner (владелец только собственной БД, без superuser/create role/create DB). Отдельные случайные пароли. Не хранить их в Git или переписке. Не выводить полный docker compose config или docker inspect.
- Два режима: bootstrap (строго пустая схема) и verify (только чтение; проверка сохранённых данных после commit). Никаких drop/truncate, автозамены или восстановления старого полного дампа.
- Bootstrap проверяет SHA-256 исходных байтов, внутреннюю контрольную сумму и структуру D1. До изменений сверяет URL, текущую роль, имя и специальную метку БД, PostgreSQL 18. Атомарно выполняет Alembic на пустой схеме, сверяет справочник 14 видов бизнеса, импортирует четыре остальные разрешённые таблицы с исходными UUID, ID, версиями, датами, заметками. Проверяет все поля всех строк и пустоту всех остальных таблиц. Счётчик истории начинается с max(id)+1. При ошибке транзакция откатывается. Повторный bootstrap на заполненной БД отвергается.
- Существующие ограничения локальных команд не снимаются: исключение в миграциях действует только по явной capability внутри этого bootstrap и той же подключённой транзакции. Прямой вызов Alembic на production запрещён.
- Пока нет рабочих контейнеров bot/web/stock/images, Caddy/CNAME не меняем, рассылка невозможна. Production-запуск и расширение прав доступа — отдельные этапы.

## D2a. Репетиция на локальном Docker Desktop

Запуск из рабочего каталога на Windows, в ветке D2. Не заменяйте существующие настройки тестовой БД.

1. `python .\run_tests.py` (ожидается 778 тестов). Опционально и желательно `python .\run_migration_tests.py` для реальных локальных миграций. Прогон может занимать несколько минут; дождаться итогового OK.
2. Создать новый ignored env-файл (скрипт не перезаписывает существующий; при повторе использовать уже созданный):
   ```powershell
   python .\deploy\production\create-db-env.py .env.production.rehearsal
   $compose = @('--env-file','.env.production.rehearsal','-f','deploy/production/compose.yml','-p','ecz_bot_rehearsal')
   docker compose @compose config --quiet
   docker compose @compose build db-tool
   docker compose @compose up -d --wait ecz-postgres
   docker compose @compose ps
   ```
3. Проверить тот же экспорт D1. При необходимости остановить ручную разметку и сделать новый экспорт перед **реальным** переносом, затем заменить хеш осознанно. Для репетиции используем принятый снимок:
   ```powershell
   $catalog = Get-Item .\backups\catalog\catalog_20261228_050830_568726.json
   $hash = (Get-FileHash $catalog.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
   if ($hash -ne '11422faa21410d22a3d0504ac826b4068654ca15ec6f9cfc07a4ea39c074ccac') { throw 'Unexpected export hash' }
   ```
4. Передаём исходный файл через stdin без преобразования кодировки (PowerShell Get-Content | docker не применять):
   ```powershell
   $argsRun = @('compose') + $compose + @('run','--rm','-T','--no-deps','db-tool','bootstrap','--sha256',$hash)
   $p = Start-Process docker.exe -ArgumentList $argsRun -RedirectStandardInput $catalog.FullName -NoNewWindow -Wait -PassThru
   if ($p.ExitCode -ne 0) { throw "Bootstrap failed: $($p.ExitCode)" }
   $argsRun = @('compose') + $compose + @('run','--rm','-T','--no-deps','db-tool','verify','--sha256',$hash)
   $p = Start-Process docker.exe -ArgumentList $argsRun -RedirectStandardInput $catalog.FullName -NoNewWindow -Wait -PassThru
   if ($p.ExitCode -ne 0) { throw "Verification failed: $($p.ExitCode)" }
   ```
5. Оба режима должны вывести одинаковые 14/4911/4911/20/145, все клиентские таблицы пусты; ID истории — фактический max(id)+1. Дополнительная проверка: повторный bootstrap должен завершиться ненулевым кодом с сообщением о непустой схеме (без изменений). После проверки снова verify.
6. По окончании можно остановить только rehearsal-проект: `docker compose @compose down` (том сохраняется). Не использовать down -v и не очищать никакие чужие базы/тома автоматически.

При ошибке остановиться, прислать только обычный вывод команды, без credentials или JSON. Если не прошёл bootstrap, не выполнять verify как будто был успех. Подготовленный ранее код Docker/SQL необходимо проверить реальным прогоном: unit-тесты не заменяют его.

## D2b. VPS (только после успешной D2a и согласования)

Для чистого серверного развёртывания используем git archive принятого коммита, а не копирование всей рабочей папки с .env и runtime. Архив кода и проверенный JSON передаются через SSH/SCP в приватную staging-папку. На сервере новый каталог /opt/ecz-bot, отдельный Compose-проект (не используем -p ecz_bot_rehearsal), новые независимые пароли:
```bash
cd /opt/ecz-bot
umask 077
python3 deploy/production/create-db-env.py .env.production.server
docker compose --env-file .env.production.server -f deploy/production/compose.yml config --quiet
docker compose --env-file .env.production.server -f deploy/production/compose.yml build db-tool
docker compose --env-file .env.production.server -f deploy/production/compose.yml up -d --wait ecz-postgres
```
Затем bootstrap и verify с точным SHA256 и shell-перенаправлением stdin из приватного каталога на сервере. Пример команды (подставить фактический путь и контрольную сумму):
```bash
docker compose --env-file .env.production.server -f deploy/production/compose.yml run --rm -T --no-deps db-tool bootstrap --sha256 "$hash" < "$catalog"
docker compose --env-file .env.production.server -f deploy/production/compose.yml run --rm -T --no-deps db-tool verify --sha256 "$hash" < "$catalog"
```
С sudo, если так настроен Docker. Сверить состояние Phoenix Service и сервиса миниатюр до и после. Сохранить результат в отдельном бэкапе далее. Не запускать повторный импорт после начала работы пользователей.
