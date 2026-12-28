#!/usr/bin/env bash
# D7.1: retained logical backup and isolated restore rehearsal. Never restores to production.
set -euo pipefail
umask 077

sudo -v
d=(sudo docker)
source=ecz_bot_production-ecz-postgres-1
expected='ecz_bot_production|ecz-postgres|true'
actual=$("${d[@]}" inspect --format '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{.State.Running}}' "$source")
[[ "$actual" == "$expected" ]] || { echo "STOP: неверный контейнер PostgreSQL"; exit 1; }

identity=$("${d[@]}" exec "$source" sh -ec '
    export PGPASSWORD="$ECZ_DB_PASSWORD" PGOPTIONS="-c default_transaction_read_only=on"
    psql -h 127.0.0.1 -U ecz_db_owner -d ecz_bot_production_db -Atq -v ON_ERROR_STOP=1 -c "
      SELECT current_database() || chr(124) || current_user || chr(124)
      || coalesce(shobj_description(oid, '\''pg_database'\''), '\'''\'') || chr(124)
      || (current_setting('\''server_version_num'\'')::int/10000)::text
      FROM pg_database WHERE datname=current_database();"
')
[[ "$identity" == "ecz_bot_production_db|ecz_db_owner|ecz-bot-production-v1|18" ]] || {
    echo "STOP: role/database/marker/version mismatch"; exit 1;
}

base="$HOME/ecz-d7-backups"
mkdir -p -m 700 "$base"
[[ ! -L "$base" && -O "$base" ]] || { echo "STOP: небезопасный каталог резервных копий"; exit 1; }
chmod 700 "$base"
dir=$(mktemp -d "$base/d7-$(date -u +%Y%m%d_%H%M%S)-XXXXXXXX")
echo "Backup directory: $dir"
suffix=${dir##*-}
tmp="ecz_d7_restore_${suffix,,}"
volume="${tmp}_data"
made_container=0
made_volume=0

cleanup() {
    local rc=$?
    trap - EXIT
    if ((made_container)); then "${d[@]}" rm -f "$tmp" >> "$dir/cleanup.log" 2>&1 || rc=1; fi
    if ((made_volume)); then "${d[@]}" volume rm "$volume" >> "$dir/cleanup.log" 2>&1 || rc=1; fi
    if ((rc)); then echo "STOP: резервная копия/restore не приняты; частные логи: $dir"; fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Use the known live server role and the server's own PostgreSQL client. No secrets printed.
"${d[@]}" exec "$source" sh -ec '
    export PGPASSWORD="$ECZ_DB_PASSWORD" PGOPTIONS="-c default_transaction_read_only=on"
    exec pg_dump -h 127.0.0.1 -U ecz_db_owner -d ecz_bot_production_db \
      --format=custom --no-owner --no-acl
' > "$dir/database.dump.partial" 2>"$dir/dump.log"
test -s "$dir/database.dump.partial"
mv "$dir/database.dump.partial" "$dir/database.dump"
(cd "$dir" && sha256sum database.dump > SHA256SUMS && sha256sum -c SHA256SUMS)

# Refuse to reuse any previous container/volume. No production mounts, env files or network.
if "${d[@]}" container inspect "$tmp" >/dev/null 2>&1 || "${d[@]}" volume inspect "$volume" >/dev/null 2>&1; then
    echo "STOP: совпадение временного имени"; exit 1
fi
image=$("${d[@]}" inspect --format '{{.Image}}' "$source")
"${d[@]}" volume create --label ecz.d7.restore="$suffix" "$volume" >> "$dir/restore.log"
made_volume=1
"${d[@]}" create --name "$tmp" --network none --memory 768m --cpus 1 --shm-size 128m \
    --mount "type=volume,source=$volume,target=/var/lib/postgresql" \
    -e POSTGRES_USER=ecz_restore -e POSTGRES_DB=ecz_restore -e POSTGRES_HOST_AUTH_METHOD=trust \
    "$image" >> "$dir/restore.log"
made_container=1
"${d[@]}" start "$tmp" >> "$dir/restore.log"
ready=0
for attempt in $(seq 1 60); do
    if "${d[@]}" exec "$tmp" pg_isready -h 127.0.0.1 -U ecz_restore -d ecz_restore >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 2
done
[[ "$ready" == 1 ]] || { "${d[@]}" logs "$tmp" >> "$dir/restore.log" 2>&1; exit 1; }
"${d[@]}" exec -i "$tmp" pg_restore -U ecz_restore -d ecz_restore \
    --no-owner --no-acl --exit-on-error --single-transaction \
    < "$dir/database.dump" >> "$dir/restore.log" 2>&1
# Validate restored schema and nonempty catalog/stock in the isolated copy only.
"${d[@]}" exec "$tmp" psql -U ecz_restore -d ecz_restore -Atq -v ON_ERROR_STOP=1 \
    -c "SELECT version_num FROM public.alembic_version" > "$dir/revision.txt"
[[ "$(cat "$dir/revision.txt")" == "20261204_03" ]]
"${d[@]}" exec "$tmp" psql -U ecz_restore -d ecz_restore -Atq -v ON_ERROR_STOP=1 \
    -c "SELECT (SELECT count(*) FROM public.classification_products WHERE in_catalog AND is_working AND NOT archived),
               (SELECT count(*) FROM public.stock_items),
               (SELECT count(*) FROM public.stock_warehouse_items),
               (SELECT count(*) FROM public.clients),
               (SELECT count(*) FROM public.stock_notifications)" > "$dir/counts.txt"
IFS='|' read -r catalog stock warehouses clients notifications < "$dir/counts.txt"
for count in "$catalog" "$stock" "$warehouses" "$clients" "$notifications"; do [[ "$count" =~ ^[0-9]+$ ]]; done
((catalog > 0 && stock > 0 && warehouses > 0))
(cd "$dir" && sha256sum -c SHA256SUMS)
# Confirm cleanup before reporting success.
"${d[@]}" rm -f "$tmp" >> "$dir/cleanup.log" 2>&1
made_container=0
"${d[@]}" volume rm "$volume" >> "$dir/cleanup.log" 2>&1
made_volume=0
echo "RESTORE CHECK OK: каталог=$catalog, остатки=$stock, складские строки=$warehouses, клиенты=$clients, уведомления=$notifications"
echo "Backup retained: $dir/database.dump"
