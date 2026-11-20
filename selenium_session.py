"""Подключение Selenium к уже готовому Chrome с ограничением NEW_SESSION."""
from selenium.webdriver import Chrome
from selenium.webdriver.chrome.service import Service
from app_config import timing


class ConnectedChrome(Chrome):
    def start_session(self,*args,**kwargs):
        config=self.command_executor.client_config
        previous=config.timeout;config.timeout=timing('driver_session_timeout',60)
        try:return super().start_session(*args,**kwargs)
        finally:config.timeout=previous


def make_service(driver_path,log_path):
    return Service(executable_path=str(driver_path),log_output=str(log_path),
                   service_args=['--log-level=WARNING'])


def connect(service,options):return ConnectedChrome(service=service,options=options)
