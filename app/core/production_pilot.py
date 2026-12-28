"""D7.1: allowlisted pilot, independent of router/FSM and local bot settings."""
from __future__ import annotations

from contextvars import ContextVar
import os

PILOT_ACTIVATION = "enable-pilot-polling"
PILOT_IDS_ENV = "ECZ_BOT_PILOT_IDS"
MAX_PILOT_IDS = 20

# Methods used by the existing bot. Anything new needs explicit review.
CHAT_METHODS = frozenset({
    "sendMessage", "sendPhoto", "sendMediaGroup", "sendDocument", "sendChatAction",
    "editMessageText", "editMessageCaption", "editMessageReplyMarkup", "deleteMessage",
})


class PilotWriteDenied(PermissionError):
    """Fixed diagnostic. No external operation was attempted."""


def guard_moysklad_write(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("ECZ_BOT_ACTIVATION") == PILOT_ACTIVATION:
        raise PilotWriteDenied("Создание контрагента в МойСклад отключено в пилотном режиме")


class PilotBoundary:
    """Filter incoming updates and constrain outgoing Bot API requests.

    No DB/FSM/router handler runs for denied updates (apart from aiogram's
    built-in in-memory context middleware). No rejection text is sent.
    """
    def __init__(self, ids):
        if (not isinstance(ids, frozenset) or not 1 <= len(ids) <= MAX_PILOT_IDS
                or any(type(i) is not int or not 0 < i < 2**63 for i in ids)):
            raise ValueError("Некорректный список пилотных участников")
        self.ids = ids
        self._query = ContextVar("ecz_pilot_query", default=None)

    def private(self, message, actor):
        chat = getattr(message, "chat", None)
        return (getattr(chat, "type", None) == "private"
                and type(getattr(chat, "id", None)) is int and chat.id == actor)

    def actor(self, event):
        user = getattr(event, "from_user", None)
        id_ = getattr(user, "id", None)
        if type(id_) is int and id_ in self.ids and getattr(user, "is_bot", None) is False:
            return id_
        return None

    def allowed_update(self, update):
        supported = [(kind, getattr(update, kind, None))
                     for kind in ("message", "callback_query", "inline_query")]
        supported = [(kind, event) for kind, event in supported if event is not None]
        if len(supported) != 1:
            return False, None
        kind, event = supported[0]
        actor = self.actor(event)
        if actor is None:
            return False, None
        if kind == "message":
            return self.private(event, actor), None
        id_ = getattr(event, "id", None)
        if not isinstance(id_, str) or not id_:
            return False, None
        if kind == "inline_query":
            # "sender" = the participant's own private chat, not a group or
            # another person's private chat. Missing context is denied.
            return getattr(event, "chat_type", None) == "sender", ("inline", id_)
        message = getattr(event, "message", None)
        if message is not None:
            return self.private(message, actor), ("callback", id_)
        # The existing inline callback opens a card ONLY in the actor's DM.
        data = getattr(event, "data", None)
        allowed = (bool(getattr(event, "inline_message_id", None))
                   and isinstance(data, str) and data.startswith("ux:inline:"))
        return allowed, ("callback", id_)

    async def __call__(self, handler, event, data):
        allowed, query = self.allowed_update(event)
        if not allowed:
            return None
        token = self._query.set(query)
        try:
            return await handler(event, data)
        finally:
            self._query.reset(token)

    def allowed_method(self, method):
        name = getattr(method, "__api_method__", None)
        if name in ("getMe", "getUpdates"):
            return True
        if name in CHAT_METHODS:
            chat = getattr(method, "chat_id", None)
            return type(chat) is int and chat in self.ids and not getattr(method, "inline_message_id", None)
        query = self._query.get()
        if name == "answerCallbackQuery":
            return query is not None and query == ("callback", getattr(method, "callback_query_id", None))
        if name == "answerInlineQuery":
            return (query is not None and query == ("inline", getattr(method, "inline_query_id", None))
                    and getattr(method, "is_personal", None) is True
                    and getattr(method, "cache_time", None) == 0)
        return False

    async def outgoing(self, make_request, bot, method):
        if not self.allowed_method(method):
            raise PermissionError("Telegram-операция запрещена в ограниченном пилоте")
        return await make_request(bot, method)
