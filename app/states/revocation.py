from aiogram.fsm.state import State, StatesGroup


class RevocationStates(StatesGroup):
    reason = State()
    confirmation = State()