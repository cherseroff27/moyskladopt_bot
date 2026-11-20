"""Офлайн-проверки: python -m unittest discover -s tests -v"""
import ast
import logging
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import catalog_match as cm
import stage5_batch as batch


# Тот же тип ошибки, что и в рабочем модуле, без импорта Selenium.
_error_source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
_error_namespace = {}
exec(compile(ast.Module(body=[n for n in _error_source.body
                             if isinstance(n, ast.ClassDef) and n.name in {'ConversationLimitError','ResponseTimeoutError','ChatIdentityError','SendNotConfirmedError'}],
                        type_ignores=[]), 'chatgpt_ui.py', 'exec'), _error_namespace)
ConversationLimitError = _error_namespace['ConversationLimitError']
ChatIdentityError = _error_namespace['ChatIdentityError']
ResponseTimeoutError = _error_namespace['ResponseTimeoutError']
SendNotConfirmedError = _error_namespace['SendNotConfirmedError']


class MatchingTests(unittest.TestCase):
    def test_windows_removed_characters(self):
        for name in ['Best Dinner д/ЩЕНКОВ "Ягненок" 850 гр', 'корм*16', 'кошка\\индейка', 'a<>:"/\\|?*b']:
            self.assertEqual(cm.norm(name), cm.norm(cm.WIN_FORBIDDEN.sub('', name)))
        self.assertNotEqual(cm.norm('1,5 кг'), cm.norm('15 кг'))

    def test_exact_groups_and_empty_names(self):
        prefix = '/'.join(cm.GROUP_PARTS)
        groups = [prefix + '/' + g for g in cm.SUBPRODUCTS]
        groups += [prefix, prefix + '/FELIX другой', 'ДРУГИЕ/' + prefix + '/FELIX',
                   prefix + '/FELIX', prefix + '/FELIX/Вложенная']
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / 'catalog.xlsx'
            pd.DataFrame({'Группы': groups, 'Наименование': ['a','b','c','d','e','f','g',None,'h']}).to_excel(file,index=False)
            self.assertEqual(cm.load_products(file)['name'].tolist(), ['a','b','c','d','h'])
            pd.DataFrame({'Группы': ['ДРУГОЕ'], 'Наименование': ['a']}).to_excel(file,index=False)
            self.assertTrue(cm.load_products(file).empty)

    def test_missing_and_ambiguous_photos(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'дкошек.png').touch()
            index = cm.index_photos(root)
            self.assertEqual(cm.find_photo('д/кошек', index).name, 'дкошек.png')
            self.assertIsNone(cm.find_photo('дсобак', index))
            (root / 'дкошек.jpg').touch()
            with self.assertRaises(ValueError):
                cm.find_photo('д/кошек', cm.index_photos(root))


