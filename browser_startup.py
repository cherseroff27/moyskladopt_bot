"""Явный запуск собственного Chrome и проверка DevTools до подключения WebDriver."""
import json
import ctypes
import locale
import logging
import ntpath
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import build_opener,ProxyHandler,Request
from urllib.error import URLError
from urllib.parse import urlparse

from app_config import timing
from runtime_control import check_stop,interruptible_sleep

log=logging.getLogger('browser_startup')


class BrowserStartupError(RuntimeError):pass


def singleton_profile_owner(profile,user32=None):
    """Chromium именует message-only окно полным путём user-data-dir."""
    if sys.platform!='win32' and user32 is None:return None
    try:
        from ctypes import wintypes as w
        api=user32 if user32 is not None else ctypes.WinDLL('user32',use_last_error=True)
        find=api.FindWindowExW;find.argtypes=[w.HWND,w.HWND,w.LPCWSTR,w.LPCWSTR];find.restype=w.HWND
        get_pid=api.GetWindowThreadProcessId;get_pid.argtypes=[w.HWND,ctypes.POINTER(w.DWORD)];get_pid.restype=w.DWORD
        hwnd=find(w.HWND(-3),None,'Chrome_MessageWindow',str(profile))
        if hwnd:
            pid=w.DWORD();get_pid(hwnd,ctypes.byref(pid))
            return pid.value or None
    except (AttributeError,OSError):log.debug('Проверка служебного окна профиля недоступна',exc_info=True)
    return None


def diagnostic_tail(path,max_bytes=16384,max_lines=12):
    if path is None:return ''
    path=Path(path)
    try:
        with path.open('rb') as stream:
            size=stream.seek(0,2);offset=max(0,size-max_bytes);stream.seek(offset);data=stream.read(max_bytes)
        if offset and b'\n' in data:data=data.split(b'\n',1)[1]
        try:text=data.decode('utf-8-sig')
        except UnicodeDecodeError:text=data.decode(locale.getpreferredencoding(False),errors='replace')
        token=os.environ.get('MOYSKLAD_TOKEN')
        if token:text=text.replace(token,'[TOKEN]')
        return '\n'.join(line[:1200] for line in text.splitlines()[-max_lines:] if line.strip())
    except OSError:return ''


def command_profile(command):
    pattern=r'"--user-data-dir=([^"]+)"|--user-data-dir=(?:"([^"]+)"|([^\s"]+))|--user-data-dir\s+(?:"([^"]+)"|([^\s"]+))'
    match=re.search(pattern,command or '',re.I)
    if not match:return None
    value=next(value for value in match.groups() if value is not None)
    return ntpath.normcase(ntpath.normpath(value))


def profile_owners(profile):
    """Проверка только Chrome с тем же user-data-dir; чужие процессы не закрываем."""
    if sys.platform!='win32':return []
    owner=singleton_profile_owner(profile)
    if owner:
        log.info('Служебное окно Chrome подтверждает занятость профиля: PID %d',owner)
        return [owner]
    script="[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false); Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
    try:
        result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',script],
                              capture_output=True,text=True,encoding='utf-8',errors='replace',
                              timeout=timing('profile_probe_timeout',5),check=True,
                              creationflags=subprocess.CREATE_NO_WINDOW)
        rows=json.loads(result.stdout) if result.stdout.strip() else []
        if isinstance(rows,dict):rows=[rows]
        wanted=ntpath.normcase(ntpath.normpath(str(profile)))
        return [int(row['ProcessId']) for row in rows if isinstance(row,dict)
                and command_profile(row.get('CommandLine'))==wanted]
    except (OSError,ValueError,KeyError,subprocess.SubprocessError):
        log.warning('Не удалось проверить занятость профиля через Windows; готовность Chrome будет проверена при запуске.')
        return []


def free_debug_port():
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1',0));return sock.getsockname()[1]


