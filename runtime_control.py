"""Кооперативная остановка: GUI создаёт флаг, длительные циклы его проверяют."""
import time
from pathlib import Path

class StopRequested(BaseException):
    pass

_stop_path=None

def configure_stop(path=None):
    global _stop_path
    _stop_path=Path(path) if path else None

def check_stop():
    if _stop_path is not None and _stop_path.exists():
        raise StopRequested('Остановка по запросу пользователя')

def interruptible_sleep(seconds):
    deadline=time.monotonic()+max(0,seconds)
    while True:
        check_stop()
        remaining=deadline-time.monotonic()
        if remaining<=0:return
        time.sleep(min(0.2,remaining))

class RunLock:
    """Блокировка второго параллельного запуска, автоматически снимаемая ОС."""
    def __init__(self,path):self.path=Path(path);self.stream=None
    def __enter__(self):
        import os
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.stream=self.path.open('a+b')
        self.stream.seek(0);self.stream.write(b'0');self.stream.flush();self.stream.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self.stream.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            self.stream.close();self.stream=None
            raise RuntimeError('В этой папке проекта уже выполняется другой запуск') from None
        return self
    def __exit__(self,*args):
        if self.stream is not None:self.stream.close();self.stream=None
