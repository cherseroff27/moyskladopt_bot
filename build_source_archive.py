"""Собирает воспроизводимый ZIP исходников без секретов, БД, дампов и кэшей."""
import argparse
import hashlib
import json
from pathlib import Path
import zipfile

SOURCE_DIRS = frozenset({"app", "alembic", "tests", "README", "scripts", "deploy"})
EXCLUDED_DIRS = frozenset({
    ".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    "dist", "backups", "reports", "logs", "tmp", "temp", ".idea", ".vscode",
})
EXTENSIONS = frozenset({
    ".py", ".md", ".txt", ".mako", ".ini", ".toml", ".yaml", ".yml",
    ".html", ".js", ".cjs", ".css", ".cmd",
})
SPECIAL_FILES = frozenset({".gitignore", ".gitattributes", "Dockerfile", ".dockerignore"})


def source_files(root):
    root = Path(root).resolve()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if any(part in EXCLUDED_DIRS for part in relative.parts):
            continue
        if relative.parts[0] not in SOURCE_DIRS and len(relative.parts) != 1:
            continue
        name = relative.name
        if name.startswith(".env"):
            if not (len(relative.parts) == 1 and name.endswith(".example")):
                continue
        elif (path.suffix.lower() not in EXTENSIONS and name not in SPECIAL_FILES
              and relative.as_posix() != "scripts/inspect_schema.sql"):
            continue
        if path.is_symlink():
            raise ValueError("Ссылки на файлы не включаются в сборку: " + str(relative))
        if path.is_file():
            yield relative, path


def build_archive(root, output):
    files = [(str(rel).replace("\\", "/"), path.read_bytes()) for rel, path in source_files(root)]
    manifest = {
        "format": 1,
        "files": [{"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                  for name, data in files],
    }
    files.append(("SOURCE_MANIFEST.json", (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()))
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files:
            info = zipfile.ZipInfo(name, date_time=(2026, 12, 3, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("dist/moyskladopt_bot_stage1.zip"))
    args = parser.parse_args()
    manifest = build_archive(Path(__file__).resolve().parent, args.output)
    print(f"[BUILD] {args.output}; исходных файлов: {len(manifest['files'])}")


if __name__ == "__main__":
    main()