class BatchTests(unittest.TestCase):
    def make_ui(self, count=3):
        ui = types.ModuleType('chatgpt_ui')
        for name in ('attach_files','verify_attachments','wait_send_ready','type_prompt','click_send',
                     'mark_last_turn','wait_generation_done','collect_images','fetch_image',
                     'last_response_text','dump_page','wait_chat_url','start_new_chat','assert_chat_identity'):
            setattr(ui, name, MagicMock())
        ui.ResponseTimeoutError = ResponseTimeoutError
        ui.ChatIdentityError = ChatIdentityError
        ui.ConversationLimitError = ConversationLimitError
        ui.SendNotConfirmedError = SendNotConfirmedError
        ui.verify_attachments.return_value = True
        ui.start_new_chat.return_value = True
        ui.collect_images.return_value = list(range(count))
        ui.fetch_image.return_value = (b'image', 'image/png')
        ui.wait_chat_url.return_value = ('https://chatgpt.com/c/test', 'test')
        ui.last_response_text.return_value = 'Ответ'
        return ui

    def test_single_request_and_partial_download(self):
        ui = self.make_ui()
        ui.fetch_image.side_effect = [(b'a','image/png'), RuntimeError('download'), (b'c','image/png')]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui': ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(MagicMock(),'Товар',Path('photo.png'))
            self.assertEqual(result['status'], 'short')
            self.assertEqual(result['saved'], 2)
            self.assertTrue((Path(tmp)/'Товар'/'v1.png').exists())
            self.assertTrue((Path(tmp)/'Товар'/'v3.png').exists())
            ui.click_send.assert_called_once()

    def test_short_response_does_not_send_followup(self):
        ui = self.make_ui(count=1)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui': ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(MagicMock(),'Товар',Path('photo.png'))
            self.assertEqual(result['status'], 'short')
            self.assertEqual(result['saved'], 1)
            ui.click_send.assert_called_once()

    def test_unconfirmed_send_does_not_wait_for_generation_or_download(self):
        ui = self.make_ui()
        ui.click_send.side_effect = SendNotConfirmedError('draft remains')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui':ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(MagicMock(),'Товар',Path('photo.png'))
        self.assertEqual(result['status'],'send_not_confirmed')
        self.assertEqual(result['saved'],0)
        self.assertIn('draft remains',result['error'])
        ui.wait_chat_url.assert_not_called()
        ui.wait_generation_done.assert_not_called()
        ui.fetch_image.assert_not_called()
        ui.dump_page.assert_called_once()
        ui.click_send.assert_called_once()

    def test_unconfirmed_send_stops_batch_before_next_product(self):
        ui = self.make_ui()
        bm = types.ModuleType('browser_manager')
        bm.BrowserManager = MagicMock()
        products = pd.DataFrame([{'name':'a','group':'x'}, {'name':'b','group':'x'}])
        result = dict(name='a',status='send_not_confirmed',photo='a',chat_url='',saved=0,error='draft remains')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui':ui,'browser_manager':bm}), \
             patch.object(batch,'OUTPUT_DIR',Path(tmp)), patch.object(batch,'TEMPLATE',Path(__file__)), \
             patch.object(batch,'LOGO',Path(__file__)), patch.object(batch,'setup_logging'), \
             patch.object(batch,'load_target_products',return_value=products), \
             patch.object(batch,'index_photos',return_value={'a':[Path('a.png')],'b':[Path('b.png')]}), \
             patch.object(batch,'process_one',return_value=result) as process, \
             patch.object(sys,'argv',['stage5_batch.py','--no-sync']), patch.object(batch,'configure_batch'):
            self.assertEqual(batch.main(),2)
        process.assert_called_once()
        ui.start_new_chat.assert_called_once()
        bm.BrowserManager.return_value.close_driver.assert_called_once()

    def test_new_chat_per_product(self):
        ui = self.make_ui()
        bm = types.ModuleType('browser_manager')
        bm.BrowserManager = MagicMock()
        products = pd.DataFrame([{'name':'a','group':'x'}, {'name':'b','group':'x'}])
        rows = [dict(name=n,status='ok',photo=n,chat_url=f'https://chatgpt.com/c/{n}',saved=3,error='') for n in ('a','b')]
        events = []
        ui.start_new_chat.side_effect = lambda driver: events.append('new') or True
        def process(driver, name, photo, used_chat_urls=()):
            events.append(name)
            return rows[0 if name == 'a' else 1]
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui':ui,'browser_manager':bm}), \
             patch.object(batch,'OUTPUT_DIR',Path(tmp)), patch.object(batch,'TEMPLATE',Path(__file__)), \
             patch.object(batch,'LOGO',Path(__file__)), patch.object(batch,'setup_logging'), \
             patch.object(batch,'load_target_products',return_value=products), \
             patch.object(batch,'index_photos',return_value={'a':[Path('a.png')],'b':[Path('b.png')]}), \
             patch.object(batch,'process_one',side_effect=process), patch.object(sys,'argv',['stage5_batch.py','--no-sync']), \
             patch.object(batch,'configure_batch'):
            batch.main()
        self.assertEqual(events, ['new','a','new','b'])
        bm.BrowserManager.return_value.close_driver.assert_called_once()


