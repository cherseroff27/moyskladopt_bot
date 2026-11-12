"""Ввод запроса поиска — отдельный короткий диалог, не смешиваем с регистрацией."""
from aiogram.fsm.state import State, StatesGroup


class CatalogStates(StatesGroup):
    waiting_query = State()
