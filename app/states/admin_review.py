from aiogram.fsm.state import State, StatesGroup


class AdminReviewStates(StatesGroup):
    verification_method = State()
    verification_comment = State()
    final_confirmation = State()
    rejection_reason = State()
    rejection_confirmation = State()