class ChatIsolationTests(unittest.TestCase):
    def setUp(self):
        # Загружаем настоящие функции из исходника без сторонних пакетов/браузера.
        source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
        names = {'_empty_chat_ready','start_new_chat','current_chat_url','wait_chat_url','chat_url_of'}
        self.clock = MagicMock()
        self.clock.monotonic.side_effect = range(1000)
        self.env = {'time':self.clock,'log':logging.getLogger('test'),
                    'ChatIdentityError':ChatIdentityError,
                    'HOME_URL':'https://chatgpt.com/', 'TURN':'turn', 'PROMPT_BOX':'box',
                    'By':types.SimpleNamespace(CSS_SELECTOR='css'),
                    'CHAT_RE':re.compile(r'^(https://chatgpt\.com/c/([0-9A-Za-z-]+))'),
                    'WebElementsHandler':MagicMock(),'ManualScriptControl':MagicMock()}
        self.env.setdefault('timing',lambda key,default:default)
        self.env.setdefault('_pause',lambda key,default:self.env['time'].sleep(default))
        exec(compile(ast.Module(body=[n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[]),'chatgpt_ui.py','exec'),self.env)

    def test_existing_chat_rejected(self):
        driver = MagicMock(current_url='https://chatgpt.com/c/old')
        self.assertFalse(self.env['start_new_chat'](driver,timeout=3))

    def test_root_with_old_messages_rejected(self):
        driver = MagicMock(current_url='https://chatgpt.com/')
        driver.find_elements.return_value = [MagicMock()]
        self.assertFalse(self.env['start_new_chat'](driver,timeout=3))

    def test_empty_root_accepted(self):
        driver = MagicMock(current_url='https://chatgpt.com/')
        driver.find_elements.side_effect = lambda by, selector: [MagicMock()] if selector == 'box' else []
        self.assertTrue(self.env['start_new_chat'](driver,timeout=3))
        driver.get.assert_called_once_with('https://chatgpt.com/')

    def test_delayed_chat_url(self):
        driver = MagicMock()
        type(driver).current_url = unittest.mock.PropertyMock(side_effect=['https://chatgpt.com/','https://chatgpt.com/c/new','https://chatgpt.com/c/new','https://chatgpt.com/c/new'])
        self.assertEqual(self.env['wait_chat_url'](driver),('https://chatgpt.com/c/new','new'))


class PromptInputTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
        nodes = [n for n in source.body
                 if (isinstance(n, ast.FunctionDef) and n.name in {'type_prompt', '_prompt_text'})
                 or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == '_FOCUS_PROMPT_JS' for t in n.targets))]
        self.box = MagicMock()
        self.handler = MagicMock()
        self.handler.wait_for_element_css.return_value = self.box
        self.clock = MagicMock()
        self.clock.monotonic.side_effect = range(1000)
        self.env = {'re': re, 'time': self.clock, 'log': logging.getLogger('test'),
                    'PROMPT_BOX': 'box', 'WebElementsHandler': self.handler}
        self.env.setdefault('timing',lambda key,default:default)
        self.env.setdefault('_pause',lambda key,default:self.env['time'].sleep(default))
        exec(compile(ast.Module(body=nodes, type_ignores=[]), 'chatgpt_ui.py', 'exec'), self.env)
        self.driver = MagicMock()

    def test_multiline_input_without_click_or_enter(self):
        text = 'Запрос\nСтрока 2'
        self.driver.execute_script.side_effect = [True, text]
        self.env['type_prompt'](self.driver, text)
        self.driver.execute_cdp_cmd.assert_called_once_with('Input.insertText', {'text': text})
        self.box.click.assert_not_called()
        self.box.send_keys.assert_not_called()

    def test_paragraph_spacing_and_nbsp(self):
        text = 'Задача: карточка\n\nВес 75 г\nТри картинки'
        self.driver.execute_script.side_effect = [True, 'Задача: карточка\n\n\nВес\u00a075 г\n\nТри картинки\n']
        self.env['type_prompt'](self.driver, text)
        self.driver.execute_cdp_cmd.assert_called_once()

    def test_changed_or_missing_content_rejected(self):
        normal = self.env['_prompt_text']
        self.assertNotEqual(normal('Вес 75 г'), normal('Вес 85 г'))
        self.assertNotEqual(normal('ровно три картинки'), normal('три картинки'))
        self.assertNotEqual(normal('для кошек'), normal('длякошек'))

    def test_actual_exported_editor_preserves_full_prompt(self):
        from html.parser import HTMLParser
        import hashlib
        class Paragraphs(HTMLParser):
            def __init__(self):
                super().__init__()
                self.paragraphs = []
                self.current = None
            def handle_starttag(self, tag, attrs):
                if tag == 'p':
                    self.current = []
            def handle_data(self, text):
                if self.current is not None:
                    self.current.append(text)
            def handle_endtag(self, tag):
                if tag == 'p':
                    self.paragraphs.append(''.join(self.current))
                    self.current = None
        parser = Paragraphs()
        parser.feed((Path(__file__).parent/'fixtures'/'prompt_editor.html').read_text(encoding='utf-8'))
        # Старый реальный запрос оставляем регрессионным примером редактора,
        # независимо от последующих правок build_prompt.
        expected = '\n'.join(parser.paragraphs)
        self.assertEqual(len(expected), 1818)
        self.assertEqual(hashlib.sha256(expected.encode()).hexdigest(),
                         '73764e6eba5e6fd9c0eca96fcda4e0bd794884d8f06db17027324332f23a74fc')
        # Отображение абзацев через innerText добавляет переносы.
        rendered = '\n\n'.join(parser.paragraphs)
        self.assertNotEqual(rendered, expected)
        self.assertEqual(self.env['_prompt_text'](rendered), self.env['_prompt_text'](expected))

    def test_focus_failure_retries_without_inserting(self):
        self.driver.execute_script.return_value = False
        with self.assertRaises(RuntimeError):
            self.env['type_prompt'](self.driver, 'Текст')
        self.assertEqual(self.handler.wait_for_element_css.call_count, 3)
        self.driver.execute_cdp_cmd.assert_not_called()

    def test_text_mismatch_is_error(self):
        self.driver.execute_script.side_effect = lambda script, box: True if script == self.env['_FOCUS_PROMPT_JS'] else 'неполный'
        with self.assertRaises(RuntimeError):
            self.env['type_prompt'](self.driver, 'Полный текст', attempts=1)

    def test_reacquire_editor_after_rerender(self):
        self.driver.execute_script.side_effect = [RuntimeError('stale editor'), True, 'Текст']
        self.env['type_prompt'](self.driver, 'Текст')
        self.assertEqual(self.handler.wait_for_element_css.call_count, 2)
        self.driver.execute_cdp_cmd.assert_called_once()

    def test_process_does_not_send_after_input_error(self):
        ui = BatchTests().make_ui()
        ui.type_prompt.side_effect = RuntimeError('ввод не подтверждён')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui': ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(MagicMock(),'Товар',Path('photo.png'))
            self.assertEqual(result['status'], 'error')
            ui.click_send.assert_not_called()


class ResultImagesTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
        names = {'find_result_images','_turn_image_state','_loaded_images'}
        nodes = [n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in names]
        self.env = {'By':types.SimpleNamespace(CSS_SELECTOR='css',XPATH='xpath'),
                    'GALLERY':'[data-testid=generated-image-gallery]',
                    'RESPONSE_BODY':'[data-response-body]', 'THUMBS':'[role=group] img[src^="blob:"]',
                    '_LOADED_JS':'loaded'}
        self.env.setdefault('timing',lambda key,default:default)
        self.env.setdefault('_pause',lambda key,default:self.env['time'].sleep(default))
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'chatgpt_ui.py','exec'),self.env)

    def image(self, src):
        img = MagicMock()
        img.get_attribute.return_value = src
        return img

    def turn(self, images, galleries=()):
        turn = MagicMock()
        turn.find_elements.side_effect = lambda by, sel: list(galleries) if sel == self.env['GALLERY'] else (images if ' img,' in sel else [])
        return turn

    def test_three_sequential_data_images(self):
        images = [self.image('data:image/png;base64,' + str(n)) for n in range(3)]
        turn = self.turn(images)
        driver = MagicMock()
        driver.execute_script.return_value = [True,1254,1254]
        self.assertEqual(self.env['find_result_images'](turn), images)
        self.assertEqual(self.env['_turn_image_state'](driver,turn), (3,0,0))
        self.assertEqual(self.env['_loaded_images'](driver,turn), images)

    def test_carousel_hero_and_thumbnails_are_deduplicated(self):
        images = [self.image('blob:' + str(n)) for n in range(3)]
        hero_copy = self.image('blob:0')
        gallery = MagicMock()
        gallery.find_element.return_value.find_elements.return_value = images
        self.assertEqual(self.env['find_result_images'](self.turn([hero_copy], [gallery])), [hero_copy, *images[1:]])

    def test_mixed_layout_and_url_formats(self):
        images = [self.image('blob:1'),self.image('data:image/jpeg;base64,2'),self.image('https://example.invalid/result.webp')]
        self.assertEqual(self.env['find_result_images'](self.turn(images)),images)

    def test_empty_sources_and_nonimages_are_skipped(self):
        images = [self.image(''),self.image('data:image/svg+xml;base64,icon'),self.image('data:image/png;base64,result')]
        self.assertEqual(self.env['find_result_images'](self.turn(images)),[images[-1]])


class ResponseCompletionTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
        names = {'_wait_response_stable', 'collect_images', '_response_observation'}
        nodes = [n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in names]
        class Clock:
            now = 0
            def monotonic(self): return self.now
            def sleep(self, seconds): self.now += seconds
        self.clock = Clock()
        self.env = {'time':self.clock, 'log':logging.getLogger('test'),
                    'ConversationLimitError':ConversationLimitError,
                    'ResponseTimeoutError':ResponseTimeoutError,
                    '_raise_if_conversation_limited':MagicMock(),
                    'scroll_chat_to_bottom':MagicMock(),
                    'By':types.SimpleNamespace(CSS_SELECTOR='css'), 'TURN':'turn',
                    'RESPONSE_BODY':'body', 'STOP_BUTTON':'stop', '_LOADED_JS':'loaded',
                    'find_result_images':MagicMock(),
                    '_response_loading_state':lambda driver, turn: dict(spinners=0,missing=0,gallery=0,inline=0),
                    '_composer_response_state':lambda driver: (False, True)}
        self.env.setdefault('timing',lambda key,default:default)
        self.env.setdefault('_pause',lambda key,default:self.env['time'].sleep(default))
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'chatgpt_ui.py','exec'),self.env)

    def test_three_backgrounds_do_not_end_active_response(self):
        def observe(driver):
            if self.clock.now < 12: return ('backgrounds', False, [1,2,3])
            return ('all-six', True, [1,2,3,4,5,6])
        self.env['_response_observation'] = observe
        images = self.env['_wait_response_stable'](None, 60, 6)
        self.assertEqual(images,[1,2,3,4,5,6])
        self.assertGreaterEqual(self.clock.now,18)

    def test_new_text_and_images_reset_stability(self):
        def observe(driver):
            if self.clock.now < 4: return ('complete-3', True, [1,2,3])
            if self.clock.now < 8: return ('new-text', True, [1,2,3])
            return ('complete-6', True, [1,2,3,4,5,6])
        self.env['_response_observation'] = observe
        images = self.env['_wait_response_stable'](None,60,6)
        self.assertEqual(len(images),6)
        self.assertGreaterEqual(self.clock.now,14)

    def test_stop_button_blocks_complete_state(self):
        self.env['_composer_response_state'] = lambda driver: (True, True)
        driver, turn, stop = MagicMock(), MagicMock(), MagicMock()
        driver.find_elements.side_effect = lambda by, sel: [turn] if sel == 'turn' else [stop]
        turn.get_attribute.return_value = 'complete'
        turn.find_elements.return_value = []
        stop.is_displayed.return_value = True
        self.env['find_result_images'].return_value = []
        signature, finished, ready = self.env['_response_observation'](driver)
        self.assertFalse(finished)

    def test_spinner_blocks_complete_even_without_img(self):
        driver, turn = MagicMock(), MagicMock()
        driver.find_elements.side_effect = lambda by, sel: [turn] if sel == 'turn' else []
        turn.get_attribute.return_value = 'complete'
        turn.find_elements.return_value = []
        self.env['find_result_images'].return_value = []
        for loading in (dict(spinners=3,missing=0,gallery=3,inline=1),
                        dict(spinners=0,missing=2,gallery=3,inline=1)):
            self.env['_response_loading_state'] = lambda driver, turn: loading
            self.assertFalse(self.env['_response_observation'](driver)[1])

    def test_late_inline_cards_wait_while_loaders_visible(self):
        def observe(driver):
            if self.clock.now < 80:
                return (('complete',(),(),0,0,False,(2,0,3,1),True), False, [1,2,3,4])
            return (('complete',(),(),0,0,False,(0,0,3,3)), True, [1,2,3,4,5,6])
        self.env['_response_observation'] = observe
        images = self.env['_wait_response_stable'](None,200,6)
        self.assertEqual(len(images),6)
        self.assertGreaterEqual(self.clock.now,86)

    def test_finished_carousel_does_not_wait_for_inline_images(self):
        self.env['_response_observation'] = lambda driver: (
            ('complete',(),(),0,0,False,(0,0,3,0),True), True, [1,2,3])
        images = self.env['_wait_response_stable'](None,30,5)
        self.assertEqual(images,[1,2,3])
        self.assertLess(self.clock.now,10)

    def test_unavailable_editor_blocks_completion(self):
        driver, turn = MagicMock(), MagicMock()
        driver.find_elements.return_value = [turn]
        turn.get_attribute.return_value = 'complete'
        turn.find_elements.return_value = []
        self.env['find_result_images'].return_value = []
        self.env['_composer_response_state'] = lambda driver: (False,False)
        self.assertFalse(self.env['_response_observation'](driver)[1])

    def test_generation_resuming_resets_short_stability_window(self):
        def observe(driver):
            if self.clock.now < 4: return ('short-gap',True,[1,2,3])
            if self.clock.now < 10: return ('stop-visible',False,[1,2,3])
            return ('all-six',True,list(range(6)))
        self.env['_response_observation'] = observe
        self.assertEqual(len(self.env['_wait_response_stable'](None,40,6)),6)
        self.assertGreaterEqual(self.clock.now,16)

    def test_active_response_times_out_despite_three_images(self):
        self.env['_response_observation'] = lambda driver: ('active', False, [1,2,3])
        with self.assertRaises(TimeoutError):
            self.env['_wait_response_stable'](None,10,2)

    def test_finished_partial_response_returns_available_images(self):
        self.env['_response_observation'] = lambda driver: ('partial', True, [1,2])
        self.assertEqual(self.env['_wait_response_stable'](None,20,4),[1,2])

    def test_collect_returns_all_six(self):
        self.env['_wait_response_stable'] = MagicMock(return_value=list(range(6)))
        self.assertEqual(len(self.env['collect_images'](None,expected=3)),6)

    def test_batch_saves_all_six_images(self):
        ui = BatchTests().make_ui(count=6)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui':ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(MagicMock(),'Товар',Path('photo.png'))
            self.assertEqual(result['saved'],6)
            self.assertEqual(result['status'],'ok')
            self.assertEqual(len(list((Path(tmp)/'Товар').glob('v*.png'))),6)
            ui.click_send.assert_called_once()


