"""Ручной вход в браузере: консоль и кнопка продолжения в GUI."""
from runtime_control import check_stop,StopRequested

class ManualScriptControl:
    @staticmethod
    def wait_for_user_input(massage='Ожидается ручное действие'):
        print(massage+'\nРучное действие: y — продолжить, n — остановить.',flush=True)
        while True:
            check_stop()
            try:answer=input().strip().lower()
            except EOFError:raise StopRequested('Канал ручного подтверждения закрыт')
            if answer=='y':return
            if answer=='n':raise StopRequested('Остановлено пользователем')
            print('Введите y или n.',flush=True)
