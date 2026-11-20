"""Пакетная генерация. Один чат и один запрос на товар; число вариантов из config.json.

Запуск:
    python stage5_batch.py            # весь пакет
    python stage5_batch.py --limit 5  # только первые 5 товаров (для отладки)
    python stage5_batch.py --dry-run  # только сопоставление, без генерации
"""
import argparse
import csv
import logging
import re
import sys
import os
import tempfile
from pathlib import Path

import pandas as pd

from logging_setup import setup_logging
from prompts import build_prompt
from storage import save_images, append_product_log
from catalog_match import load_products, read_catalog, index_photos, find_photo
from app_config import load_config,activate,resolve_path,bind_runtime_defaults,timing,DEFAULT_CONFIG_PATH
from completion_registry import CompletionRegistry,product_key
from batch_plan import make_plan
from runtime_control import check_stop,StopRequested,configure_stop,interruptible_sleep,RunLock
from gui_events import emit_event

log = logging.getLogger("stage5_batch")

# ---------- настройки ----------
PROFILES_DIR = "browser_profiles"
PROFILE_NAME = "chatgpt"

BASE_DIR = Path(__file__).resolve().parent
CATALOG_XLSX = BASE_DIR / "catalog.xlsx"
SOURCES_DIR = BASE_DIR / "data" / "sources"
REFS_DIR = BASE_DIR / "data" / "references"
OUTPUT_DIR = BASE_DIR / "output"

TEMPLATE = REFS_DIR / "template.png"
LOGO = REFS_DIR / "logo.jpg"

N_VARIANTS = 3
GENERATION_TIMEOUT = 1800       # 30 минут, раньше 15
RESPONSE_STALL_TIMEOUT = 180    # без изменений 3 минуты → обновление страницы
MAX_RESPONSE_REFRESHES = 2
CHAT_URL_TIMEOUT = 120
LAYOUT = "by_product"
ATTACH_ATTEMPTS = 3
UPLOAD_TIMEOUT = 60
SECTIONS = None
PAUSE_BEFORE_SEND = False   # True — только для ручной проверки первого товара

def load_target_products() -> pd.DataFrame:
    result = load_products(CATALOG_XLSX, sections=SECTIONS)
    log.info("Товаров в целевых подгруппах: %d", len(result))
    return result


# ---------- отчёт ----------
def write_report(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields=['id','name','group','status','photo','chat_url','saved','folder','error']
    fd,tmp=tempfile.mkstemp(dir=path.parent,suffix='.csv')
    try:
        with os.fdopen(fd,'w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore')
            writer.writeheader();writer.writerows(rows)
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)
    log.info('Отчёт: %s',path)


def configure_batch(config):
    global CATALOG_XLSX,SOURCES_DIR,OUTPUT_DIR,TEMPLATE,LOGO,PROFILES_DIR,PROFILE_NAME
    global N_VARIANTS,GENERATION_TIMEOUT,RESPONSE_STALL_TIMEOUT,MAX_RESPONSE_REFRESHES
    global CHAT_URL_TIMEOUT,ATTACH_ATTEMPTS,UPLOAD_TIMEOUT,PAUSE_BEFORE_SEND,SECTIONS
    activate(config)
    CATALOG_XLSX=resolve_path(config,'catalog');SOURCES_DIR=resolve_path(config,'sources')
    OUTPUT_DIR=resolve_path(config,'output');TEMPLATE=resolve_path(config,'template');LOGO=resolve_path(config,'logo')
    PROFILES_DIR=resolve_path(config,'profiles');PROFILE_NAME=config['paths']['profile_name']
    N_VARIANTS=config['generation']['variants'];SECTIONS=config['sections']
    GENERATION_TIMEOUT=timing('generation_timeout',1800);RESPONSE_STALL_TIMEOUT=timing('stall_timeout',180)
    MAX_RESPONSE_REFRESHES=timing('max_refreshes',2);CHAT_URL_TIMEOUT=timing('chat_url_timeout',120)
    ATTACH_ATTEMPTS=timing('upload_attempts',3);UPLOAD_TIMEOUT=timing('upload_timeout',60)
    PAUSE_BEFORE_SEND=config['generation']['pause_before_send']


