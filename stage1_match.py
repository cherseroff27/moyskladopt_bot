"""Предварительная проверка Excel и фотографий, без запуска браузера."""
from catalog_match import BASE_DIR, load_products, index_photos, norm
from app_config import load_config,resolve_path,DEFAULT_CONFIG_PATH
import argparse
from pathlib import Path
import pandas as pd


def main():
    parser=argparse.ArgumentParser(description='Сопоставление фото с выбранными разделами каталога')
    parser.add_argument('--config',type=Path,default=DEFAULT_CONFIG_PATH)
    config=load_config(parser.parse_args().config)
    products = load_products(resolve_path(config,'catalog'),sections=config['sections'])
    photos = index_photos(resolve_path(config,'sources'))
    rows = []
    for row in products.to_dict('records'):
        files = photos.get(norm(row['name']), [])
        rows.append({'Наименование': row['name'], 'Группа': row['group'],
                     'Статус': 'OK' if len(files) == 1 else ('НЕТ ФОТО' if not files else 'НЕСКОЛЬКО ФОТО'),
                     'Файлы': '; '.join(map(str, files))})
    report = pd.DataFrame(rows, columns=['Наименование', 'Группа', 'Статус', 'Файлы'])
    keys = set(products['name'].map(norm))
    orphans = pd.DataFrame([{'Файл': str(f)} for key, files in photos.items()
                            if key not in keys for f in files], columns=['Файл'])
    path = BASE_DIR / 'match_report.xlsx'
    with pd.ExcelWriter(path) as writer:
        report.to_excel(writer, sheet_name='Сопоставление', index=False)
        orphans.to_excel(writer, sheet_name='Фото без товара', index=False)
    print(f'Товаров: {len(products)}; отчёт: {path}')
    print(report['Статус'].value_counts().to_string())


if __name__ == '__main__':
    main()
