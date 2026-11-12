from aiogram.fsm.state import State, StatesGroup


class SupplyRequestStates(StatesGroup):
    product_name = State()
    quantity = State()
    comment = State()
    confirmation = State()


class SupplyRequestAdminStates(StatesGroup):
    decline_reason = State()
