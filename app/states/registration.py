from aiogram.fsm.state import State, StatesGroup

from aiogram.types import (
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)


class RegistrationStates(StatesGroup):
    full_name = State()
    phone = State()
    business_type = State()
    organization_name = State()
    confirmation = State()