# ---------- один товар ----------
def process_one(driver, product_name: str, photo: Path, used_chat_urls=()) -> dict:
    """Полный цикл для одного товара в текущем (новом) чате."""
    result = {"name": product_name, "status": "", "photo": str(photo),
              "chat_url": "", "saved": 0, "error": ""}
    from manual_script_control import ManualScriptControl
    from chatgpt_ui import (attach_files, verify_attachments, wait_send_ready,
                            type_prompt, click_send, mark_last_turn, wait_generation_done,
                            collect_images, fetch_image, last_response_text, dump_page,
                            wait_chat_url, assert_chat_identity,
                            ConversationLimitError, ResponseTimeoutError, ChatIdentityError,
                            SendNotConfirmedError)
    saved = []
    prompt = build_prompt(product_name, photo.name, TEMPLATE.name, LOGO.name, N_VARIANTS)
    append_product_log(OUTPUT_DIR, product_name, "ЗАПРОС", prompt)

    try:
        attach_files(driver, [photo, TEMPLATE, LOGO],
                     attempts=ATTACH_ATTEMPTS, upload_timeout=UPLOAD_TIMEOUT)
        type_prompt(driver, prompt)
        wait_send_ready(driver)
        if not verify_attachments(driver, 3):
            raise RuntimeError("Не все вложения загружены")

        if PAUSE_BEFORE_SEND:
            ManualScriptControl.wait_for_user_input("Проверьте черновик. y — отправить.")

        marker = mark_last_turn(driver)
        click_send(driver, prompt, expected_attachments=3)

        # URL появляется асинхронно после первой отправки в пустом чате.
        url, _ = wait_chat_url(driver, timeout=CHAT_URL_TIMEOUT, exclude_urls=used_chat_urls)
        result["chat_url"] = url

        completion_error, completion_status = "", ""
        try:
            wait_generation_done(driver, marker, expected_images=N_VARIANTS,
                                 timeout=GENERATION_TIMEOUT,
                                 appear_timeout=timing('appear_timeout',180),
                                 progress_every=timing('progress_every',15),
                                 settle_seconds=timing('settle_seconds',5),
                                 stall_timeout=RESPONSE_STALL_TIMEOUT,
                                 max_refreshes=MAX_RESPONSE_REFRESHES, chat_url=url)
            imgs = collect_images(driver, expected=N_VARIANTS,
                                  settle_timeout=timing('collect_settle',2),hard_timeout=timing('collect_timeout',600))
        except (ConversationLimitError, ResponseTimeoutError) as exc:
            # Сохраняем доступные картинки; неполный ответ не считается успехом.
            imgs = exc.images
            completion_error = str(exc)
            completion_status = 'conversation_limit' if isinstance(exc, ConversationLimitError) else 'timeout'
            log.error("%s; сохраняю %d доступных изображений. Дозапрос не отправляется.", completion_error, len(imgs))
            try:
                dump_page(driver, f"batch_{safe_tag(product_name)}_{completion_status}")
            except Exception:
                log.exception("Не удалось сохранить диагностику ограничения")
        assert_chat_identity(driver, url)
        append_product_log(OUTPUT_DIR, product_name, "ОТВЕТ", last_response_text(driver))

        log.info("В ответе картинок: %d (ожидалось %d)", len(imgs), N_VARIANTS)
        if len(imgs) < N_VARIANTS:
            dump_page(driver, f"batch_{safe_tag(product_name)}_short")

        # Только одна отправка на товар. Частичный результат отмечаем в отчёте.
        errors = [completion_error] if completion_error else []
        for idx, img in enumerate(imgs, 1):
            check_stop()
            try:
                saved.extend(save_images(OUTPUT_DIR, product_name,
                                         [fetch_image(driver, img)], LAYOUT, start_index=idx))
            except Exception as exc:
                log.exception("Не удалось сохранить вариант %d", idx)
                errors.append(f"v{idx}: {type(exc).__name__}: {exc}")
        result["error"] = "; ".join(errors)

        result["saved"] = len(saved)
        result["status"] = (completion_status if completion_error else
                            ("ok" if len(saved) >= N_VARIANTS and not errors else "short"))
    except Exception as e:
        log.exception("Ошибка на товаре '%s'", product_name)
        result["saved"] = len(saved)
        result["status"] = ("send_not_confirmed" if isinstance(e, SendNotConfirmedError) else
                            "chat_identity_error" if isinstance(e, ChatIdentityError) else "error")
        result["error"] = f"{type(e).__name__}: {e}"
        try:
            dump_page(driver, f"batch_{safe_tag(product_name)}_error")
        except Exception:
            pass
    return result