class ImageDownloadTests(unittest.TestCase):
    def setUp(self):
        import base64
        from urllib.parse import unquote_to_bytes
        source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
        names = {'fetch_image','_decode_data_image'}
        nodes = [n for n in source.body if isinstance(n,ast.FunctionDef) and n.name in names]
        self.env = {'base64':base64,'re':re,'unquote_to_bytes':unquote_to_bytes,
                    'log':logging.getLogger('test'),'time':MagicMock(),
                    '_FETCH_JS':'fetch','_CANVAS_IMAGE_JS':'canvas'}
        self.env.setdefault('timing',lambda key,default:default)
        self.env.setdefault('_pause',lambda key,default:self.env['time'].sleep(default))
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'chatgpt_ui.py','exec'),self.env)
        self.driver, self.img = MagicMock(), MagicMock()
        self.data = b'original image bytes'
        self.url = 'data:image/png;base64,' + base64.b64encode(self.data).decode()

    def test_data_image_never_calls_fetch_or_canvas(self):
        self.img.get_attribute.return_value = self.url
        self.assertEqual(self.env['fetch_image'](self.driver,self.img),(self.data,'image/png'))
        self.driver.execute_async_script.assert_not_called()
        self.driver.execute_script.assert_not_called()

    def test_percent_encoded_data_image(self):
        data, mime = self.env['_decode_data_image']('data:image/png,%89PNG%0D%0A')
        self.assertEqual(data,b'\x89PNG\r\n')
        self.assertEqual(mime,'image/png')

    def test_fetch_failure_uses_canvas(self):
        self.img.get_attribute.return_value = 'blob:test'
        self.driver.execute_async_script.return_value = {'error':'TypeError: Failed to fetch'}
        self.driver.execute_script.return_value = {'url':self.url}
        self.assertEqual(self.env['fetch_image'](self.driver,self.img),(self.data,'image/png'))
        self.driver.execute_script.assert_called_once_with('canvas',self.img)

    def test_working_blob_fetch_keeps_original_bytes(self):
        self.img.get_attribute.return_value = 'blob:test'
        self.driver.execute_async_script.return_value = {'mime':'image/png','data':self.url.split(',')[1]}
        self.assertEqual(self.env['fetch_image'](self.driver,self.img),(self.data,'image/png'))
        self.driver.execute_script.assert_not_called()

    def test_unavailable_blob_retries_and_fails(self):
        self.img.get_attribute.return_value = 'blob:test'
        self.driver.execute_async_script.return_value = {'error':'fetch blocked'}
        self.driver.execute_script.return_value = {'error':'tainted canvas'}
        with self.assertRaises(RuntimeError):
            self.env['fetch_image'](self.driver,self.img,attempts=2)
        self.assertEqual(self.driver.execute_async_script.call_count,2)

    def test_invalid_data_is_not_saved(self):
        self.img.get_attribute.return_value = 'data:image/png;base64,broken!'
        with self.assertRaises(RuntimeError):
            self.env['fetch_image'](self.driver,self.img,attempts=1)


class ConversationLimitTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
        names = {'_parse_conversation_limit','_raise_if_conversation_limited'}
        nodes = [n for n in source.body if isinstance(n, ast.FunctionDef) and n.name in names]
        self.env = {'re':re, 'ConversationLimitError':ConversationLimitError,
                    'By':types.SimpleNamespace(CSS_SELECTOR='css'), 'TURN':'turn',
                    '_loaded_images':MagicMock(return_value=[1,2,3])}
        self.env.setdefault('timing',lambda key,default:default)
        self.env.setdefault('_pause',lambda key,default:self.env['time'].sleep(default))
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'chatgpt_ui.py','exec'),self.env)

    def test_visible_russian_banner_and_english_variants(self):
        for text in ('Вы достигли максимальной длины этого обсуждения, но можете продолжить обсуждение, начав новый чат.',
                     'Вы достигли максимальной\nдлины этого обсуждения',
                     'You’ve reached the maximum length for this conversation.'):
            self.assertTrue(self.env['_parse_conversation_limit'](text))

    def test_quota_message_is_not_conversation_length(self):
        self.assertEqual(self.env['_parse_conversation_limit']('You have reached the image generation limit. Try again later.'),'')

    def test_banner_raises_with_available_images(self):
        driver = MagicMock()
        driver.execute_script.return_value = 'Вы достигли максимальной длины этого обсуждения'
        driver.find_elements.return_value = [MagicMock()]
        with self.assertRaises(ConversationLimitError) as error:
            self.env['_raise_if_conversation_limited'](driver)
        self.assertEqual(error.exception.images,[1,2,3])

    def test_waiter_does_not_swallow_terminal_banner(self):
        waiter = ResponseCompletionTests()
        waiter.setUp()
        waiter.env['_raise_if_conversation_limited'].side_effect = ConversationLimitError('limit',[1,2,3])
        with self.assertRaises(ConversationLimitError):
            waiter.env['_wait_response_stable'](None,60,4)
        self.assertEqual(waiter.clock.now,0)

    def test_partial_backgrounds_are_saved_but_marked_limited(self):
        ui = BatchTests().make_ui()
        ui.wait_generation_done.side_effect = ConversationLimitError('maximum conversation length',[1,2,3])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui':ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(MagicMock(),'Товар',Path('photo.png'))
            self.assertEqual(result['status'],'conversation_limit')
            self.assertEqual(result['saved'],3)
            self.assertIn('maximum conversation length',result['error'])
            ui.click_send.assert_called_once()
            ui.collect_images.assert_not_called()

    def test_limit_during_collection_keeps_all_available_results(self):
        ui = BatchTests().make_ui()
        ui.collect_images.side_effect = ConversationLimitError('limit',list(range(6)))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui':ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(MagicMock(),'Товар',Path('photo.png'))
            self.assertEqual(result['status'],'conversation_limit')
            self.assertEqual(result['saved'],6)
            ui.click_send.assert_called_once()


class ComposerStateTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
        names = {'_composer_response_state'}
        constants = {'STOP_BUTTON','STOP_BUTTON_FALLBACK'}
        nodes = [n for n in source.body
                 if (isinstance(n,ast.FunctionDef) and n.name in names)
                 or (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id in constants for t in n.targets))]
        self.env = {'By':types.SimpleNamespace(CSS_SELECTOR='css'),
                    'FORM':'form[data-composer-placement]','PROMPT_BOX':'editor'}
        self.env.setdefault('timing',lambda key,default:default)
        self.env.setdefault('_pause',lambda key,default:self.env['time'].sleep(default))
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'chatgpt_ui.py','exec'),self.env)
        self.driver, self.editor, self.stop = MagicMock(), MagicMock(), MagicMock()
        self.editor.get_attribute.side_effect = lambda name: 'true' if name == 'contenteditable' else None
        self.editor.is_displayed.return_value = self.editor.is_enabled.return_value = True

    def test_visible_stop_in_composer_is_active_generation(self):
        self.driver.find_elements.side_effect = lambda by,sel: [self.editor] if sel == 'editor' else [self.stop]
        self.assertEqual(self.env['_composer_response_state'](self.driver),(True,True))

    def test_disappeared_stop_with_ready_editor(self):
        self.driver.find_elements.side_effect = lambda by,sel: [self.editor] if sel == 'editor' else []
        self.assertEqual(self.env['_composer_response_state'](self.driver),(False,True))

    def test_missing_composer_is_not_confirmation(self):
        self.driver.find_elements.return_value = []
        self.assertEqual(self.env['_composer_response_state'](self.driver),(False,False))

    def test_disabled_editor_is_not_ready(self):
        self.editor.is_enabled.return_value = False
        self.driver.find_elements.side_effect = lambda by,sel: [self.editor] if sel == 'editor' else []
        self.assertEqual(self.env['_composer_response_state'](self.driver),(False,False))


class RecoveryAndIdentityTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((cm.BASE_DIR/'chatgpt_ui.py').read_text())
        names = {'_wait_response_stable','_reload_current_chat','current_chat_url',
                 'chat_url_of','wait_chat_url','assert_chat_identity'}
        nodes = [n for n in source.body
                 if (isinstance(n,ast.FunctionDef) and n.name in names)
                 or (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id == 'CHAT_RE' for t in n.targets))]
        class Clock:
            now = 0
            def monotonic(self): return self.now
            def sleep(self, seconds): self.now += seconds
        self.clock = Clock()
        self.env = {'re':re, 'time':self.clock,'log':logging.getLogger('test'),
                    'ConversationLimitError':ConversationLimitError,
                    'ResponseTimeoutError':ResponseTimeoutError,'ChatIdentityError':ChatIdentityError,
                    '_raise_if_conversation_limited':MagicMock(),
                    '_response_observation':MagicMock(),'scroll_chat_to_bottom':MagicMock()}
        self.env.setdefault('timing',lambda key,default:default)
        self.env.setdefault('_pause',lambda key,default:self.env['time'].sleep(default))
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'chatgpt_ui.py','exec'),self.env)
        self.url = 'https://chatgpt.com/c/new'
        self.driver = MagicMock(current_url=self.url)

    def test_transient_previous_url_is_not_accepted(self):
        old = 'https://chatgpt.com/c/old'
        type(self.driver).current_url = unittest.mock.PropertyMock(side_effect=lambda: old if self.clock.now < 1.5 else self.url)
        url, chat_id = self.env['wait_chat_url'](self.driver,timeout=15,exclude_urls={old})
        self.assertEqual((url,chat_id),(self.url,'new'))
        self.assertGreaterEqual(self.clock.now,3.5)

    def test_persistent_duplicate_url_is_rejected(self):
        self.driver.current_url = 'https://chatgpt.com/c/old'
        with self.assertRaises(ChatIdentityError):
            self.env['wait_chat_url'](self.driver,timeout=4,exclude_urls={'https://chatgpt.com/c/old'})

    def test_identity_error_prevents_waiting_and_download(self):
        ui = BatchTests().make_ui()
        ui.wait_chat_url.side_effect = ChatIdentityError('duplicate')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui':ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(self.driver,'Товар',Path('photo.png'),used_chat_urls={'old'})
            self.assertEqual(result['status'],'chat_identity_error')
            self.assertEqual(result['saved'],0)
            ui.wait_generation_done.assert_not_called()
            ui.fetch_image.assert_not_called()
            ui.click_send.assert_called_once()

    def test_route_change_before_download_is_rejected(self):
        self.driver.current_url = 'https://chatgpt.com/c/other'
        with self.assertRaises(ChatIdentityError):
            self.env['assert_chat_identity'](self.driver,self.url)

    def test_reload_same_chat_uses_refresh(self):
        self.assertEqual(self.env['_reload_current_chat'](self.driver,self.url),self.url)
        self.driver.refresh.assert_called_once()
        self.driver.get.assert_not_called()

    def test_reload_restores_expected_chat_if_route_changed(self):
        self.driver.current_url = 'https://chatgpt.com/'
        self.env['_reload_current_chat'](self.driver,self.url)
        self.driver.get.assert_called_once_with(self.url)
        self.driver.refresh.assert_not_called()

    def test_stalled_response_refreshes_and_collects_fresh_results(self):
        old_images, new_images = [object()]*3, [object() for _ in range(6)]
        self.env['_response_observation'].side_effect = lambda driver: (
            ('complete',True,new_images) if self.driver.refresh.called else ('stalled',False,old_images))
        images = self.env['_wait_response_stable'](self.driver,30,2,stall_timeout=6,max_refreshes=1,chat_url=self.url)
        self.assertEqual(images,new_images)
        self.driver.refresh.assert_called_once()
        self.driver.get.assert_not_called()
        self.assertGreater(self.env['scroll_chat_to_bottom'].call_count,1)

    def test_recovery_attempts_are_bounded_by_original_deadline(self):
        self.env['_response_observation'].return_value = ('stalled',False,[1,2,3])
        with self.assertRaises(ResponseTimeoutError) as error:
            self.env['_wait_response_stable'](self.driver,30,2,stall_timeout=4,max_refreshes=2,chat_url=self.url)
        self.assertEqual(self.driver.refresh.call_count,2)
        self.assertLessEqual(self.clock.now,32)
        self.assertEqual(error.exception.images,[1,2,3])

    def test_response_can_finish_after_previous_fifteen_minute_limit(self):
        self.env['_response_observation'].side_effect = lambda driver: (
            ('active',False,[1,2,3]) if self.clock.now < 1000 else ('complete',True,list(range(6))))
        images = self.env['_wait_response_stable'](self.driver,1800,5,max_refreshes=0)
        self.assertEqual(len(images),6)
        self.assertGreaterEqual(self.clock.now,1005)

    def test_final_timeout_preserves_available_files(self):
        ui = BatchTests().make_ui()
        ui.wait_generation_done.side_effect = ResponseTimeoutError('timeout',[1,2,3])
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {'chatgpt_ui':ui}), patch.object(batch,'OUTPUT_DIR',Path(tmp)):
            result = batch.process_one(self.driver,'Товар',Path('photo.png'))
            self.assertEqual(result['status'],'timeout')
            self.assertEqual(result['saved'],3)
            ui.click_send.assert_called_once()

    def test_ready_carousel_is_not_refreshed_or_delayed(self):
        self.env['_response_observation'].return_value = (
            ('complete',(),(),0,0,False,(0,0,3,0),True),True,[1,2,3])
        self.assertEqual(self.env['_wait_response_stable'](self.driver,1800,5),[1,2,3])
        self.assertLess(self.clock.now,10)
        self.driver.refresh.assert_not_called()


if __name__ == '__main__':
    unittest.main()
