"""Единая настройка логов: в консоль (INFO) и в файл logs/run_*.log (DEBUG).

В каждой строке видно, из какого модуля она пришла. Заодно print() из ваших модулей
(browser_manager, web_elements_handler, manual_script_control) перехватываются и тоже
получают метку модуля, при этом сами модули менять не нужно.
"""
import builtins
import logging
import sys
from datetime import datetime
from pathlib import Path

FMT = "%(asctime)s | %(levelname)-7s | %(name)-22s | %(message)s"
DATEFMT = "%H:%M:%S"
_original_print = builtins.print


def setup_logging(log_dir: str = "logs", console_level: int = logging.INFO,
                  capture_print: bool = True) -> Path:
    Path(log_dir).mkdir(parents=True,exist_ok=True)
    log_file = Path(log_dir) / f"run_{datetime.now():%Y%m%d_%H%M%S_%f}.log"

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for handler in root.handlers[:]:root.removeHandler(handler);handler.close()

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(FMT, DATEFMT))
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(console_level)
    ch.setFormatter(logging.Formatter(FMT, DATEFMT))
    root.addHandler(fh)
    root.addHandler(ch)

    # шумные сторонние библиотеки
    for noisy in ("urllib3", "selenium", "undetected_chromedriver", "WDM", "webdriver_manager", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    if capture_print:
        def logged_print(*args, **kwargs):
            if kwargs.get("file") not in (None, sys.stdout):
                return _original_print(*args, **kwargs)
            module = sys._getframe(1).f_globals.get("__name__", "?")
            if module == "__main__":
                main_file = getattr(sys.modules.get("__main__"), "__file__", None)
                module = Path(main_file).stem if main_file else "main"
            text = kwargs.get("sep", " ").join(str(a) for a in args)
            for line in (text.splitlines() or [""]):
                logging.getLogger(module).info(line)
        builtins.print = logged_print

    logging.getLogger("logging_setup").info("Лог-файл: %s", log_file.resolve())
    return log_file
