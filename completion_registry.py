"""Сверка output с каталогом и история UUID, сохраняющая готовность при переименовании."""
import csv
import json
from datetime import datetime,timezone
from pathlib import Path

from app_config import atomic_json
from catalog_match import norm,PHOTO_EXTS
from storage import safe_name


def product_key(row):
    return 'uuid:'+row['id'] if row.get('id') else 'name:'+norm(row['name'])+'|'+row.get('group','')


def image_files(folder):
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in PHOTO_EXTS and p.stat().st_size>0) if folder.is_dir() else []


class CompletionRegistry:
    def __init__(self,output,min_images=1):
        self.output=Path(output)
        self.path=self.output/'_generation_state.json'
        self.minimum=min_images
        self.records={}
        if self.path.exists():
            try:
                value=json.loads(self.path.read_text(encoding='utf-8-sig'))
                if value.get('version')!=1 or not isinstance(value.get('products'),dict):raise ValueError('неверная структура')
                self.records=value['products']
            except (ValueError,AttributeError) as exc:
                raise ValueError(f'Повреждён реестр {self.path}; сохраните его копию и удалите для пересканирования output') from exc

    def scan(self,products):
        rows=products.to_dict('records') if hasattr(products,'to_dict') else list(products)
        keys={}
        for row in rows:
            for alias in (row['name'],safe_name(row['name'])):
                keys.setdefault(norm(alias),set()).add(product_key(row))
        folders={};counts={}
        if self.output.is_dir():
            for folder in self.output.iterdir():
                if folder.is_dir() and not folder.name.startswith('_'):
                    folders.setdefault(norm(folder.name),[]).append(folder)
                    counts[folder.name]=len(image_files(folder))
        claims={}
        for known_key,record in self.records.items():
            folder=record.get('folder','')
            if folder and counts.get(folder,0)>=self.minimum:claims.setdefault(folder,known_key)
        result={}
        for row in rows:
            key=product_key(row);old=self.records.get(key,{})
            aliases=list(dict.fromkeys([*old.get('aliases',[]),old.get('name',row['name']),row['name']]))
            selected=None;ambiguous=False
            old_folder=old.get('folder','')
            if old_folder and Path(old_folder).name==old_folder:
                candidate=self.output/old_folder
                if counts.get(candidate.name,0)>=self.minimum:selected=candidate
            if selected is None:
                candidates=[]
                for alias in aliases:
                    for candidate_key in {norm(alias),norm(safe_name(alias))}:
                        owners=keys.get(candidate_key,{key})
                        if owners!={key}:
                            ambiguous=True;continue
                        candidates.extend(folders.get(candidate_key,[]))
                for candidate in candidates:
                    if candidate.name in claims and claims[candidate.name]!=key:ambiguous=True
                candidates=list(dict.fromkeys(p for p in candidates if counts.get(p.name,0)>=self.minimum
                                               and claims.get(p.name,key)==key))
                if len(candidates)==1:selected=candidates[0]
                elif len(candidates)>1:ambiguous=True
            if selected is not None:claims[selected.name]=key
            record={**old,'id':row.get('id',''),'name':row['name'],'group':row.get('group',''),
                    'aliases':aliases,'folder':selected.name if selected else '',
                    'saved':counts.get(selected.name,0) if selected else 0,
                    'completed':selected is not None,'ambiguous':ambiguous and selected is None}
            if selected and not old.get('completed_at'):
                record['completed_at']=datetime.now(timezone.utc).isoformat()
            self.records[key]=record;result[key]=record
        return result

    def record_result(self,row,result):
        key=product_key(row)
        record=self.records.setdefault(key,{'aliases':[row['name']]})
        record.update(id=row.get('id',''),name=row['name'],group=row.get('group',''),
                      last_status=result['status'],chat_url=result.get('chat_url',''),error=result.get('error',''))
        folder=self.output/safe_name(row['name'])
        count=len(image_files(folder))
        record.update(folder=folder.name if count else '',saved=count,completed=count>=self.minimum)
        if record['completed']:record['completed_at']=datetime.now(timezone.utc).isoformat()
        return record

    def save(self):
        self.output.mkdir(parents=True,exist_ok=True)
        atomic_json(self.path,{'version':1,'products':self.records})
        path=self.output/'_completed_products.csv'
        # Excel-safe текст: не исполняем формулы из товарных имён.
        def safe(value):
            value=str(value)
            return "'"+value if value.startswith(('=','+','-','@')) else value
        with path.open('w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.writer(stream)
            writer.writerow(['UUID','Наименование','Группа','Папка','Файлов','Последний статус','Чат','Дата'])
            for record in sorted(self.records.values(),key=lambda r:r['name']):
                if record.get('completed'):
                    writer.writerow([safe(record.get(k,'')) for k in
                                     ('id','name','group','folder','saved','last_status','chat_url','completed_at')])
