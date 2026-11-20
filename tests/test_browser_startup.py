"""Chrome → DevTools → WebDriver: запуск, таймауты, профиль и собственные процессы."""
import importlib.util
import ctypes
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock,patch
from urllib.error import URLError

import browser_startup as startup
from runtime_control import StopRequested


class Clock:
    def __init__(self):self.now=0
    def monotonic(self):return self.now
    def sleep(self,seconds):self.now+=seconds


def response(port=4567):
    return io.BytesIO(json.dumps({'Browser':'Chrome/157.0.0.0',
                                 'webSocketDebuggerUrl':f'ws://127.0.0.1:{port}/devtools/browser/test'}).encode())


class ProfileTests(unittest.TestCase):
    def test_windows_command_line_quoting_and_exact_folder(self):
        expected=r'c:\users\test\my profile'
        for args in [r'chrome.exe "--user-data-dir=C:\Users\Test\My Profile" --foo',
                     r'chrome.exe --user-data-dir="C:\Users\Test\My Profile"',
                     r'chrome.exe --user-data-dir "C:\Users\Test\My Profile"',
                     r'chrome.exe "--user-data-dir=C:/Users/Test/My Profile"']:
            self.assertEqual(startup.command_profile(args),expected)
        self.assertEqual(startup.command_profile(r'chrome --user-data-dir=C:\Test'),r'c:\test')
        self.assertIsNone(startup.command_profile('chrome --profile-directory=Default'))
        self.assertIsNone(startup.command_profile(None))

    def test_only_processes_using_exact_profile_are_reported(self):
        rows=[{'ProcessId':11,'CommandLine':r'chrome "--user-data-dir=C:\App\chatgpt"'},
              {'ProcessId':22,'CommandLine':r'chrome --user-data-dir=C:\App\chatgpt-other'},
              {'ProcessId':33,'CommandLine':None}]
        result=types.SimpleNamespace(stdout=json.dumps(rows))
        with patch.object(startup.sys,'platform','win32'),patch.object(startup.subprocess,'CREATE_NO_WINDOW',0,create=True), \
             patch.object(startup.subprocess,'run',return_value=result) as run:
            self.assertEqual(startup.profile_owners(Path(r'C:\App\chatgpt')),[11])
        self.assertNotIn('shell',run.call_args.kwargs)
        self.assertEqual(run.call_args.kwargs['timeout'],5)

    def test_busy_profile_is_not_launched_or_closed(self):
        proc=startup.ChromeProcess()
        with patch.object(startup,'profile_owners',return_value=[45]),patch.object(startup.subprocess,'Popen') as spawn:
            with self.assertRaisesRegex(startup.BrowserStartupError,'Профиль уже используется'):
                proc.launch('chrome',['--user-data-dir=profile'],'profile','chrome.log','console.log')
            proc.close();spawn.assert_not_called()

    def test_singleton_finds_owner_without_access_to_command_line(self):
        api=MagicMock();api.FindWindowExW.return_value=100
        def set_pid(hwnd,pointer):
            from ctypes import wintypes
            ctypes.cast(pointer,ctypes.POINTER(wintypes.DWORD))[0]=7654
            return 1
        api.GetWindowThreadProcessId.side_effect=set_pid
        self.assertEqual(startup.singleton_profile_owner(Path(r'C:\App\chatgpt'),api),7654)
        self.assertEqual(api.FindWindowExW.call_args.args[2:],('Chrome_MessageWindow',r'C:\App\chatgpt'))

    def test_singleton_owner_is_checked_before_powershell(self):
        with patch.object(startup.sys,'platform','win32'),patch.object(startup,'singleton_profile_owner',return_value=77), \
             patch.object(startup.subprocess,'run') as run:
            self.assertEqual(startup.profile_owners('profile'),[77])
        run.assert_not_called()


