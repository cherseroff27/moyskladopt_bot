"""Сохраняет посторонние тесты в проверенный ZIP и убирает из unittest discovery.

Нужно один раз после распаковки новой версии поверх старой. На чистой копии
ничего не меняет. Исходные файлы удаляются только после проверки копии.
"""
from datetime import datetime, timezone
import hashlib
from pathlib import Path
from uuid import uuid4
import zipfile

FOREIGN_FILES = (
    "tests/test_batch.py", "tests/test_browser_manager.py", "tests/test_browser_startup.py",
    "tests/test_gui_support.py", "tests/test_send.py", "tests/test_workflow.py",
    "tests/fixtures/prompt_editor.html",
)


def quarantine(root):
    root = Path(root).resolve()
    files = {name: (root / name).read_bytes() for name in FOREIGN_FILES if (root / name).is_file()}
    if not files:
        return None
    folder = root / "backups"
    folder.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = folder / f"image_generation_tests_{stamp}_{uuid4().hex[:8]}.zip"
    with zipfile.ZipFile(output, "x", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    with zipfile.ZipFile(output) as archive:
        for name, data in files.items():
            if hashlib.sha256(archive.read(name)).digest() != hashlib.sha256(data).digest():
                raise RuntimeError("Не подтверждена сохранность теста; исходные файлы оставлены")
    for name, data in files.items():
        if (root / name).read_bytes() != data:
            raise RuntimeError("Тест изменился во время копирования; исходные файлы оставлены")
    for name in files:
        (root / name).unlink()
    return output


if __name__ == "__main__":
    output = quarantine(Path(__file__).resolve().parent)
    print(f"[TESTS] Точная копия посторонних тестов: {output}" if output else "[TESTS] Посторонних тестов нет")
