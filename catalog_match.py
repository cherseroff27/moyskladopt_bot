"""Общие правила отбора каталога и сопоставления имён файлов Windows."""
from __future__ import annotations
import re
import unicodedata
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CATALOG_XLSX = BASE_DIR / 'catalog.xlsx'
SOURCES_DIR = BASE_DIR / 'data' / 'sources'
GROUP_PARTS = ('НЕ РАБОЧИЕ ТОВАРЫ', 'Корм для животных')
SUBPRODUCTS = ('FELIX', 'Green Holden', 'Гурме', 'Наполнители')
PHOTO_EXTS = {'.jpg', '.jpeg', '.png', '.webp'}
WIN_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def norm(text: str) -> str:
    # Символы именно удаляются: д/кошек == дкошек; остальные знаки сохраняются.
    text = unicodedata.normalize('NFC', str(text))
    text = WIN_FORBIDDEN.sub('', text).casefold().replace('ё', 'е')
    return re.sub(r'\s+', ' ', text).strip().rstrip('. ')


def read_catalog(path: Path = CATALOG_XLSX) -> pd.DataFrame:
    import pandas as pd
    df = pd.read_excel(path, sheet_name=0, dtype=str).fillna('')
    required = {'Группы', 'Наименование'}
    if not required.issubset(df.columns):
        raise ValueError(f"Ожидались колонки {sorted(required)}. Есть: {list(df.columns)}")
    rows=[]
    for record in df.to_dict('records'):
        name=str(record['Наименование']).strip()
        if name:
            rows.append({'name':name,'group':str(record['Группы']).strip(),
                         'id':str(record.get('UUID','')).strip(),'code':str(record.get('Код','')).strip()})
    out=pd.DataFrame(rows,columns=['name','group','id','code'])
    if out.empty:return out
    out['_key']=[('id:'+row['id']) if row['id'] else ('name:'+row['name']+'|'+row['group'])
                 for row in out.to_dict('records')]
    return out.drop_duplicates('_key').drop(columns='_key').reset_index(drop=True)


def load_products(path: Path = CATALOG_XLSX, sections=None) -> pd.DataFrame:
    frame=read_catalog(path)
    if sections is None:sections=['/'.join(GROUP_PARTS+(name,)) for name in SUBPRODUCTS]
    wanted=[tuple(p.strip() for p in value.strip('/').split('/')) for value in sections]
    def selected(group):
        parts=tuple(p.strip() for p in group.split('/'))
        return any(parts[:len(prefix)]==prefix for prefix in wanted)
    return frame[frame['group'].map(selected).astype(bool)].reset_index(drop=True)


def index_photos(directory: Path = SOURCES_DIR) -> dict[str, list[Path]]:
    index = {}
    for path in sorted(directory.rglob('*')):
        if path.is_file() and path.suffix.lower() in PHOTO_EXTS:
            index.setdefault(norm(path.stem), []).append(path)
    return index


def find_photo(name: str, index: dict[str, list[Path]]) -> Path | None:
    matches = index.get(norm(name), [])
    if len(matches) > 1:
        raise ValueError('Несколько фотографий с одинаковым ключом: ' + '; '.join(map(str, matches)))
    return matches[0] if matches else None