def safe_tag(name: str) -> str:
    return re.sub(r"[^0-9A-Za-zА-Яа-я_-]+", "_", name)[:40]


# ---------- main ----------
def check_browser_startup(fresh_profile=False):
    from browser_manager import BrowserManager
    bm=BrowserManager()
    try:
        log.info('Проверка браузера: %s', 'новый временный профиль; рабочий профиль не изменяется' if fresh_profile else 'рабочий профиль ChatGPT')
        driver=bm.initialize_webdriver(browser_profiles_dir=str(PROFILES_DIR),profile_name=PROFILE_NAME,use_profile_folder=not fresh_profile)
        if driver is None:raise RuntimeError(f'Проверка браузера не пройдена: {bm.last_error}')
        driver.execute_script('return document.readyState')
        log.info('Проверка браузера успешна: Chrome, DevTools и WebDriver работают. Запросы в ChatGPT не отправлялись.')
        return 0
    finally:bm.close_driver()


def run(config,args):
    configure_batch(config)
    log_file=setup_logging(log_dir=str(BASE_DIR/'logs'))
    emit_event('log_file',path=str(log_file))
    configure_stop(getattr(args,'stop_file',None))
    if getattr(args,'check_browser',False):return check_browser_startup(getattr(args,'fresh_profile',False))
    registry=CompletionRegistry(OUTPUT_DIR,config['generation']['completed_min_images'])
    # Сначала связываем старые имена и папки с UUID, затем заменяем каталог.
    if CATALOG_XLSX.is_file():
        registry.scan(read_catalog(CATALOG_XLSX));registry.save()
    synchronize=(getattr(args,'sync_only',False) or getattr(args,'sync_catalog',False)
                 or (config['moysklad']['sync_before_run'] and not args.dry_run))
    if getattr(args,'no_sync',False):synchronize=False
    if synchronize:
        from moysklad_catalog import resolve_token,sync_catalog
        token=resolve_token(BASE_DIR)
        sync_catalog(CATALOG_XLSX,token,config['moysklad'])
        registry.scan(read_catalog(CATALOG_XLSX));registry.save()
    elif not args.dry_run:log.info('Обновление API выключено: используется локальный каталог')
    products=load_target_products()
    report_rows,matched=make_plan(products,index_photos(SOURCES_DIR),registry,
                                 config['generation']['skip_completed'])
    registry.save()
    report_path=OUTPUT_DIR/'_batch_report.csv'
    write_report(report_rows,report_path)
    log.info('План: всего %d, уже готовы %d, в очереди %d, без фото %d',len(products),
             sum(r['status']=='already_generated' for r in report_rows),len(matched),
             sum(r['status']=='no_photo' for r in report_rows))
    if args.dry_run or getattr(args,'sync_only',False):return 0
    if not matched:
        log.info('Нет новых сопоставленных товаров для генерации');return 0
    limit=config['generation']['batch_limit']
    if limit:matched=matched[:limit]
    for required in (TEMPLATE,LOGO):
        if not required.is_file():raise FileNotFoundError(f'Не найден обязательный файл: {required}')
    from browser_manager import BrowserManager
    import chatgpt_ui
    bind_runtime_defaults(chatgpt_ui)
    bm=BrowserManager()
    driver=bm.initialize_webdriver(browser_profiles_dir=str(PROFILES_DIR),profile_name=PROFILE_NAME,use_profile_folder=True)
    if driver is None:raise RuntimeError(f'Драйвер не создан: {bm.last_error}')
    lookup={product_key(row):row for row in report_rows}
    seen_urls=set();processed=0;current=None
    try:
        for i,item in enumerate(matched,1):
            check_stop();current=lookup[product_key(item)]
            log.info('[%d/%d] %s',i,len(matched),item['name'])
            processed+=1
            if not chatgpt_ui.start_new_chat(driver):
                current.update(status='no_browser',error='Не подтверждён новый чат')
                write_report(report_rows,report_path);continue
            result=process_one(driver,item['name'],item['photo'],used_chat_urls=seen_urls)
            if result['chat_url']:
                if result['chat_url'] in seen_urls:
                    result.update(status='chat_identity_error',error='Повторный URL чата: пакет остановлен')
                else:seen_urls.add(result['chat_url'])
            current.update(result)
            record=registry.record_result(item,result);registry.save()
            current.update(folder=record['folder'],saved=record['saved'])
            write_report(report_rows,report_path)
            if result['status']=='chat_identity_error':
                log.error('Отдельный чат не подтверждён: пакет остановлен');return 2
            if result['status']=='send_not_confirmed':
                log.error('Отправка запроса не подтверждена: пакет остановлен. Проверьте чат перед повторным запуском.');return 2
            if i<len(matched):interruptible_sleep(timing('product_pause',0))
        log.info('Пакет завершён: обработано %d из %d товаров',processed,len(matched))
        return 0
    except (StopRequested,KeyboardInterrupt):
        if current is not None:current.update(status='stopped',error='Остановлено пользователем')
        log.info('Запуск остановлен пользователем');return 130
    finally:
        bm.close_driver()
        state=registry.scan(products);registry.save()
        for row in report_rows:
            record=state[product_key(row)]
            row.update(folder=record['folder'],saved=record['saved'])
        write_report(report_rows,report_path)


