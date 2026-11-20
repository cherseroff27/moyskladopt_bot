"""Сохранение результатов: output/<товар>/v1.png ... или output/v1/<товар>.png."""
import logging
import re
from datetime import datetime
from pathlib import Path

log = logging.getLogger("storage")

FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


def safe_name(name: str, max_len: int = 100) -> str:
    """Имя для папки/файла: без запрещённых в Windows символов, с ограничением длины."""
    s = FORBIDDEN.sub("", str(name))
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    return s[:max_len].rstrip(". ") or "unnamed"


def save_images(root: Path, product_name: str, images, layout: str = "by_product",
                start_index: int = 1) -> list[Path]:
    """images — список (bytes, mime). Нумерация вариантов идёт с start_index.

    by_product: root/<товар>/v1.png, v2.png, v3.png
    by_variant: root/v1/<товар>.png, root/v2/<товар>.png, ...
    """
    name = safe_name(product_name)
    saved = []
    for offset, (data, mime) in enumerate(images):
        idx = start_index + offset
        ext = EXT.get(mime, ".png")
        if layout == "by_product":
            path = Path(root) / name / f"v{idx}{ext}"
        elif layout == "by_variant":
            path = Path(root) / f"v{idx}" / f"{name}{ext}"
        else:
            raise ValueError(f"Неизвестная схема папок: {layout}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        log.info("Сохранён файл: %s (%.0f КБ)", path, len(data) / 1024)
        saved.append(path)
    return saved


def append_product_log(root: Path, product_name: str, title: str, text: str) -> Path:
    """Запрос и ответ ассистента — в root/_logs/<товар>.txt (чтобы проверять расшифровку названий)."""
    path = Path(root) / "_logs" / f"{safe_name(product_name)}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S} | {title} =====\n{text}\n")
    log.debug("Запись в журнал товара: %s [%s]", path, title)
    return path
