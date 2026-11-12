"""Однократное безопасное подключение обработчика и модели к существующему проекту.

Не трогает секреты, другие обработчики и базу данных.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def add_after(path: Path, anchor: str, line: str):
    text = path.read_text(encoding="utf-8")
    if line in text:
        print(f"[SKIP] Уже добавлено: {path.relative_to(ROOT)}")
        return
    if text.count(anchor) != 1:
        raise RuntimeError(f"Не найден однозначный маркер в {path}: {anchor!r}. Внесите строку вручную.")
    new_text = text.replace(anchor, anchor + "\n" + line, 1)
    path.write_text(new_text, encoding="utf-8")
    print(f"[OK] Обновлён: {path.relative_to(ROOT)}")


def main():
    main_path = ROOT / "app/main.py"
    models_path = ROOT / "app/models/__init__.py"
    for path in (main_path, models_path):
        if not path.is_file():
            raise RuntimeError(f"Не найден файл {path}")
    if not (ROOT / "app/handlers/stock_subscriptions.py").is_file():
        raise RuntimeError("Сначала распакуйте новые файлы в корень проекта")

    add_after(
        main_path,
        "from app.handlers.registration import router as registration_router",
        "from app.handlers.stock_subscriptions import router as stock_subscriptions_router",
    )
    add_after(
        main_path,
        "    dp.include_router(registration_router)",
        "    dp.include_router(stock_subscriptions_router)",
    )
    add_after(
        models_path,
        "from app.models.stock import StockItem, StockEvent, StockSyncState",
        "from app.models.stock_subscription import StockSubscription",
    )
    print("[OK] Подключение готово. Теперь примените миграцию к ТЕСТОВОЙ БД.")


if __name__ == "__main__":
    main()
