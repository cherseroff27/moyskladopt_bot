"""Регрессии: конфигурация, UUID/папки, API и запуск без браузера."""
import copy
import csv
import gzip
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import pandas as pd
from openpyxl import load_workbook
import app_config as cfg
import moysklad_catalog as api
import runtime_control as control
import stage5_batch as batch
from batch_plan import make_plan
from catalog_match import index_photos, load_products, read_catalog
from completion_registry import CompletionRegistry, product_key
from storage import safe_name


def product(name='Корм д/кошек*16', uid='u1', group='Раздел/Корм'):
    return dict(name=name, id=uid, group=group, code='001')


def put_image(root, name, count=1):
    folder=Path(root)/name;folder.mkdir(parents=True,exist_ok=True)
    for i in range(count):(folder/f'v{i+1}.png').write_bytes(b'nonempty image')
    return folder


class ConfigTests(unittest.TestCase):
    def tearDown(self):cfg.activate(cfg.DEFAULTS)

    def test_persistence_merges_defaults_and_keeps_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'config.json'
            value=cfg.validate_config({'generation':{'variants':5},'sections':[' Раздел / Корм/ ']})
            value['timings']['generation_timeout']=2400
            cfg.save_config(value,path)
            restored=cfg.load_config(path)
            self.assertEqual(restored,value)
            self.assertEqual(restored['sections'],['Раздел/Корм'])
            self.assertEqual(restored['timings']['upload_attempts'],3)
            self.assertNotIn('token',path.read_text())
            self.assertEqual(list(Path(tmp).iterdir()),[path])

    def test_invalid_values_do_not_replace_existing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'config.json';cfg.save_config(cfg.DEFAULTS,path);original=path.read_bytes()
            bad_values=[{'generation':{'variants':0}}, {'generation':{'skip_completed':'yes'}},
                        {'timings':{'api_timeout':float('nan')}}, {'timings':{'api_attempts':2.5}},
                        {'sections':['   ']}, {'sections':['A//B']}, {'moysklad':{'page_size':1001}},
                        {'token':'secret'}, {'paths':{'profile_name':'../other'}}]
            for bad in bad_values:
                with self.subTest(bad=bad),self.assertRaises(ValueError):cfg.save_config(bad,path)
                self.assertEqual(path.read_bytes(),original)

    def test_runtime_defaults_and_batch_paths_use_saved_settings(self):
        def attach_files(driver,files,attempts=3,upload_timeout=60):return attempts,upload_timeout
        def collect_images(driver,expected=3,settle_timeout=2,hard_timeout=600):return settle_timeout,hard_timeout
        module=types.SimpleNamespace(attach_files=attach_files,collect_images=collect_images)
        config=cfg.validate_config({'timings':{'upload_attempts':6,'upload_timeout':90,'collect_timeout':777},
                                    'generation':{'variants':7},'paths':{'output':'results'}})
        cfg.activate(config);cfg.bind_runtime_defaults(module)
        self.assertEqual(module.attach_files(None,[]),(6,90))
        self.assertEqual(module.collect_images(None),(2,777))
        batch.configure_batch(config)
        self.assertEqual(batch.N_VARIANTS,7)
        self.assertEqual(batch.OUTPUT_DIR,cfg.BASE_DIR/'results')
        batch.configure_batch(cfg.DEFAULTS)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.output=Path(self.temp.name)
        self.registry=CompletionRegistry(self.output)
    def tearDown(self):self.temp.cleanup()

    def state(self, rows):return self.registry.scan(rows)

    def test_windows_names_empty_folders_and_minimum(self):
        rows=[product(),product('Пустая папка','u2'),product('Нулевой файл','u3')]
        put_image(self.output,safe_name(rows[0]['name']))
        (self.output/'Пустая папка').mkdir()
        (self.output/'Нулевой файл').mkdir();(self.output/'Нулевой файл'/'v1.png').touch()
        state=self.state(rows)
        self.assertTrue(state['uuid:u1']['completed'])
        self.assertFalse(state['uuid:u2']['completed'])
        self.assertFalse(state['uuid:u3']['completed'])
        self.registry.minimum=3
        self.assertFalse(self.state(rows)['uuid:u1']['completed'])
        put_image(self.output,safe_name(rows[0]['name']),3)
        self.assertTrue(self.state(rows)['uuid:u1']['completed'])

    def test_uuid_rename_survives_reload_and_old_folder(self):
        old=product();folder=put_image(self.output,safe_name(old['name']),3)
        self.state([old]);self.registry.save()
        self.registry=CompletionRegistry(self.output)
        new=product('Новое название с индейкой')
        record=self.state([new])['uuid:u1']
        self.assertTrue(record['completed']);self.assertEqual(record['folder'],folder.name)
        self.assertIn(old['name'],record['aliases']);self.assertEqual(record['name'],new['name'])
        self.registry.save()
        with (self.output/'_completed_products.csv').open(encoding='utf-8-sig') as stream:
            self.assertIn(new['name'],stream.read())

    def test_existing_full_and_legacy_truncated_folders(self):
        name='Очень длинное наименование '+('корм для кошек '*6)
        row=product(name)
        for folder_name in [name,safe_name(name)]:
            folder=put_image(self.output,folder_name)
            self.registry=CompletionRegistry(self.output)
            self.assertTrue(self.state([row])['uuid:u1']['completed'])
            for file in folder.iterdir():file.unlink()
            folder.rmdir()

    def test_ambiguous_normalized_names_are_not_claimed(self):
        rows=[product('Корм/мясо','u1'),product('Корммясо','u2')]
        put_image(self.output,'Корммясо')
        records=self.state(rows)
        self.assertTrue(all(not r['completed'] and r['ambiguous'] for r in records.values()))

    def test_old_folder_not_reassigned_to_new_uuid_after_rename(self):
        old=product('Корм');put_image(self.output,'Корм');self.state([old])
        new=product('Название изменено');other=product('Корм','u2')
        records=self.state([other,new])
        self.assertTrue(records['uuid:u1']['completed'])
        self.assertFalse(records['uuid:u2']['completed'])
        self.assertTrue(records['uuid:u2']['ambiguous'])

    def test_deleted_images_clear_completion_on_next_scan(self):
        row=product();folder=put_image(self.output,safe_name(row['name']))
        self.state([row]);self.registry.save()
        (folder/'v1.png').unlink()
        self.assertFalse(self.state([row])['uuid:u1']['completed'])
        self.registry.save()
        self.assertEqual(len((self.output/'_completed_products.csv').read_text(encoding='utf-8-sig').splitlines()),1)

    def test_corrupt_registry_is_not_silently_overwritten(self):
        path=self.output/'_generation_state.json';path.write_text('{broken')
        with self.assertRaisesRegex(ValueError,'Повреждён реестр'):CompletionRegistry(self.output)
        self.assertEqual(path.read_text(),'{broken')

    def test_plan_skips_completed_before_looking_for_photo_and_force_works(self):
        row=product();put_image(self.output,safe_name(row['name']))
        frame=pd.DataFrame([row])
        rows,queue=make_plan(frame,{},self.registry)
        self.assertEqual(rows[0]['status'],'already_generated');self.assertEqual(queue,[])
        rows,queue=make_plan(frame,{},self.registry,False)
        self.assertEqual(rows[0]['status'],'no_photo')
        source=Path('source.webp')
        from catalog_match import norm
        rows,queue=make_plan(frame,{norm(row['name']):[source]},self.registry,False)
        self.assertEqual(rows[0]['status'],'ready');self.assertEqual(queue[0]['photo'],source)