class ChromeProcess:
    def __init__(self):
        self.process=None;self.console=None;self.address=None
        self.profile=None;self.chrome_log=None;self.console_log=None

    def _fail(self,message):
        chunks=[]
        for path in (self.chrome_log,self.console_log):
            text=diagnostic_tail(path)
            if text:
                chunks.append(text)
                for line in text.splitlines():log.error('Chrome [%s]: %s',Path(path).name,line)
            elif path:log.info('Диагностический файл Chrome отсутствует, пуст или ещё недоступен: %s',path)
        combined='\n'.join(chunks).casefold()
        if 'opening in existing browser session' in combined or 'в существующем сеансе браузера' in combined:
            message+=' Chrome сообщил о передаче команды существующему сеансу. Закройте прежнее окно с рабочим профилем и повторите проверку.'
        elif self.profile:
            others=[pid for pid in profile_owners(self.profile) if self.process is None or pid!=self.process.pid]
            if others:message+=f' Сейчас этот профиль использует Chrome PID {", ".join(map(str,others))}. Закройте его штатно.'
        raise BrowserStartupError(message)

    def launch(self,executable,arguments,profile,chrome_log,console_log):
        self.profile=Path(profile);self.chrome_log=Path(chrome_log);self.console_log=Path(console_log)
        owners=profile_owners(profile)
        if owners:
            raise BrowserStartupError(f'Профиль уже используется Chrome (PID {", ".join(map(str,owners))}). '
                                      'Закройте прежнее окно автоматизации и повторите запуск. Профиль не удаляйте.')
        check_stop()
        port=free_debug_port();self.address=f'127.0.0.1:{port}'
        chrome_log=Path(chrome_log);chrome_log.parent.mkdir(parents=True,exist_ok=True)
        self.console=Path(console_log).open('ab',buffering=0)
        env=os.environ.copy();env['CHROME_LOG_FILE']=str(chrome_log)
        # Отдельные stdin/stdout/stderr: Chrome не наследует каналы GUI → worker.
        args=[str(executable),*arguments,f'--remote-debugging-port={port}',
              '--remote-debugging-address=127.0.0.1','--enable-logging',
              '--no-first-run','--no-default-browser-check','about:blank']
        log.info('Запускаю Chrome напрямую: %s',executable)
        log.info('Диагностика Chrome: %s; вывод процесса: %s',chrome_log,console_log)
        try:
            self.process=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=self.console,stderr=self.console,
                                          close_fds=True,env=env)
        except BaseException:
            self.console.close();self.console=None;raise
        log.info('Chrome создан: PID %d; проверяю DevTools %s',self.process.pid,self.address)
        return self.address

    def wait_ready(self):
        if self.process is None:raise BrowserStartupError('Процесс Chrome не запущен')
        opener=build_opener(ProxyHandler({})) # localhost не должен уходить в HTTP_PROXY
        started=time.monotonic();last_report=started
        limit=timing('chrome_start_timeout',60)
        while time.monotonic()-started<limit:
            check_stop()
            code=self.process.poll()
            if code is not None:
                self._fail(f'Chrome завершился до открытия DevTools (код {code}). '
                           'Причина определяется по сообщениям Chrome выше. Для сравнения используйте «Проверить с чистым профилем».')
            try:
                remaining=max(.05,limit-(time.monotonic()-started))
                with opener.open(Request(f'http://{self.address}/json/version'),
                                 timeout=min(timing('chrome_debug_timeout',1),remaining)) as response:
                    payload=json.loads(response.read(65536).decode('utf-8'))
                endpoint=urlparse(payload.get('webSocketDebuggerUrl','')) if isinstance(payload,dict) else None
                if (isinstance(payload,dict) and payload.get('Browser') and endpoint
                    and endpoint.scheme=='ws' and endpoint.hostname in {'127.0.0.1','localhost'}
                    and endpoint.port==int(self.address.rsplit(':',1)[1])):
                    log.info('DevTools Chrome готов за %.1f с; %s',time.monotonic()-started,payload['Browser'])
                    return payload
            except (OSError,URLError,ValueError):pass
            now=time.monotonic()
            if now-last_report>=timing('chrome_start_log_every',5):
                log.info('Ожидаю DevTools Chrome: %.0f/%g с; PID %d; процесс работает; адрес %s',
                         now-started,limit,self.process.pid,self.address);last_report=now
            interruptible_sleep(min(timing('chrome_start_poll',.5),max(0,limit-(time.monotonic()-started))))
        self._fail(f'Chrome не открыл DevTools {self.address} за {limit:g} с. Запрос в ChatGPT не отправлялся.')

    def close(self):
        process=self.process
        try:
            if process is not None and process.poll() is None:
                if sys.platform=='win32':
                    # Только PID, созданный этим объектом, и его дочерние процессы.
                    try:subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'],capture_output=True,
                                       timeout=timing('browser_close_timeout',5),creationflags=subprocess.CREATE_NO_WINDOW)
                    except (OSError,subprocess.SubprocessError):process.terminate()
                else:process.terminate()
                try:process.wait(timeout=timing('browser_close_timeout',5))
                except subprocess.TimeoutExpired:
                    process.kill();process.wait(timeout=timing('browser_close_timeout',5))
        except (OSError,subprocess.SubprocessError) as exc:
            log.warning('Собственный процесс Chrome не завершился штатно: %s',exc)
        finally:
            self.process=None
            if self.console is not None:self.console.close();self.console=None
