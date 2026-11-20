"""Подтверждение единственной отправки без Selenium и реального расхода генераций."""
import ast
import logging
import re
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock


class SendConfirmationTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((Path(__file__).resolve().parents[1]/'chatgpt_ui.py').read_text(encoding='utf-8'))
        names = {'click_send','_prompt_text','wait_send_ready'}
        constants = {'_SEND_ONCE_JS','_SEND_STATE_JS'}
        nodes = [node for node in source.body
                 if (isinstance(node,ast.FunctionDef) and node.name in names)
                 or (isinstance(node,ast.ClassDef) and node.name == 'SendNotConfirmedError')
                 or (isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id in constants for t in node.targets))]
        class Clock:
            now = 0
            def monotonic(self):return self.now
            def time(self):return self.now
            def sleep(self,seconds):self.now += seconds
        self.clock = Clock()
        self.timings = {'send_confirm_timeout':3,'send_confirm_poll':0.5,'progress_every':1}
        self.env = {'time':self.clock,'re':re,'log':logging.getLogger('test.send'),
                    'By':types.SimpleNamespace(CSS_SELECTOR='css'),'SEND_BTN':'send',
                    'FORM':'form[data-composer-placement]',
                    'PROMPT_BOX':"form[data-composer-placement] div[role='textbox'][contenteditable='true']",
                    'wait_online':MagicMock(),'check_stop':MagicMock(),
                    'interruptible_sleep':self.clock.sleep,
                    'timing':lambda name,default:self.timings.get(name,default),
                    '_pause':lambda name,default:self.clock.sleep(self.timings.get(name,default))}
        exec(compile(ast.Module(body=nodes,type_ignores=[]),'chatgpt_ui.py','exec'),self.env)
        self.error = self.env['SendNotConfirmedError']
        self.ready = self.env['wait_send_ready']
        self.env['wait_send_ready'] = MagicMock()
        self.driver = MagicMock()
        self.prompt = 'Создай 2 карточки\n\nВес 75 г'
        self.send_result = {'dispatched':True}
        self.observations = []
        self.state = lambda: {'confirmed':False,'user_messages':0,'draft_matches':True}
        def execute(script,*args):
            self.observations.append(script)
            if script == self.env['_SEND_ONCE_JS']:
                if isinstance(self.send_result,Exception):raise self.send_result
                return self.send_result
            self.assertEqual(script,self.env['_SEND_STATE_JS'])
            return self.state()
        self.driver.execute_script.side_effect = execute

    def dispatch_count(self):return self.observations.count(self.env['_SEND_ONCE_JS'])

    def test_delayed_confirmation_is_success_after_single_dispatch(self):
        self.state = lambda: {'confirmed':self.clock.now >= 2,'user_messages':int(self.clock.now >= 2)}
        with self.assertLogs('test.send',level='INFO') as captured:
            self.env['click_send'](self.driver,self.prompt)
        self.assertEqual(self.dispatch_count(),1)
        self.assertEqual(self.clock.now,2)
        self.assertEqual(sum('Запрос отправлен и подтверждён' in line for line in captured.output),1)
        self.driver.execute_cdp_cmd.assert_not_called()
        self.env['wait_send_ready'].return_value.click.assert_not_called()

    def test_unsent_draft_times_out_without_resending_or_success_log(self):
        with self.assertLogs('test.send',level='INFO') as captured, self.assertRaises(self.error) as error:
            self.env['click_send'](self.driver,self.prompt)
        self.assertIn('Полный запрос остался в форме',str(error.exception))
        self.assertEqual(self.dispatch_count(),1)
        self.assertEqual(self.clock.now,3)
        self.assertFalse(any('Запрос отправлен и подтверждён' in line for line in captured.output))

    def test_cleared_draft_or_different_message_is_not_confirmation(self):
        self.state = lambda: {'confirmed':False,'user_messages':1,'draft_matches':False}
        with self.assertRaises(self.error):self.env['click_send'](self.driver,self.prompt)
        self.assertEqual(self.dispatch_count(),1)

    def test_failed_dispatch_response_may_still_have_been_accepted(self):
        self.send_result = RuntimeError('transport disconnected after click')
        self.state = lambda: {'confirmed':self.clock.now >= 1}
        self.env['click_send'](self.driver,self.prompt)
        self.assertEqual(self.dispatch_count(),1)

    def test_ambiguous_command_failure_does_not_retry(self):
        self.send_result = RuntimeError('transport disconnected')
        with self.assertRaises(self.error) as error:self.env['click_send'](self.driver,self.prompt)
        self.assertIs(error.exception.__cause__,self.send_result)
        self.assertEqual(self.dispatch_count(),1)

    def test_rerender_during_confirmation_reacquires_state(self):
        def state():
            if self.clock.now < 1:raise RuntimeError('stale DOM')
            return {'confirmed':True}
        self.state = state
        self.env['click_send'](self.driver,self.prompt)
        self.assertEqual(self.dispatch_count(),1)
        self.assertEqual(self.clock.now,1)

    def test_changed_draft_or_page_is_rejected_before_waiting(self):
        for reason in ('Черновик изменился','Открыта другая страница','Вложения изменились','В чате уже есть сообщения'):
            with self.subTest(reason=reason):
                self.observations.clear()
                self.send_result = {'dispatched':False,'reason':reason}
                with self.assertRaisesRegex(self.error,reason):self.env['click_send'](self.driver,self.prompt)
                self.assertEqual(self.observations,[self.env['_SEND_ONCE_JS']])

    def test_empty_prompt_cannot_be_dispatched(self):
        with self.assertRaises(ValueError):self.env['click_send'](self.driver,'\n  ')
        self.driver.execute_script.assert_not_called()

    def test_wait_send_ready_ignores_hidden_or_stale_buttons(self):
        hidden,stale,ready = MagicMock(),MagicMock(),MagicMock()
        hidden.is_displayed.return_value = False
        stale.is_displayed.side_effect = RuntimeError('stale button')
        ready.get_attribute.return_value = None
        self.driver.find_elements.return_value = [hidden,stale,ready]
        self.assertIs(self.ready(self.driver),ready)


if __name__ == '__main__':unittest.main()
