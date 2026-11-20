"""Запуск Chrome с приоритетом совместимого локального ChromeDriver."""
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from app_config import timing
from gui_events import emit_event
from browser_startup import ChromeProcess

import undetected_chromedriver as uc
from selenium.common import WebDriverException

log = logging.getLogger('browser_manager')
BASE_DIR = Path(__file__).resolve().parent
DRIVERS_DIR = BASE_DIR / 'drivers'
DRIVER_NAME = re.compile(r'(?:undetected_)?chromedriver(?:-\d+)?(?:\.exe)?', re.I)


class BrowserManager:
    def __init__(self, proxy_extension_manager=None, user_agent=None, extension_path=None,
                 driver_path=None, version_main=None):
        self.driver = None
        self.last_error = ''
        self.version_main = version_main
        self.driver_path = driver_path
        self.user_agent = user_agent
        self.extension_path = extension_path
        self.proxy_extension_manager = proxy_extension_manager
        self.chrome_process = ChromeProcess()
        self.service = None
        self.patcher = None
        self._temp_profile = None

    @staticmethod
    def _make_service(path,log_path):
        from selenium_session import make_service
        return make_service(path,log_path)

    @staticmethod
    def _connect(service,options):
        from selenium_session import connect
        return connect(service,options)

    def _prepare_driver(self,major,local_driver):
        kwargs={'version_main':major}
        if local_driver is not None:kwargs['executable_path']=str(local_driver)
        self.patcher=uc.Patcher(**kwargs)
        self.patcher.auto()
        if local_driver is not None:return Path(local_driver)
        downloaded=Path(self.patcher.executable_path)
        actual=self._binary_version(downloaded,driver=True) or major
        if actual is None:raise RuntimeError('Не удалось определить версию загруженного ChromeDriver')
        cached=self._cache_driver(downloaded,actual)
        log.info('Драйвер сохранён для следующих запусков: %s',cached)
        return cached

    @staticmethod
    def _binary_version(path, driver=False):
        """Локальная проверка --version без shell и сетевых запросов."""
        try:
            result = subprocess.run(
                [str(path), '--version'], capture_output=True, text=True,
                encoding='utf-8', errors='replace', timeout=timing('driver_probe_timeout',5), check=True,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0,
            )
            output = result.stdout + result.stderr
            pattern = r'\bChromeDriver\s+(\d+)\.' if driver else r'\b(\d+)\.\d+\.'
            match = re.search(pattern, output, re.I)
            return int(match.group(1)) if match else None
        except (OSError, subprocess.SubprocessError):
            return None

    @staticmethod
    def _cached_driver_candidates():
        roots = [DRIVERS_DIR, Path.home() / '.wdm', BASE_DIR / '.wdm',
                 Path.home() / '.cache' / 'selenium' / 'chromedriver']
        patcher_cache = getattr(getattr(uc, 'Patcher', None), 'data_path', None)
        if patcher_cache:
            roots.insert(1, Path(patcher_cache))
        found, seen = [], set()
        for root in roots:
            if not root.is_dir():
                continue
            try:
                candidates = sorted(root.rglob('*chromedriver*'),
                                    key=lambda p: p.stat().st_mtime, reverse=True)
                for path in candidates:
                    if path.is_file() and DRIVER_NAME.fullmatch(path.name):
                        path = path.resolve()
                        if path not in seen:
                            seen.add(path)
                            found.append(path)
            except OSError as exc:
                log.debug('Не удалось прочитать кэш %s: %s', root, exc)
        return found

    @staticmethod
    def _cache_driver(path, major):
        """Патчим только собственную копию, не изменяя общий кэш других программ."""
        path = Path(path).resolve()
        suffix = '.exe' if path.suffix.lower() == '.exe' else ''
        target = DRIVERS_DIR / f'chromedriver-{major}{suffix}'
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() != path:
            shutil.copy2(path, target)
        return target.resolve()

    def _find_local_driver(self, chrome_major):
        explicit = self.driver_path or os.environ.get('CHROMEDRIVER_PATH')
        if explicit:
            path = Path(explicit).expanduser()
            if not path.is_absolute():
                path = BASE_DIR / path
            if not path.is_file():
                raise FileNotFoundError(f'Указанный ChromeDriver не найден: {path}')
            major = self._binary_version(path, driver=True)
            if major is None:
                raise RuntimeError(f'Не удалось проверить версию указанного ChromeDriver: {path}')
            if chrome_major is not None and major != chrome_major:
                raise RuntimeError(f'ChromeDriver {major} не соответствует Chrome {chrome_major}: {path}')
            return self._cache_driver(path, major)
        if chrome_major is None:
            log.warning('Версия Chrome не определена: совместимость локального кэша не подтверждена')
            return None
        for path in self._cached_driver_candidates():
            major = self._binary_version(path, driver=True)
            if major == chrome_major:
                log.info('Найден совместимый локальный ChromeDriver %d: %s', major, path)
                return self._cache_driver(path, major)
            log.debug('Пропускаю драйвер %s: версия %s, нужен Chrome %s', path, major, chrome_major)
        return None

    def initialize_webdriver(self, browser_profiles_dir=None, profile_name=None,
                             use_profile_folder=False, use_inject_extension=False,
                             use_proxy_extension=False, use_stealth=False):
        self.last_error = ''
        try:
            if use_profile_folder and (not browser_profiles_dir or not profile_name):
                raise ValueError('Для профиля необходимы browser_profiles_dir и profile_name')
            chrome_major = int(self.version_main) if self.version_main is not None else self.detect_chrome_major()
            local_driver = self._find_local_driver(chrome_major)
            options = uc.ChromeOptions()
            if use_profile_folder:
                profiles = Path(browser_profiles_dir).expanduser()
                if not profiles.is_absolute():
                    profiles = BASE_DIR / profiles
                profile_dir = profiles / profile_name
                self.get_profile_directory(profile_dir)
            else:
                self._temp_profile=tempfile.TemporaryDirectory(prefix='ecz_chrome_')
                profile_dir=Path(self._temp_profile.name)
            options.add_argument(f'--user-data-dir={profile_dir.resolve()}')
            if not use_proxy_extension and not use_inject_extension:
                options.add_argument('--disable-extensions')
            if use_proxy_extension and self.proxy_extension_manager is not None:
                options.add_extension(self.proxy_extension_manager.create_extension())
            if use_inject_extension:
                options.add_extension(self.extension_path)
            if self.user_agent is not None:
                options.add_argument(f'--user-agent={self.user_agent}')
            options.page_load_strategy = 'normal'
            options.ignore_local_proxy_environment_variables()
            for argument in ('--start-maximized', '--no-sandbox', '--disable-gpu',
                             '--disable-dev-shm-usage', '--disable-notifications',
                             '--disable-popup-blocking', '--disable-blink-features=AutomationControlled'):
                options.add_argument(argument)
            if local_driver is not None:
                log.info('Использую локальный драйвер без автозагрузки: %s', local_driver)
            else:
                log.info('Совместимого локального драйвера нет; UC попробует скачать его. Требуется доступ к серверам загрузки.')
            executable=uc.find_chrome_executable()
            if not executable or not Path(executable).is_file():raise FileNotFoundError('Не найден исполняемый файл Chrome')
            options.binary_location=executable
            logs=BASE_DIR/'logs';logs.mkdir(parents=True,exist_ok=True)
            stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f')
            chrome_log=logs/f'chrome_startup_{stamp}.log'
            console_log=logs/f'chrome_console_{stamp}.log'
            driver_log=logs/f'chromedriver_{stamp}.log'
            options.debugger_address=self.chrome_process.launch(executable,list(options.arguments),profile_dir.resolve(),chrome_log,console_log)
            browser_info=self.chrome_process.wait_ready()
            actual_match=re.search(r'(?:Chrome|Chromium)/(\d+)\.',browser_info.get('Browser',''))
            if actual_match and int(actual_match.group(1))!=chrome_major:
                chrome_major=int(actual_match.group(1))
                log.warning('Версия запущенного Chrome отличается от реестра; выбираю драйвер для Chrome %d.',chrome_major)
                local_driver=self._find_local_driver(chrome_major)
            driver_path=self._prepare_driver(chrome_major,local_driver)
            self.service=self._make_service(driver_path,driver_log)
            log.info('Chrome готов. Подключаю ChromeDriver; таймаут сессии %g с. Лог: %s',
                     timing('driver_session_timeout',60),driver_log)
            self.driver=self._connect(self.service,options)
            self.driver.browser_pid=self.chrome_process.process.pid
            emit_event('browser_ready',pid=self.driver.browser_pid)
            log.info('WebDriver создан; Chrome PID %d; готов к обработке товаров.',self.driver.browser_pid)
            if use_stealth:
                from selenium_stealth import stealth
                stealth(driver=self.driver, languages=['ru-RU', 'ru', 'en-US', 'en'],
                        vendor='Google Inc.', platform='Win32', webgl_vendor='Intel Inc.',
                        renderer='Intel Iris OpenGL Engine', fix_hairline=True,
                        run_on_insecure_origins=True, disable_webrtc=True)
            self.driver.execute_cdp_cmd('Page.addScriptToEvaluateOnNewDocument', {
                'source': '''
                    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Array;
                    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Promise;
                    delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;
                '''
            })
            return self.driver
        except BaseException as exc:
            if not isinstance(exc,Exception):
                self.close_driver();raise
            self.last_error = f'{type(exc).__name__}: {exc}'
            if 'getaddrinfo' in str(exc).lower() or '11001' in str(exc):
                log.error('Ошибка разрешения сетевого имени (DNS) при запуске Chrome. '
                          'Совместимый локальный драйвер использовать не удалось. '
                          'Проверьте соединение либо укажите путь CHROMEDRIVER_PATH к драйверу вашей версии Chrome.')
            log.exception('Браузер не создан: %s', self.last_error)
            self.close_driver()
            return None

    @staticmethod
    def detect_chrome_major():
        try:
            import winreg
        except ImportError:
            winreg = None
        if winreg is not None:
            keys = ((winreg.HKEY_CURRENT_USER, r'Software\Google\Chrome\BLBeacon'),
                    (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Google\Chrome\BLBeacon'),
                    (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Google\Chrome\BLBeacon'))
            for root, path in keys:
                try:
                    with winreg.OpenKey(root, path) as key:
                        major = int(winreg.QueryValueEx(key, 'version')[0].split('.')[0])
                        log.info('Найден Chrome версии %d', major)
                        return major
                except (OSError, ValueError):
                    continue
        executable = uc.find_chrome_executable()
        major = BrowserManager._binary_version(executable) if executable else None
        if major is not None:
            log.info('Найден Chrome версии %d', major)
        return major

    @staticmethod
    def get_profile_directory(profile_dir):
        profile = Path(profile_dir)
        profile.mkdir(parents=True, exist_ok=True)
        log.info('Профиль браузера: %s', profile.resolve())
        return str(profile)

    def close_driver(self):
        driver=self.driver;self.driver=None
        had_browser=self.chrome_process.process is not None
        try:
            if driver is not None:
                try:driver.quit()
                except Exception as exc:log.warning('Ошибка закрытия WebDriver: %s',exc)
        finally:
            try:
                if self.service is not None:
                    try:self.service.stop()
                    except Exception as exc:log.warning('Ошибка закрытия службы ChromeDriver: %s',exc)
            finally:
                self.service=None
                self.chrome_process.close()
                if self._temp_profile is not None:
                    try:self._temp_profile.cleanup()
                    except OSError:log.warning('Временный профиль ещё занят Chrome: %s',self._temp_profile.name)
                    self._temp_profile=None
                if had_browser:emit_event('browser_closed')
