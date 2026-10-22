
from aiogram.fsm.state import State, StatesGroup


class RegistrationStates(StatesGroup):
    full_name = State()
    phone = State()
    business_type = State()
    organization_name = State()
    confirmation = State()