class Response(io.BytesIO):
    def __init__(self,payload,compressed=False):
        data=json.dumps(payload,ensure_ascii=False).encode()
        super().__init__(gzip.compress(data) if compressed else data)
        self.headers={'Content-Encoding':'gzip'} if compressed else {}


class ApiTests(unittest.TestCase):
    def setUp(self):cfg.activate(cfg.DEFAULTS);control.configure_stop()
    def tearDown(self):cfg.activate(cfg.DEFAULTS);control.configure_stop()

    def test_token_local_sources_and_header_validation(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{},clear=True):
            (Path(tmp)/'.env').write_text('# local\nMOYSKLAD_TOKEN="local-token"\n')
            self.assertEqual(api.resolve_token(tmp),'local-token')
            with patch.dict(os.environ,{'MOYSKLAD_TOKEN':'env-token'}):self.assertEqual(api.resolve_token(tmp),'env-token')
            self.assertEqual(api.resolve_token(tmp,'Bearer supplied'),'supplied')
            with self.assertRaises(api.CatalogSyncError):api.resolve_token(tmp,'bad\nheader')

    def test_pagination_active_archived_and_gzip_authentication(self):
        next_url=api.API_ROOT+'/entity/product?limit=1&offset=1&filter=archived%3Dfalse'
        opener=MagicMock()
        opener.open.side_effect=[Response({'rows':[dict(id='a',name='A')],'meta':{'nextHref':next_url}},True),
                                 Response({'rows':[dict(id='b',name='B')],'meta':{}}),
                                 Response({'rows':[dict(id='c',name='C',archived=True)],'meta':{}})]
        with patch.object(api,'interruptible_sleep'):
            rows=api.MoySkladClient('secret',opener).products(page_size=1)
        self.assertEqual([r['id'] for r in rows],['a','b','c'])
        calls=opener.open.call_args_list
        self.assertEqual(calls[0].args[0].get_header('Authorization'),'Bearer secret')
        self.assertEqual(calls[0].args[0].get_method(),'GET')
        self.assertEqual(calls[1].args[0].full_url,next_url)
        self.assertEqual(parse_qs(urlparse(calls[2].args[0].full_url).query)['filter'],['archived=true'])

    def test_offset_fallback_and_active_only(self):
        opener=MagicMock()
        opener.open.side_effect=[Response({'rows':[dict(id='a',name='A')],'meta':{'size':2}}),
                                 Response({'rows':[dict(id='b',name='B')],'meta':{'size':2}})]
        with patch.object(api,'interruptible_sleep'):
            rows=api.MoySkladClient('secret',opener).products(1,False)
        self.assertEqual(len(rows),2)
        self.assertEqual(parse_qs(urlparse(opener.open.call_args.args[0].full_url).query)['offset'],['1'])
        self.assertEqual(opener.open.call_count,2)

    def test_untrusted_pagination_and_repeated_link_are_rejected(self):
        for url in ['https://evil.example/product','http://api.moysklad.ru/api/remap/1.2/entity/product',
                    api.API_ROOT+'/entity/productfolder',api.API_ROOT+'/entity/product/secret']:
            with self.subTest(url=url),self.assertRaises(api.CatalogSyncError):api.MoySkladClient.checked_url(url)
        initial=api.API_ROOT+'/entity/product?limit=1&offset=0&filter=archived%3Dfalse'
        opener=MagicMock();opener.open.return_value=Response({'rows':[dict(id='a',name='A')],'meta':{'nextHref':initial}})
        with patch.object(api,'interruptible_sleep'),self.assertRaisesRegex(api.CatalogSyncError,'Повторная ссылка'):
            api.MoySkladClient('secret',opener).products(1,False)

    def test_429_retries_but_bad_credentials_do_not_retry(self):
        url=api.API_ROOT+'/entity/product'
        opener=MagicMock();opener.open.side_effect=[HTTPError(url,429,'limited',{'Retry-After':'8'},None),Response({'rows':[]})]
        with patch.object(api,'interruptible_sleep') as pause:
            self.assertEqual(api.MoySkladClient('secret',opener).get(url),{'rows':[]})
        pause.assert_called_once_with(8)
        opener=MagicMock();opener.open.side_effect=HTTPError(url,401,'secret',{},None)
        with self.assertRaises(api.CatalogSyncError) as error:api.MoySkladClient('secret',opener).get(url)
        self.assertNotIn('secret',str(error.exception));self.assertEqual(opener.open.call_count,1)

    def test_export_preserves_previous_and_excel_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'catalog.xlsx';original=b'old catalog';path.write_bytes(original)
            api.export_catalog(path,[dict(id='uuid',name='=2+2',pathName='Родитель/Корм',code='001')])
            self.assertEqual(path.with_name('catalog.previous.xlsx').read_bytes(),original)
            wb=load_workbook(path);ws=wb.active
            self.assertEqual(ws['C2'].value,'=2+2');self.assertEqual(ws['C2'].data_type,'s')
            self.assertEqual(ws['D2'].value,'001');wb.close()
            loaded=read_catalog(path)
            self.assertEqual(loaded.iloc[0]['id'],'uuid');self.assertEqual(loaded.iloc[0]['group'],'Родитель/Корм')

    def test_failed_or_empty_sync_does_not_replace_workbook(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'catalog.xlsx';path.write_bytes(b'old')
            with self.assertRaises(api.CatalogSyncError):api.export_catalog(path,[])
            self.assertEqual(path.read_bytes(),b'old')
            with patch.object(api.MoySkladClient,'products',side_effect=api.CatalogSyncError('network')):
                with self.assertRaises(api.CatalogSyncError):api.sync_catalog(path,'token',cfg.DEFAULTS['moysklad'])
            self.assertEqual(path.read_bytes(),b'old')
            self.assertFalse(path.with_name('catalog.previous.xlsx').exists())

    def test_incomplete_page_cannot_be_exported_as_full_catalog(self):
        opener=MagicMock()
        opener.open.side_effect=[Response({'rows':[dict(id='a',name='A')],'meta':{'size':2}}),
                                 Response({'rows':[],'meta':{'size':2}})]
        with patch.object(api,'interruptible_sleep'),self.assertRaisesRegex(api.CatalogSyncError,'не полностью'):
            api.MoySkladClient('secret',opener).products(1,False)


class WorkflowTests(unittest.TestCase):
    def tearDown(self):control.configure_stop();batch.configure_batch(cfg.DEFAULTS)

    def test_check_browser_does_not_read_catalog_or_call_api(self):
        browser=types.ModuleType('browser_manager');browser.BrowserManager=MagicMock()
        args=types.SimpleNamespace(check_browser=True,stop_file=None)
        with patch.dict(sys.modules,{'browser_manager':browser}),patch.object(batch,'setup_logging'), \
             patch.object(batch,'read_catalog') as read,patch.object(api,'sync_catalog') as sync:
            self.assertEqual(batch.run(cfg.DEFAULTS,args),0)
            read.assert_not_called();sync.assert_not_called()
        browser.BrowserManager.return_value.close_driver.assert_called_once()

    def test_fresh_browser_check_uses_temporary_profile_and_no_api(self):
        browser=types.ModuleType('browser_manager');browser.BrowserManager=MagicMock()
        args=types.SimpleNamespace(check_browser=True,fresh_profile=True,stop_file=None)
        with patch.dict(sys.modules,{'browser_manager':browser}),patch.object(batch,'setup_logging'), \
             patch.object(batch,'read_catalog') as read,patch.object(api,'sync_catalog') as sync:
            self.assertEqual(batch.run(cfg.DEFAULTS,args),0)
            read.assert_not_called();sync.assert_not_called()
        self.assertFalse(browser.BrowserManager.return_value.initialize_webdriver.call_args.kwargs['use_profile_folder'])
        browser.BrowserManager.return_value.close_driver.assert_called_once()

    def test_fresh_profile_cannot_be_used_for_normal_generation(self):
        with patch.object(sys,'argv',['stage5_batch.py','--fresh-profile']),patch.object(sys,'stderr',io.StringIO()), \
             patch.object(batch,'run') as run:
            with self.assertRaises(SystemExit) as error:batch.main()
        self.assertEqual(error.exception.code,2);run.assert_not_called()

    def test_scan_before_sync_tracks_uuid_rename_without_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);output=root/'output';sources=root/'sources';sources.mkdir()
            old=product('Старый/корм');put_image(output,safe_name(old['name']),3)
            path=root/'catalog.xlsx'
            api.export_catalog(path,[dict(id=old['id'],name=old['name'],pathName=old['group'])])
            new=product('Актуальное название')
            config=cfg.validate_config({'paths':{'catalog':str(path),'output':str(output),'sources':str(sources)},'sections':['Раздел']})
            args=types.SimpleNamespace(dry_run=True,sync_only=False,sync_catalog=True,no_sync=False,stop_file=None)
            def synchronize(path,token,options):return api.export_catalog(path,[dict(id=new['id'],name=new['name'],pathName=new['group'])])
            with patch.object(api,'resolve_token',return_value='secret'),patch.object(api,'sync_catalog',side_effect=synchronize),patch.object(batch,'setup_logging'):
                self.assertEqual(batch.run(config,args),0)
            state=json.loads((output/'_generation_state.json').read_text())['products']['uuid:u1']
            self.assertEqual(state['name'],new['name']);self.assertTrue(state['completed'])
            with (output/'_batch_report.csv').open(encoding='utf-8-sig',newline='') as stream:rows=list(csv.DictReader(stream))
            self.assertEqual(rows[0]['status'],'already_generated');self.assertEqual(rows[0]['saved'],'3')

    def test_api_failure_prevents_generation_and_keeps_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);path=root/'catalog.xlsx'
            api.export_catalog(path,[dict(id='u',name='Корм',pathName='Раздел')]);original=path.read_bytes()
            config=cfg.validate_config({'paths':{'catalog':str(path),'output':str(root/'output')},'sections':['Раздел']})
            args=types.SimpleNamespace(dry_run=False,sync_only=False,sync_catalog=False,no_sync=False,stop_file=None)
            with patch.object(api,'resolve_token',return_value='secret'),patch.object(api,'sync_catalog',side_effect=api.CatalogSyncError('network')),patch.object(batch,'setup_logging'),patch.object(batch,'process_one') as process:
                with self.assertRaises(api.CatalogSyncError):batch.run(config,args)
                process.assert_not_called()
            self.assertEqual(path.read_bytes(),original)

    def test_stop_flag_and_parallel_run_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'stop';control.configure_stop(path)
            control.interruptible_sleep(0)
            path.touch()
            with self.assertRaises(control.StopRequested):control.interruptible_sleep(30)
            with control.RunLock(Path(tmp)/'run.lock'):
                with self.assertRaises(RuntimeError):
                    with control.RunLock(Path(tmp)/'run.lock'):pass
            with control.RunLock(Path(tmp)/'run.lock'):pass


if __name__=='__main__':unittest.main()
