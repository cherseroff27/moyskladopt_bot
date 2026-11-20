"""Лог GUI, живой вывод в очередь Tk и сохранение stdout/stderr рабочего процесса."""
import logging
import sys
import threading
from datetime import datetime
from pathlib import Path

FMT='%(asctime)s | %(levelname)-7s | %(name)-22s | %(message)s'


class DisplayFormatter(logging.Formatter):
    def format(self,record):
        # Строки worker уже имеют собственные время/уровень/имя модуля.
        return record.getMessage() if record.name=='ecz.worker' else super().format(record)


class EventHandler(logging.Handler):
    def __init__(self,events):super().__init__(logging.INFO);self.events=events
    def emit(self,record):
        try:self.events.put(('line',self.format(record)+'\n'))
        except Exception:self.handleError(record)


def setup_gui_logging(events,log_dir):
    folder=Path(log_dir);folder.mkdir(parents=True,exist_ok=True)
    path=folder/f'gui_{datetime.now():%Y%m%d_%H%M%S_%f}.log'
    logger=logging.getLogger('ecz');logger.setLevel(logging.DEBUG);logger.propagate=False
    for handler in logger.handlers[:]:logger.removeHandler(handler);handler.close()
    formatter=DisplayFormatter(FMT,'%H:%M:%S')
    disk=logging.FileHandler(path,encoding='utf-8');disk.setLevel(logging.DEBUG);disk.setFormatter(formatter)
    screen=EventHandler(events);screen.setFormatter(formatter)
    logger.addHandler(disk);logger.addHandler(screen)
    return path


def install_exception_hooks():
    def uncaught(kind,value,tb):
        logging.getLogger('ecz.gui').critical('Необработанная ошибка приложения',exc_info=(kind,value,tb))
    sys.excepthook=uncaught
    def thread_error(args):
        logging.getLogger('ecz.gui').error('Ошибка фонового потока',exc_info=(args.exc_type,args.exc_value,args.exc_traceback))
    threading.excepthook=thread_error


def close_gui_logging():
    logger=logging.getLogger('ecz')
    for handler in logger.handlers[:]:logger.removeHandler(handler);handler.close()
