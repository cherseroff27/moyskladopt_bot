"""Единая схема конфигурации. Только настройки; токен сюда не записывается."""
import copy
import json
import math
import os
import tempfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / 'config.json'
# ключ: подпись, значение по умолчанию, минимум, максимум, целое число
TIMING_FIELDS = {
    'generation_timeout': ('Генерация: общий таймаут, с',1800,1,86400,False),
    'appear_timeout': ('Появление первого ответа, с',180,1,3600,False),
    'collect_timeout': ('Сбор изображений: таймаут, с',600,1,86400,False),
    'stall_timeout': ('Без изменений до обновления страницы, с',180,1,86400,False),
    'max_refreshes': ('Обновлений при генерации',2,0,20,True),
    'collect_refreshes': ('Обновлений при сборе изображений',1,0,20,True),
    'settle_seconds': ('Стабильность завершённого ответа, с',5,0,600,False),
    'collect_settle': ('Стабильность при сборе, с',2,0,600,False),
    'response_poll': ('Интервал проверок ответа, с',2,0.05,60,False),
    'progress_every': ('Интервал записей о прогрессе, с',15,1,600,False),
    'appearance_refresh_after': ('Первое обновление без ответа, с',60,1,3600,False),
    'appearance_poll': ('Интервал поиска первого ответа, с',1,0.05,60,False),
    'chat_url_timeout': ('Ожидание нового адреса чата, с',120,1,3600,False),
    'url_stable': ('Стабильность нового адреса, с',2,0,60,False),
    'url_poll': ('Интервал проверок адреса/нового чата, с',0.5,0.05,60,False),
    'new_chat_timeout': ('Готовность нового пустого чата, с',30,1,600,False),
    'element_timeout': ('Поиск поля ввода при открытии, с',25,1,600,False),
    'element_poll': ('Интервал поиска элементов, с',1,0.05,30,False),
    'element_found_delay': ('Пауза после появления элемента, с',1,0,30,False),
    'element_retry_delay': ('Пауза повторного поиска элемента, с',0.5,0,30,False),
    'send_timeout': ('Готовность кнопки отправки, с',120,1,3600,False),
    'send_poll': ('Проверка кнопки отправки, с',1,0.05,30,False),
    'send_confirm_timeout': ('Подтверждение отправки сообщения, с',60,1,3600,False),
    'send_confirm_poll': ('Интервал подтверждения отправки, с',0.5,0.05,30,False),
    'upload_timeout': ('Загрузка вложений: таймаут, с',60,1,3600,False),
    'upload_attempts': ('Попыток загрузки вложений',3,1,20,True),
    'upload_poll': ('Проверка загрузки вложений, с',1,0.05,30,False),
    'upload_log_every': ('Журнал загрузки вложений, с',5,1,600,False),
    'upload_retry_delay': ('Базовая пауза повторной загрузки, с',5,0,60,False),
    'clear_attachment_delay': ('Пауза при удалении вложения, с',0.7,0,10,False),
    'clear_attachment_max': ('Максимум удалений вложений',30,1,1000,True),
    'online_timeout': ('Ожидание восстановления сети, с',300,1,86400,False),
    'online_poll': ('Проверка сети, с',3,0.05,60,False),
    'prompt_attempts': ('Попыток ввода запроса',3,1,20,True),
    'prompt_element_timeout': ('Поиск поля для ввода запроса, с',20,1,600,False),
    'prompt_verify_timeout': ('Проверка введённого текста, с',5,0.1,120,False),
    'prompt_poll': ('Интервал проверки введённого текста, с',0.2,0.05,10,False),
    'prompt_retry_delay': ('Пауза повторного ввода запроса, с',0.5,0,60,False),
    'download_timeout': ('Браузерное скачивание файла, с',60,1,3600,False),
    'download_attempts': ('Попыток скачивания файла',3,1,20,True),
    'download_retry_delay': ('Пауза повторного скачивания, с',1,0,60,False),
    'navigation_timeout': ('Загрузка страницы при обновлении, с',60,1,600,False),
    'driver_probe_timeout': ('Проверка версии ChromeDriver, с',5,0.1,120,False),
    'chrome_start_timeout': ('Готовность Chrome/DevTools при запуске, с',60,1,600,False),
    'chrome_start_poll': ('Проверка готовности Chrome при запуске, с',0.5,0.05,10,False),
    'chrome_start_log_every': ('Журнал ожидания запуска Chrome, с',5,1,60,False),
    'chrome_debug_timeout': ('HTTP-проверка DevTools Chrome, с',1,0.1,30,False),
    'driver_session_timeout': ('Создание сессии ChromeDriver, с',60,1,600,False),
    'profile_probe_timeout': ('Проверка занятости профиля Windows, с',5,0.1,60,False),
    'browser_close_timeout': ('Завершение собственного Chrome, с',5,0.1,60,False),
    'browser_embed_timeout': ('Встраивание окна Chrome: ожидание, с',30,1,300,False),
    'browser_embed_poll': ('Поиск окна Chrome для GUI, с',0.5,0.1,5,False),
    'product_pause': ('Пауза между товарами, с',0,0,3600,False),
    'api_timeout': ('МойСклад: таймаут HTTP, с',60,1,600,False),
    'api_attempts': ('МойСклад: попыток запроса',3,1,20,True),
    'api_retry_delay': ('МойСклад: базовая пауза повтора, с',2,0,60,False),
    'api_page_delay': ('МойСклад: пауза между страницами, с',0.3,0.05,60,False),
}
DEFAULTS = {
    'version':1,
    'generation': {'variants':3,'batch_limit':0,'skip_completed':True,'completed_min_images':1,
                   'pause_before_send':False},
    'paths': {'catalog':'catalog.xlsx','sources':'data/sources','output':'output',
              'template':'data/references/template.png','logo':'data/references/logo.jpg',
              'profiles':'browser_profiles','profile_name':'chatgpt'},
    'sections': ['НЕ РАБОЧИЕ ТОВАРЫ/Корм для животных/'+name
                 for name in ('FELIX','Green Holden','Гурме','Наполнители')],
    'moysklad': {'sync_before_run':True,'include_archived':True,'page_size':1000},
    'interface': {'embed_browser':True,'auto_scroll_log':True},
    'timings': {name:field[1] for name,field in TIMING_FIELDS.items()},
}
_ACTIVE = {}


