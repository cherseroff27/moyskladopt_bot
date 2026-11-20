"""Только чтение API МоегоСклада и атомарная выгрузка актуального каталога."""
import gzip
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from urllib.error import HTTPError,URLError
from urllib.parse import urlencode,urlparse
from urllib.request import Request,build_opener,HTTPRedirectHandler

from app_config import timing
from runtime_control import check_stop,interruptible_sleep

log=logging.getLogger('moysklad_catalog')
API_ROOT='https://api.moysklad.ru/api/remap/1.2'
COLUMNS=['Группы','UUID','Наименование','Код','Артикул','Внешний код','Архивный','Изменено']

class CatalogSyncError(RuntimeError):pass
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def resolve_token(base, supplied=None):
    token=(supplied or os.environ.get('MOYSKLAD_TOKEN') or '').strip()
    if not token:
        path=Path(base)/'.env'
        if path.is_file():
            for line in path.read_text(encoding='utf-8-sig').splitlines():
                key,sep,value=line.strip().partition('=')
                if sep and key.strip()=='MOYSKLAD_TOKEN':
                    token=value.strip().strip('\"\'');break
    if token.lower().startswith('bearer '):token=token[7:].strip()
    if not token:raise CatalogSyncError('Не указан токен МоегоСклада. Введите его в окне или задайте MOYSKLAD_TOKEN в окружении/.env.')
    if '\r' in token or '\n' in token:raise CatalogSyncError('В токене обнаружен перенос строки')
    return token


class MoySkladClient:
    def __init__(self,token,opener=None):
        self.token=token
        self.opener=opener or build_opener(NoRedirect())

    @staticmethod
    def checked_url(url):
        parsed=urlparse(url)
        if parsed.scheme!='https' or parsed.netloc!='api.moysklad.ru' or parsed.path!='/api/remap/1.2/entity/product':
            raise CatalogSyncError('API вернул ссылку за пределами ожидаемого сервера/ресурса')
        return url

    def get(self,url):
        self.checked_url(url)
        attempts=int(timing('api_attempts',3))
        for attempt in range(attempts):
            check_stop()
            request=Request(url,headers={'Authorization':'Bearer '+self.token,
                'Accept':'application/json;charset=utf-8','Accept-Encoding':'gzip'},method='GET')
            retry_delay=timing('api_retry_delay',2)*(attempt+1)
            try:
                with self.opener.open(request,timeout=timing('api_timeout',60)) as response:
                    data=response.read()
                    if response.headers.get('Content-Encoding','').lower()=='gzip':data=gzip.decompress(data)
                    payload=json.loads(data.decode('utf-8-sig'))
                if not isinstance(payload,dict) or 'errors' in payload:raise CatalogSyncError('МойСклад вернул ошибку вместо списка товаров')
                return payload
            except HTTPError as exc:
                code=exc.code
                if code in {401,403}:
                    raise CatalogSyncError(f'МойСклад HTTP {code}: проверьте токен и право чтения товаров') from None
                if code!=429 and not 500<=code<600:
                    raise CatalogSyncError(f'МойСклад HTTP {code}: запрос каталога отклонён') from None
                try:retry_delay=max(retry_delay,float(exc.headers.get('Retry-After','0')))
                except (TypeError,ValueError):pass
                reason=f'HTTP {code}'
            except (URLError,OSError,TimeoutError):reason='сетевая ошибка или таймаут'
            except (ValueError,gzip.BadGzipFile):raise CatalogSyncError('API вернул некорректный JSON/сжатый ответ') from None
            if attempt+1==attempts:raise CatalogSyncError(f'Не удалось загрузить каталог: {reason}; попыток {attempts}')
            log.warning('МойСклад: %s; повтор %d/%d',reason,attempt+2,attempts)
            interruptible_sleep(min(60,retry_delay))

    def products(self,page_size=1000,include_archived=True):
        by_id={}
        for archived in ((False,True) if include_archived else (False,)):
            base=API_ROOT+'/entity/product'
            params={'limit':page_size,'offset':0,'filter':'archived='+str(archived).lower()}
            url=base+'?'+urlencode(params)
            visited=set();offset=0
            while url:
                check_stop()
                if url in visited:raise CatalogSyncError('Повторная ссылка страницы API: выгрузка остановлена')
                visited.add(url)
                payload=self.get(url)
                rows=payload.get('rows')
                if not isinstance(rows,list):raise CatalogSyncError('В ответе API нет массива rows')
                for row in rows:
                    if not isinstance(row,dict) or not row.get('id') or not isinstance(row.get('name'),str):
                        raise CatalogSyncError('API вернул товар без UUID/названия')
                    by_id[row['id']]=row
                offset+=len(rows)
                log.info('МойСклад: загружено %d товаров (страница %d, архив=%s)',len(by_id),len(visited),archived)
                meta=payload.get('meta',{})
                if not isinstance(meta,dict):raise CatalogSyncError('Некорректные метаданные страницы API')
                try:total=int(meta.get('size',offset))
                except (TypeError,ValueError):raise CatalogSyncError('Некорректный размер каталога в ответе API') from None
                if total>offset and not rows:raise CatalogSyncError('Каталог выгружен не полностью: прежний файл сохранён')
                next_url=meta.get('nextHref')
                if next_url:
                    if not rows:raise CatalogSyncError('Пустая страница API содержит nextHref')
                    url=self.checked_url(next_url)
                elif rows and offset<total:
                    params['offset']=offset;url=base+'?'+urlencode(params)
                else:url=None
                if url:interruptible_sleep(timing('api_page_delay',0.3))
        return list(by_id.values())


def export_catalog(path,products):
    import pandas as pd
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    rows=[{'Группы':str(p.get('pathName') or ''),'UUID':str(p['id']),
           'Наименование':p['name'],'Код':str(p.get('code') or ''),'Артикул':str(p.get('article') or ''),
           'Внешний код':str(p.get('externalCode') or ''),'Архивный':str(bool(p.get('archived'))).lower(),
           'Изменено':str(p.get('updated') or '')} for p in products]
    if not rows:raise CatalogSyncError('API вернул пустой каталог: прежний файл сохранён, автоматическая замена отменена')
    frame=pd.DataFrame(rows,columns=COLUMNS)
    fd,tmp=tempfile.mkstemp(dir=path.parent,suffix='.xlsx');os.close(fd)
    try:
        with pd.ExcelWriter(tmp,engine='openpyxl') as writer:
            frame.to_excel(writer,index=False,sheet_name='Каталог')
            ws=writer.sheets['Каталог'];ws.freeze_panes='A2';ws.auto_filter.ref=ws.dimensions
            for column,width in [('A',65),('B',38),('C',90),('D',18),('E',20),('F',30),('G',12),('H',25)]:
                ws.column_dimensions[column].width=width
            # Имена из каталога являются текстом, даже если начинаются с '='.
            for row in ws.iter_rows():
                for cell in row:
                    if isinstance(cell.value,str):cell.data_type='s'
        check_stop()
        if path.is_file():shutil.copy2(path,path.with_name(path.stem+'.previous'+path.suffix))
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)
    log.info('Актуальный каталог сохранён: %s; товаров %d',path,len(frame))
    return frame


def sync_catalog(path,token,options,opener=None):
    products=MoySkladClient(token,opener).products(options['page_size'],options['include_archived'])
    return export_catalog(path,products)