class StartupTests(unittest.TestCase):
    def make_process(self):
        proc=startup.ChromeProcess();proc.address='127.0.0.1:4567'
        proc.process=MagicMock(pid=45);proc.process.poll.return_value=None
        return proc

    def test_launch_does_not_inherit_gui_pipes_and_keeps_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);proc=startup.ChromeProcess();native=root/'chrome_startup.log';console=root/'console.log'
            with patch.object(startup,'profile_owners',return_value=[]),patch.object(startup,'free_debug_port',return_value=4567), \
                 patch.object(startup.subprocess,'Popen') as spawn:
                spawn.return_value.pid=45;spawn.return_value.poll.return_value=0
                self.assertEqual(proc.launch('chrome',['--user-data-dir=my profile'],'my profile',native,console),'127.0.0.1:4567')
                kwargs=spawn.call_args.kwargs
                self.assertEqual(kwargs['stdin'],subprocess.DEVNULL)
                self.assertIs(kwargs['stdout'],kwargs['stderr']);self.assertTrue(kwargs['close_fds'])
                self.assertEqual(kwargs['env']['CHROME_LOG_FILE'],str(native))
                self.assertIn('--remote-debugging-port=4567',spawn.call_args.args[0])
                self.assertIn('--user-data-dir=my profile',spawn.call_args.args[0])
                proc.close();self.assertIsNone(proc.console)

    def test_readiness_is_checked_before_driver_connection(self):
        proc=self.make_process();opener=MagicMock()
        opener.open.side_effect=[URLError('not ready'),response()]
        with patch.object(startup,'build_opener',return_value=opener),patch.object(startup,'interruptible_sleep'):
            self.assertEqual(proc.wait_ready()['Browser'],'Chrome/157.0.0.0')
        self.assertEqual(opener.open.call_count,2)
        self.assertEqual(opener.open.call_args.args[0].full_url,'http://127.0.0.1:4567/json/version')

    def test_exited_browser_reports_exit_code_without_waiting_for_session(self):
        proc=self.make_process();proc.process.poll.return_value=21
        with patch.object(startup,'build_opener') as opener:
            with self.assertRaisesRegex(startup.BrowserStartupError,'код 21'):proc.wait_ready()
        opener.return_value.open.assert_not_called()

    def test_missing_devtools_has_bounded_wait_and_progress_messages(self):
        proc=self.make_process();opener=MagicMock();opener.open.side_effect=URLError('offline')
        clock=Clock();values={'chrome_start_timeout':3,'chrome_start_poll':1,'chrome_start_log_every':1}
        with patch.object(startup,'build_opener',return_value=opener),patch.object(startup.time,'monotonic',clock.monotonic), \
             patch.object(startup,'interruptible_sleep',clock.sleep),patch.object(startup,'timing',side_effect=lambda key,default:values.get(key,default)), \
             self.assertLogs('browser_startup',level='INFO') as logs:
            with self.assertRaisesRegex(startup.BrowserStartupError,'за 3 с'):proc.wait_ready()
        self.assertEqual(clock.now,3);self.assertTrue(any('Ожидаю DevTools' in line for line in logs.output))

    def test_stop_request_interrupts_wait(self):
        proc=self.make_process()
        with patch.object(startup,'check_stop',side_effect=StopRequested('stop')):
            with self.assertRaises(StopRequested):proc.wait_ready()

    def test_local_debugger_bypasses_environment_http_proxy(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                data=response(self.server.server_address[1]).getvalue()
                self.send_response(200);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
        proc=self.make_process();proc.address=f'127.0.0.1:{server.server_address[1]}'
        try:
            with patch.dict(os.environ,{'HTTP_PROXY':'http://127.0.0.1:1','http_proxy':'http://127.0.0.1:1','NO_PROXY':'','no_proxy':''}):
                self.assertIn('Chrome/',proc.wait_ready()['Browser'])
        finally:server.shutdown();server.server_close();worker.join(timeout=2)

    def test_cleanup_targets_only_owned_process_tree(self):
        proc=self.make_process()
        with patch.object(startup.sys,'platform','win32'),patch.object(startup.subprocess,'CREATE_NO_WINDOW',0,create=True), \
             patch.object(startup.subprocess,'run') as run:
            proc.close()
        self.assertEqual(run.call_args.args[0],['taskkill','/PID','45','/T','/F'])
        self.assertIsNone(proc.process)

    def test_already_exited_process_is_never_killed(self):
        proc=self.make_process();process=proc.process;process.poll.return_value=0
        with patch.object(startup.subprocess,'run') as run:proc.close()
        run.assert_not_called();process.terminate.assert_not_called()

    def test_native_messages_are_copied_to_main_log_on_exit_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc=self.make_process();proc.process.poll.return_value=0
            proc.console_log=Path(tmp)/'chrome_console.log'
            proc.console_log.write_text('Opening in existing browser session.\n',encoding='utf-8')
            with self.assertLogs('browser_startup',level='ERROR') as logs:
                with self.assertRaisesRegex(startup.BrowserStartupError,'передаче команды существующему сеансу'):
                    proc.wait_ready()
            self.assertTrue(any('Opening in existing browser session.' in item for item in logs.output))

    def test_failure_reports_current_profile_owner_without_closing_it(self):
        proc=self.make_process();proc.process.poll.return_value=0;proc.profile=Path('profile')
        with patch.object(startup,'profile_owners',return_value=[999]),patch.object(startup.subprocess,'run') as run:
            with self.assertRaisesRegex(startup.BrowserStartupError,'PID 999'):proc.wait_ready()
            proc.close()
        run.assert_not_called()

    def test_diagnostic_tail_is_bounded_and_redacts_api_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'chrome.log';path.write_text('Первая строка\nВторая\nTOKEN123\nПоследняя\n',encoding='utf-8')
            with patch.dict(os.environ,{'MOYSKLAD_TOKEN':'TOKEN123'}):text=startup.diagnostic_tail(path,max_lines=2)
            self.assertEqual(text,'[TOKEN]\nПоследняя')
            self.assertEqual(startup.diagnostic_tail(Path(tmp)/'missing'),'')


class SeleniumSessionTests(unittest.TestCase):
    def test_new_session_timeout_is_applied_then_restored(self):
        class BaseChrome:
            def start_session(self):self.observed=self.command_executor.client_config.timeout;return 'connected'
        chrome=types.ModuleType('selenium.webdriver');chrome.Chrome=BaseChrome
        service=types.ModuleType('selenium.webdriver.chrome.service');service.Service=MagicMock()
        spec=importlib.util.spec_from_file_location('selenium_session_test',Path(__file__).resolve().parents[1]/'selenium_session.py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{'selenium':types.ModuleType('selenium'),'selenium.webdriver':chrome,'selenium.webdriver.chrome.service':service}):
            spec.loader.exec_module(module)
        obj=module.ConnectedChrome();config=types.SimpleNamespace(timeout=120)
        obj.command_executor=types.SimpleNamespace(client_config=config)
        self.assertEqual(obj.start_session(),'connected');self.assertEqual(obj.observed,60);self.assertEqual(config.timeout,120)
        module.make_service(Path('driver.exe'),Path('driver.log'))
        self.assertEqual(service.Service.call_args.kwargs['log_output'],'driver.log')


if __name__=='__main__':unittest.main()