def main() -> int:
    ap=argparse.ArgumentParser(description='Пакетная генерация карточек ЕЦЗ')
    ap.add_argument('--config',type=Path,default=DEFAULT_CONFIG_PATH,help='Файл настроек JSON')
    ap.add_argument('--limit',type=int,default=None,help='Количество новых товаров; 0 — все')
    ap.add_argument('--variants',type=int,default=None,help='Число запрашиваемых изображений')
    ap.add_argument('--dry-run',action='store_true',help='Проверить локальный каталог, фото и output без браузера')
    ap.add_argument('--check-browser',action='store_true',help='Проверить Chrome/DevTools/WebDriver без API, товаров и генерации')
    ap.add_argument('--fresh-profile',action='store_true',help='Временный чистый профиль только для --check-browser')
    ap.add_argument('--sync-only',action='store_true',help='Обновить каталог из API и список готовых товаров')
    group=ap.add_mutually_exclusive_group()
    group.add_argument('--sync-catalog',action='store_true',help='Обновить из API даже при dry-run')
    group.add_argument('--no-sync',action='store_true',help='Явно использовать локальный каталог')
    ap.add_argument('--force',action='store_true',help='Разрешить повторную генерацию готовых позиций')
    ap.add_argument('--stop-file',type=Path,help=argparse.SUPPRESS)
    args=ap.parse_args()
    if args.sync_only and args.no_sync:ap.error('--sync-only несовместим с --no-sync')
    if args.fresh_profile and not args.check_browser:ap.error('--fresh-profile допускается только с --check-browser')
    try:
        config=load_config(args.config)
        if args.limit is not None:config['generation']['batch_limit']=args.limit
        if args.variants is not None:config['generation']['variants']=args.variants
        if args.force:config['generation']['skip_completed']=False
        from app_config import validate_config
        config=validate_config(config)
        with RunLock(BASE_DIR/'_run.lock'):
            return run(config,args)
    except (StopRequested,KeyboardInterrupt):
        log.info('Остановлено пользователем');return 130
    except Exception as exc:
        # Ошибки API не содержат токенов; окружение и заголовки не печатаются.
        log.error('%s: %s',type(exc).__name__,exc)
        return 1


if __name__=='__main__':
    raise SystemExit(main())
