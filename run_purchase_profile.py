"""C1.2: локальный предпросмотр профиля закупок из тестовой PostgreSQL."""
import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import text


async def run(client_id: int | None, limit: int, business_type: str | None = None) -> None:
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        raise RuntimeError("Настройки БД загружены до выбора тестового окружения")
    os.environ.update(DB_HOST="localhost", DB_PORT="55432", DB_NAME="moyskladopt_bot_test_db")
    from app.db.database import async_session_factory, engine

    engine.echo = False
    try:
        url = engine.url
        if url.host not in ("localhost", "127.0.0.1", "::1") or url.port != 55432 or url.database != "moyskladopt_bot_test_db":
            raise RuntimeError("Предпросмотр разрешён только для локальной тестовой БД")
        async with async_session_factory.begin() as session:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            if await session.scalar(text("SELECT current_database()")) != "moyskladopt_bot_test_db":
                raise RuntimeError("Сервер подтвердил другое имя базы")
            from app.services.purchase_profile_service import build_profile, load_catalog, load_purchase_profile
            from app.services.purchase_history_service import MSK

            if business_type is not None:
                from app.services.business_catalog import categories_for_business

                if not categories_for_business(business_type):
                    raise ValueError("Для указанного вида бизнеса пока нет правил подбора")
                catalog, stamps = await load_catalog(session)
                profile = build_profile(
                    today=datetime.now(MSK).date(), business_type=business_type, snapshot_status="preview",
                    snapshot_period=None, lines=[], catalog=catalog, warehouse_snapshots=stamps, limit=limit,
                )
            else:
                if not await session.scalar(text(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'purchase_history_sync_state' "
                    "AND column_name = 'counterparty_id')"
                )):
                    raise RuntimeError("Сначала проверьте схему: python run_schema_audit.py. Для обновления используйте run_schema_migrations.py с --apply и --backup.")
                profile = await load_purchase_profile(session, client_id, limit=limit)
        print_profile(client_id, profile, limit)
    finally:
        await engine.dispose()


def print_profile(client_id, profile, limit):
    from app.models.stock_warehouse import WAREHOUSE_NAMES
    from app.services.purchase_history_service import MSK
    from app.services.stock_subscription_service import display_quantity

    now = datetime.now(timezone.utc)
    title = f"Клиент #{client_id}" if client_id is not None else "Предпросмотр без клиента"
    print(f"[C1.2] {title} · {profile.business_type or 'Вид бизнеса не указан'}")
    print("[C1.2] Режим подбора — " + {
        "history": "по истории закупок", "mixed": "по истории и виду бизнеса", "business": "по виду бизнеса",
    }[profile.mode])
    if profile.snapshot_period:
        start, end = profile.snapshot_period
        print(f"[C1.2] Снимок МСК — {start:%d.%m.%Y}–{end - timedelta(days=1):%d.%m.%Y} включительно")
    elif client_id is not None:
        print("[C1.2] " + {
            "missing": "Историю ещё не загружали",
            "unlinked": "Клиент пока без привязки к МойСклад",
            "legacy": "Снимок C1.1 требует повторного импорта для подтверждения привязки",
            "changed": "Привязка изменилась. Импортируйте историю текущего контрагента",
        }[profile.snapshot_status])
    if client_id is not None:
        print("[C1.2] Покрытие истории — " + ", ".join(f"{w.covered} из {w.days} дн." for w in profile.coverage))
        print(f"[C1.2] Дней с отгрузками за 90 дн. — {profile.purchase_days_90}")
    if profile.categories and profile.mode != "history":
        print("[C1.2] Категории — " + ", ".join(profile.categories))
    print("\nПодборка товаров")
    for index, entry in enumerate(profile.recommendations, 1):
        print(f"{index}. {entry.product.name}")
        print(f"   {entry.reason}")
        for code, name in WAREHOUSE_NAMES.items():
            stamp = profile.warehouse_snapshots.get(code)
            stock = entry.product.stocks.get(code)
            if stock is None or stamp is None:
                print(f"   {name} — данных нет")
                continue
            stale = " (снимок устарел)" if not timedelta(0) <= now - stamp <= timedelta(minutes=30) else ""
            unit = entry.product.unit or "ед. учёта"
            print(f"   {name} — {display_quantity(max(stock, 0))} {unit}, "
                  f"{stamp.astimezone(MSK):%d.%m %H:%M} МСК{stale}")
    if not profile.recommendations:
        print("Подходящих товаров в снимках складов пока нет.")
    if profile.history:
        print("\nТовары из истории закупок")
        for index, item in enumerate(profile.history[:limit], 1):
            product = profile.catalog.get(item.item_id)
            name = product.name if product else f"{item.item_id} ({item.assortment_type})"
            unit = (product.unit if product else None) or "ед. учёта"
            print(f"{index}. {name}")
            for window in profile.coverage:
                if not window.covered:
                    continue
                stats = item.windows[window.days]
                gap = stats.median_gap_days
                print(f"   {window.days} дн. ({window.covered} дн. данных) — "
                      f"отгрузок {len(stats.documents)}, дней с отгрузками {len(stats.purchase_days)}, "
                      f"отгружено {display_quantity(stats.shipped)}, возвращено {display_quantity(stats.returned)}, "
                      f"нетто {display_quantity(stats.net)} {unit}" + (f", интервал {gap:g} дн." if gap is not None else ""))
            if item.last_purchase:
                print(f"   Последняя отгрузка — {item.last_purchase:%d.%m.%Y}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--client-id", type=int, help="Внутренний ID активного клиента")
    mode.add_argument("--business-type", help="Предпросмотр правил без клиента и истории")
    parser.add_argument("--limit", default=10, type=int, help="От 1 до 50 товаров в каждом разделе")
    args = parser.parse_args()
    if args.client_id is not None and args.client_id <= 0:
        parser.error("Укажите положительный ID клиента")
    if not 1 <= args.limit <= 50:
        parser.error("Укажите лимит от 1 до 50")
    try:
        asyncio.run(run(args.client_id, args.limit, args.business_type))
    except (ValueError, RuntimeError) as exc:
        print(f"[C1.2] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
