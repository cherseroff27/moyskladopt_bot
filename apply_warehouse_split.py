"""Однократное безопасное подключение моделей к Alembic без перезаписи файлов проекта."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "app/models/__init__.py"
MARKER = "from app.models.stock_subscription import StockSubscription"
INSERT = "from app.models.stock_warehouse import WarehouseStockItem, WarehouseStockEvent, WarehouseStockSyncState"

if __name__ == "__main__":
    if not TARGET.is_file():
        raise RuntimeError(f"Не найден {TARGET}")
    text = TARGET.read_text(encoding="utf-8")
    if INSERT in text:
        print("[SKIP] Модели складов уже подключены")
    else:
        if text.count(MARKER) != 1:
            raise RuntimeError("Не найден импорт StockSubscription. Сначала завершите установку этапа подписок.")
        TARGET.write_text(text.replace(MARKER, MARKER + "\n" + INSERT, 1), encoding="utf-8")
        print("[OK] Импорт моделей складов добавлен в app/models/__init__.py")
    ignore = ROOT / ".gitignore"
    existing = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
    if ".env.warehouses" not in [line.strip() for line in existing.splitlines()]:
        ignore.write_text(existing.rstrip("\n") + "\n.env.warehouses\n", encoding="utf-8")
        print("[OK] .env.warehouses добавлен в .gitignore")
    print("[OK] Примените миграцию 20261102_02 только к тестовой БД")
