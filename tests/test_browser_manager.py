"""Проверка выбора локального ChromeDriver без сети и установленного Selenium."""
import importlib.util
import socket
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import URLError


class DriverCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.uc = types.ModuleType('undetected_chromedriver')
        self.uc.ChromeOptions = MagicMock()
        self.uc.Chrome = MagicMock()
        self.uc.find_chrome_executable = MagicMock(return_value=None)
        self.uc.Patcher = MagicMock()
        self.uc.Patcher.data_path=self.root/'uc-cache'
        common = types.ModuleType('selenium.common')
        common.WebDriverException = type('WebDriverException',(Exception,),{})
        spec = importlib.util.spec_from_file_location(
            'browser_manager_under_test',Path(__file__).resolve().parents[1]/'browser_manager.py')
        self.mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'undetected_chromedriver':self.uc,
                                      'selenium':types.ModuleType('selenium'),'selenium.common':common}):
            spec.loader.exec_module(self.mod)
        self.mod.BASE_DIR = self.root
        self.mod.DRIVERS_DIR = self.root/'drivers'
        self.manager = self.mod.BrowserManager(version_main=157)
        chrome=self.binary('chrome/chrome.exe')
        self.uc.find_chrome_executable.return_value=str(chrome)
        self.browser_process=MagicMock()
        self.browser_process.process.pid=4321
        self.browser_process.launch.return_value='127.0.0.1:23456'
        self.browser_process.wait_ready.return_value={'Browser':'Chrome/157.0.0.0'}
        self.browser_process.close.side_effect=lambda:setattr(self.browser_process,'process',None)
        self.process_patch=patch.object(self.mod,'ChromeProcess',return_value=self.browser_process)
        self.process_patch.start();self.addCleanup(self.process_patch.stop)
        self.manager.chrome_process=self.browser_process
        self.connect_patch=patch.object(self.mod.BrowserManager,'_connect',return_value=self.uc.Chrome.return_value)
        self.connect=self.connect_patch.start();self.addCleanup(self.connect_patch.stop)
        self.service_patch=patch.object(self.mod.BrowserManager,'_make_service',return_value=MagicMock())
        self.service=self.service_patch.start();self.addCleanup(self.service_patch.stop)
        self.env = patch.dict('os.environ',{'CHROMEDRIVER_PATH':''})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.manager.close_driver)

    def binary(self,name):
        path = self.root/name
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(b'cached driver')
        return path

    def test_compatible_local_driver_is_passed_explicitly(self):
        source = self.binary('wdm/chromedriver.exe')
        with patch.object(self.manager,'_cached_driver_candidates',return_value=[source]), \
             patch.object(self.manager,'_binary_version',return_value=157):
            driver = self.manager.initialize_webdriver()
        self.assertIs(driver,self.uc.Chrome.return_value)
        self.assertEqual(self.service.call_args.args[0],self.root/'drivers'/'chromedriver-157.exe')
        self.assertEqual(self.uc.Patcher.call_args.kwargs['executable_path'],str(self.root/'drivers'/'chromedriver-157.exe'))
        self.assertEqual(self.connect.call_args.args[1].debugger_address,'127.0.0.1:23456')
        self.uc.Chrome.assert_not_called()
        self.assertEqual(source.read_bytes(),b'cached driver')

    def test_wrong_major_is_skipped_in_favor_of_matching_driver(self):
        old = self.binary('old/chromedriver.exe')
        current = self.binary('current/chromedriver.exe')
        with patch.object(self.manager,'_cached_driver_candidates',return_value=[old,current]), \
             patch.object(self.manager,'_binary_version',side_effect=[156,157]):
            selected = self.manager._find_local_driver(157)
        self.assertEqual(selected,self.root/'drivers'/'chromedriver-157.exe')

    def test_explicit_wrong_version_does_not_download(self):
        self.manager.driver_path = self.binary('explicit/chromedriver.exe')
        with patch.object(self.manager,'_binary_version',return_value=156):
            with self.assertRaisesRegex(RuntimeError,'не соответствует'):
                self.manager._find_local_driver(157)
        self.uc.Chrome.assert_not_called()

    def test_successful_automatic_download_is_reused_on_next_run(self):
        downloaded = self.binary('downloaded/chromedriver.exe')
        self.uc.Patcher.return_value.executable_path = str(downloaded)
        with patch.object(self.mod.Path,'home',return_value=self.root), \
             patch.object(self.mod.BrowserManager,'_binary_version',return_value=157):
            self.assertIsNotNone(self.manager.initialize_webdriver())
            self.assertNotIn('executable_path',self.uc.Patcher.call_args.kwargs)
            second = self.mod.BrowserManager(version_main=157)
            self.addCleanup(second.close_driver)
            self.assertIsNotNone(second.initialize_webdriver())
        self.assertEqual(self.uc.Patcher.call_args.kwargs['executable_path'],
                         str(self.root/'drivers'/'chromedriver-157.exe'))

    def test_dns_failure_without_cache_is_reported(self):
        self.uc.Patcher.return_value.auto.side_effect = URLError(socket.gaierror(11001,'getaddrinfo failed'))
        with patch.object(self.manager,'_cached_driver_candidates',return_value=[]):
            self.assertIsNone(self.manager.initialize_webdriver())
        self.assertIn('getaddrinfo',self.manager.last_error)
        self.assertIsNone(self.manager.driver)

    def test_unknown_browser_version_does_not_choose_arbitrary_cache(self):
        with patch.object(self.manager,'_cached_driver_candidates') as scan:
            self.assertIsNone(self.manager._find_local_driver(None))
        scan.assert_not_called()

    def test_version_probe_is_local_and_bounded(self):
        result = types.SimpleNamespace(stdout='ChromeDriver 157.0.8103.10',stderr='')
        with patch.object(self.mod.subprocess,'run',return_value=result) as run:
            self.assertEqual(self.manager._binary_version('/driver with spaces',driver=True),157)
        self.assertEqual(run.call_args.args[0],['/driver with spaces','--version'])
        self.assertEqual(run.call_args.kwargs['timeout'],5)
        self.assertNotIn('shell',run.call_args.kwargs)

    def test_missing_explicit_path_does_not_fall_back_to_network(self):
        self.manager.driver_path = self.root/'missing.exe'
        with self.assertRaises(FileNotFoundError):
            self.manager._find_local_driver(157)
        self.uc.Chrome.assert_not_called()

    def test_gui_receives_pid_of_created_browser_and_close_event(self):
        with patch.object(self.manager,'_find_local_driver',return_value=self.root/'driver.exe'), \
             patch.object(self.mod,'emit_event') as event:
            self.manager.initialize_webdriver();self.manager.close_driver()
        self.assertEqual(event.call_args_list,[unittest.mock.call('browser_ready',pid=4321),
                                               unittest.mock.call('browser_closed')])

    def test_failed_devtools_does_not_create_a_webdriver_session(self):
        self.browser_process.wait_ready.side_effect=RuntimeError('Chrome not reachable')
        with patch.object(self.manager,'_find_local_driver',return_value=self.root/'driver.exe'):
            self.assertIsNone(self.manager.initialize_webdriver())
        self.connect.assert_not_called();self.browser_process.close.assert_called_once()
        self.assertIn('Chrome not reachable',self.manager.last_error)

    def test_stop_during_startup_closes_only_created_browser(self):
        from runtime_control import StopRequested
        self.browser_process.wait_ready.side_effect=StopRequested('stop')
        with patch.object(self.manager,'_find_local_driver',return_value=self.root/'driver.exe'):
            with self.assertRaises(StopRequested):self.manager.initialize_webdriver()
        self.browser_process.close.assert_called_once();self.connect.assert_not_called()


if __name__ == '__main__':
    unittest.main()
