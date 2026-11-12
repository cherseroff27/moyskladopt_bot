"""Идемпотентное подключение моделей очереди к существующему Alembic-проекту.

Не заменяет файлы конфигурации и не подключается к PostgreSQL.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "app/models/__init__.py"
MODEL_FILE = ROOT / "app/models/stock_notification.py"
NEW_IMPORT = "from app.models.stock_notification import StockNotification"

if __name__ == "__main__":
    if not MODEL_FILE.is_file():
        raise RuntimeError("Не найден app/models/stock_notification.py. Распакуйте архив в корень проекта.")
    if not TARGET.is_file():
        raise RuntimeError(f"Не найден файл {TARGET}")
    code = TARGET.read_text(encoding="utf-8")
    if NEW_IMPORT in code:
        print("[SKIP] StockNotification уже импортирован")
    else:
        if "from app.models.stock_warehouse import" not in code:
            raise RuntimeError("Нет импорта складских моделей. Сначала завершите этап 3.")
        TARGET.write_text(code.rstrip() + "\n" + NEW_IMPORT + "\n", encoding="utf-8")
        print("[OK] StockNotification зарегистрирован для Alembic")

    ignore_file = ROOT / ".gitignore"
    text = ignore_file.read_text(encoding="utf-8") if ignore_file.exists() else ""
    if ".env.notifications" not in [line.strip() for line in text.splitlines()]:
        ignore_file.write_text(text.rstrip() + "\n.env.notifications\n", encoding="utf-8")
        print("[OK] .env.notifications исключён из Git")
    print("[OK] Теперь можно применить миграцию только к moyskladopt_bot_test_db")