def atomic_json(path, value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(prefix='.'+path.name, suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            json.dump(value,stream,ensure_ascii=False,indent=2,allow_nan=False)
            stream.flush();os.fsync(stream.fileno())
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def validate_config(raw):
    if not isinstance(raw,dict): raise ValueError('Конфигурация должна быть объектом JSON')
    config=copy.deepcopy(DEFAULTS)
    for name,value in raw.items():
        if name not in DEFAULTS: raise ValueError(f'Неизвестный параметр конфигурации: {name}')
        if isinstance(DEFAULTS[name],dict):
            if not isinstance(value,dict):raise ValueError(f'{name}: ожидается объект')
            unknown=set(value)-set(DEFAULTS[name])
            if unknown:raise ValueError(f'Неизвестные параметры {name}: {sorted(unknown)}')
            config[name].update(value)
        else:config[name]=value
    if config['version'] != 1:raise ValueError('Неподдерживаемая версия конфигурации')
    for name,(label,default,minimum,maximum,integer) in TIMING_FIELDS.items():
        value=config['timings'][name]
        if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value):
            raise ValueError(f'{label}: требуется конечное число')
        if not minimum <= value <= maximum or (integer and int(value)!=value):
            raise ValueError(f'{label}: допустимо {minimum}…{maximum}'+(' (целое)' if integer else ''))
        if integer:config['timings'][name]=int(value)
    for name,minimum,maximum in [('variants',1,100),('batch_limit',0,1000000),('completed_min_images',1,1000)]:
        value=config['generation'][name]
        if type(value) is not int or not minimum <= value <= maximum:raise ValueError(f'{name}: целое {minimum}…{maximum}')
    for section,name in [('generation','skip_completed'),('generation','pause_before_send'),
                         ('moysklad','sync_before_run'),('moysklad','include_archived'),
                         ('interface','embed_browser'),('interface','auto_scroll_log')]:
        if type(config[section][name]) is not bool:raise ValueError(f'{name}: требуется true/false')
    page=config['moysklad']['page_size']
    if type(page) is not int or not 1<=page<=1000:raise ValueError('МойСклад: размер страницы от 1 до 1000')
    sections=config['sections']
    if not isinstance(sections,list) or not sections or any(not isinstance(x,str) or not x.strip().strip('/')
        or any(not part.strip() for part in x.strip().strip('/').split('/')) for x in sections):
        raise ValueError('Укажите хотя бы один полный путь раздела')
    config['sections']=list(dict.fromkeys('/'.join(part.strip() for part in x.strip().strip('/').split('/')) for x in sections))
    for name,value in config['paths'].items():
        if not isinstance(value,str) or not value.strip():raise ValueError(f'Не заполнен путь/параметр {name}')
    profile=config['paths']['profile_name']
    if Path(profile).name != profile or profile in {'.','..'} or '/' in profile or '\\' in profile:
        raise ValueError('Имя профиля должно быть именем одной папки')
    if config['timings']['generation_timeout'] < config['timings']['settle_seconds']:
        raise ValueError('Таймаут генерации меньше окна стабильности')
    return config


def load_config(path=DEFAULT_CONFIG_PATH):
    path=Path(path)
    return validate_config(json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {})


def save_config(config,path=DEFAULT_CONFIG_PATH):
    atomic_json(path,validate_config(config))


def activate(config):
    global _ACTIVE
    _ACTIVE=validate_config(config)


def timing(name,fallback):
    return _ACTIVE.get('timings',{}).get(name,fallback)


def resolve_path(config,key,base=BASE_DIR):
    path=Path(config['paths'][key]).expanduser()
    return path if path.is_absolute() else Path(base)/path


def bind_runtime_defaults(module):
    """Связываем параметры функций с конфигурацией один раз перед запуском."""
    import inspect
    mapping={
        'wait_online':{'timeout':'online_timeout'},
        'clear_attachments':{'max_clicks':'clear_attachment_max'},
        'wait_attachments_ready':{'log_every':'upload_log_every'},
        'attach_files':{'attempts':'upload_attempts','upload_timeout':'upload_timeout'},
        'wait_send_ready':{'timeout':'send_timeout'},
        'type_prompt':{'attempts':'prompt_attempts'},
        '_wait_response_stable':{'progress_every':'progress_every','stall_timeout':'stall_timeout','max_refreshes':'max_refreshes'},
        'wait_generation_done':{'timeout':'generation_timeout','appear_timeout':'appear_timeout','progress_every':'progress_every',
                                'stall_timeout':'stall_timeout','max_refreshes':'max_refreshes','settle_seconds':'settle_seconds'},
        'collect_images':{'settle_timeout':'collect_settle','hard_timeout':'collect_timeout'},
        'fetch_image':{'attempts':'download_attempts'},
        'start_new_chat':{'timeout':'new_chat_timeout'},
        'wait_chat_url':{'timeout':'chat_url_timeout','stable_seconds':'url_stable'},
    }
    for fn_name,params in mapping.items():
        fn=getattr(module,fn_name,None)
        if fn is None:continue
        signature=inspect.signature(fn)
        defaults=[timing(params[p.name],p.default) if p.name in params else p.default
                  for p in signature.parameters.values()
                  if p.default is not inspect.Parameter.empty and p.kind in (p.POSITIONAL_ONLY,p.POSITIONAL_OR_KEYWORD)]
        fn.__defaults__=tuple(defaults)
