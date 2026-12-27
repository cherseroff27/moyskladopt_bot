"""Проверка Telegram initData и короткой серверной сессии сотрудника."""
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import parse_qsl

from app.services.product_classification_service import require_classification_admin


def verify_init_data(raw: str, bot_token: str, *, now: int | None = None) -> int:
    if not isinstance(raw, str) or not 1 <= len(raw) <= 8192 or not bot_token:
        raise PermissionError("Нет данных Telegram")
    pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
    fields = dict(pairs)
    if len(fields) != len(pairs) or "hash" not in fields or "auth_date" not in fields:
        raise PermissionError("Недопустимые данные Telegram")
    try:
        timestamp = int(fields["auth_date"])
        user = json.loads(fields["user"])
        actor = user["id"]
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise PermissionError("Нет данных сотрудника") from exc
    current = int(time.time()) if now is None else now
    if not 0 <= current - timestamp <= 600:
        raise PermissionError("Время входа истекло")
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()) if key != "hash")
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(fields["hash"], expected):
        raise PermissionError("Недействительная подпись Telegram")
    require_classification_admin(actor)
    return actor


class Sessions:
    def __init__(self):
        self.active: dict[str, tuple[int, float]] = {}
        self.local_ticket: str | None = None

    def issue(self, actor: int) -> str:
        require_classification_admin(actor)
        self.active = {key: value for key, value in self.active.items() if value[1] > time.time()}
        token = secrets.token_urlsafe(32)
        self.active[token] = actor, time.time() + 8 * 3600
        return token

    def get(self, token: str | None) -> int:
        value = self.active.get(token or "")
        if not value or value[1] <= time.time():
            raise PermissionError("Войдите через Telegram заново")
        require_classification_admin(value[0])
        return value[0]
