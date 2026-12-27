"""C1.1: чтение истории закупок подтверждённого контрагента.

Примеры:
  python run_purchase_history_sync.py --client-id 172 --days 90
  python run_purchase_history_sync.py --client-id 172 --days 90 --apply
  python run_purchase_history_sync.py --client-id 172 --summary
"""
import argparse
import asyncio
import os
import sys

if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
    raise RuntimeError("Настройки БД загружены до выбора тестового окружения")
os.environ["DB_HOST"] = "localhost"
os.environ["DB_PORT"] = "55432"
os.environ["DB_NAME"] = "moyskladopt_bot_test_db"

from sqlalchemy import text
from app.models.purchase_history import PurchaseHistorySyncState
from app.db.database import async_session_factory, engine
from app.integrations.moysklad.client import close_moysklad_http_client
from app.integrations.moysklad.purchase_history import fetch_counterparty_documents, strict_uuid
from app.services.purchase_history_service import (
    period_bounds, prepare_history, require_verified_client,
    save_history_snapshot, summarize_client,
)


async def run(args) -> None:
    engine.echo = False
    url = engine.url
    if url.host not in ("localhost", "127.0.0.1", "::1") or url.port != 55432 or url.database != "moyskladopt_bot_test_db":
        raise RuntimeError("История разрешена только для локальной тестовой БД")
    try:
        async with engine.connect() as conn:
            db_name = await conn.scalar(text("SELECT current_database()"))
            lines_table = await conn.scalar(text("SELECT to_regclass('public.purchase_history_lines')"))
            state_table = await conn.scalar(text("SELECT to_regclass('public.purchase_history_sync_state')"))
            link_column = await conn.scalar(text(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'purchase_history_sync_state' "
                "AND column_name = 'counterparty_id')"
            ))
        if db_name != "moyskladopt_bot_test_db" or lines_table is None or state_table is None or not link_column:
            raise RuntimeError("Сначала проверьте схему: python run_schema_audit.py. Для обновления используйте run_schema_migrations.py с --apply и --backup.")
        async with async_session_factory() as session:
            client = await require_verified_client(session, args.client_id, for_update=args.summary)
            agent_id = client.moysklad_id
            print(f"[C1.1] Клиент #{args.client_id}: активен, привязка к МойСклад подтверждена")
            if args.summary:
                state = await session.get(PurchaseHistorySyncState, args.client_id)
                if state is not None:
                    if state.counterparty_id != strict_uuid(agent_id):
                        raise RuntimeError("Для текущей привязки нет подтверждённого снимка. Повторите импорт с --apply")
                    print(f"[C1.1] Загруженный период: {state.window_start} — {state.window_end_exclusive} (не включая конец)")
                    print(f"[C1.1] Отгрузок: {state.demand_count}; возвратов: {state.salesreturn_count}; "
                          f"товарных строк: {state.stored_lines}")
                rows = await summarize_client(session, args.client_id)
                if not rows:
                    print("[C1.1] Нет товарных строк за сохранённый период" if state else
                          "[C1.1] Историю ещё не загрузили. Для сохранения используйте --apply")
                for i, row in enumerate(rows, start=1):
                    print(f" {i}. {row.name or '(позиция не найдена в локальном каталоге)'}")
                    unit = row.unit or "ед. учёта (единица не подтверждена)"
                    print(f"    Отгрузок: {row.purchases_count}; "
                          f"отгружено: {row.purchased_quantity} {unit}; "
                          f"возвращено: {row.returned_quantity} {unit}; "
                          f"нетто: {row.net_quantity} {unit}; "
                          f"последняя отгрузка: {row.last_purchase or '—'}")
                    if not row.name:
                        print(f"    ID товара: {row.item_id} ({row.assortment_type})")
                return
        start, end = period_bounds(args.days)
        print(f"[C1.1] Период МСК: {start:%d.%m.%Y} — {(end.date()).strftime('%d.%m.%Y')} (не включая конечную дату)")
        print("[C1.1] МойСклад: только GET demand/salesreturn и positions; без изменений контрагентов")
        documents = await fetch_counterparty_documents(
            agent_id, start, end, max_documents_per_type=args.max_documents,
        )
        prepared = prepare_history(documents, agent_id, start, end)
        print(f"[C1.1] Проведённых отгрузок: {prepared.demand_count}; возвратов: {prepared.salesreturn_count}; "
              f"товарных строк: {len(prepared.lines)}; строк услуг пропущено: {prepared.skipped_service}")
        if not args.apply:
            print("[C1.1] ПРЕДПРОСМОТР: запись в БД не выполнялась. Для сохранения добавьте --apply")
            return
        async with async_session_factory() as session:
            async with session.begin():
                await save_history_snapshot(
                    session, client_id=args.client_id, counterparty_id=agent_id,
                    prepared=prepared, start=start, end=end,
                    allow_empty_replace=args.allow_empty_replace,
                )
        print("[C1.1] Снимок истории сохранён в тестовой БД атомарно. Уведомления не отправлялись.")
        print(f"[C1.1] Для просмотра: python run_purchase_history_sync.py --client-id {args.client_id} --summary")
    finally:
        await close_moysklad_http_client()
        await engine.dispose()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="C1.1: история закупок контрагента в тестовую PostgreSQL")
    p.add_argument("--client-id", required=True, type=int, help="Внутренний ID подтверждённого клиента, например 172")
    p.add_argument("--days", type=int, default=90, help="За 7–365 дней, по умолчанию 90")
    p.add_argument("--max-documents", type=int, default=500, help="Предел документов каждого типа; переполнение блокирует запись")
    p.add_argument("--apply", action="store_true", help="Сохранить снимок в тестовую PostgreSQL")
    p.add_argument("--allow-empty-replace", action="store_true",
                   help="С --apply заменить прежние строки пустым снимком после проверки в МойСклад")
    p.add_argument("--summary", action="store_true", help="Показать ранее сохранённую статистику; без вызова API")
    args = p.parse_args()
    if args.allow_empty_replace and (not args.apply or args.summary):
        p.error("--allow-empty-replace используется только с --apply")
    try:
        asyncio.run(run(args))
    except (ValueError, RuntimeError) as exc:
        p.exit(1, f"[C1.1] {exc}\n")
