"""Проверка подписи Telegram и общая серверная сессия сотрудника."""
import hashlib
import hmac
import json
import secrets
import re
import time
from urllib.parse import parse_qsl

from app.services.product_classification_service import require_classification_admin


def verify_init_data(raw: str, bot_token: str, *, now: int | None = None) -> int:
    if not isinstance(raw, str) or not 1 <= len(raw) <= 8192 or not bot_token:
        raise PermissionError("Нет данных Telegram")
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
    except ValueError as exc:
        raise PermissionError("Недопустимые данные Telegram") from exc
    fields = dict(pairs)
    if (len(fields) != len(pairs) or "auth_date" not in fields
            or not re.fullmatch(r"[a-f0-9]{64}", fields.get("hash", ""))
            or any("\n" in key or "\r" in key or "\n" in value or "\r" in value
                   for key, value in pairs)):
        raise PermissionError("Недопустимые данные Telegram")
    try:
        timestamp = int(fields["auth_date"])
        user = json.loads(fields["user"])
        actor = user["id"]
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise PermissionError("Нет данных сотрудника") from exc
    if type(actor) is not int or not 0 < actor < 2**63:
        raise PermissionError("Недопустимый ID сотрудника")
    current = int(time.time()) if now is None else now
    if not 0 <= current - timestamp <= 600:
        raise PermissionError("Время входа истекло")
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()) if key != "hash")
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(fields["hash"].encode(), expected.encode()):
        raise PermissionError("Недействительная подпись Telegram")
    require_classification_admin(actor)
    return actor


def verify_login_widget(data: dict, bot_token: str, *, now: int | None = None) -> int:
    """Telegram Login Widget: HMAC-SHA256, ключ SHA256(bot_token)."""
    optional = {"first_name": 256, "last_name": 256, "username": 64, "photo_url": 2048}
    required = {"id", "auth_date", "hash"}
    if (not bot_token or not isinstance(data, dict) or not required <= data.keys()
            or data.keys() - required - optional.keys()):
        raise PermissionError("Недопустимые данные Telegram")
    actor, timestamp, proof = data["id"], data["auth_date"], data["hash"]
    if (type(actor) is not int or not 0 < actor < 2**63 or type(timestamp) is not int
            or not isinstance(proof, str) or len(proof) != 64
            or any(c not in "0123456789abcdef" for c in proof)):
        raise PermissionError("Недопустимые данные Telegram")
    for key, limit in optional.items():
        if key in data and (not isinstance(data[key], str) or len(data[key]) > limit
                            or "\n" in data[key] or "\r" in data[key]):
            raise PermissionError("Недопустимые данные Telegram")
    current = int(time.time()) if now is None else now
    if not 0 <= current - timestamp <= 120:
        raise PermissionError("Время входа истекло")
    check = "\n".join(f"{key}={value}" for key, value in sorted(data.items()) if key != "hash")
    secret = hashlib.sha256(bot_token.encode()).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(proof, expected):
        raise PermissionError("Недействительная подпись Telegram")
    require_classification_admin(actor)
    return actor


class Sessions:
    def __init__(self):
        self.active: dict[str, tuple[int, float]] = {}
        self.local_ticket: str | None = None
        self.used_widget_proofs: dict[str, float] = {}
        self.used_init_proofs: dict[str, float] = {}

    def issue(self, actor: int, *, widget_proof: str | None = None, init_proof: str | None = None) -> str:
        require_classification_admin(actor)
        now = time.time()
        self.active = {key: value for key, value in self.active.items() if value[1] > now}
        self.used_widget_proofs = {key: until for key, until in self.used_widget_proofs.items() if until > now}
        self.used_init_proofs = {key: until for key, until in self.used_init_proofs.items() if until > now}
        if len(self.active) >= 512:
            raise PermissionError("Слишком много активных сессий; повторите позже")
        if widget_proof is not None and init_proof is not None:
            raise PermissionError("Некорректный способ входа")
        if init_proof is not None:
            if init_proof in self.used_init_proofs:
                raise PermissionError("Эта подпись уже использована. Откройте Mini App заново.")
            if len(self.used_init_proofs) >= 2048:
                raise PermissionError("Слишком много попыток входа; повторите позже")
            self.used_init_proofs[init_proof] = now + 601
        if widget_proof is not None:
            if widget_proof in self.used_widget_proofs:
                raise PermissionError("Эта подпись уже использована. Войдите заново.")
            if len(self.used_widget_proofs) >= 2048:
                raise PermissionError("Слишком много попыток входа; повторите позже")
            self.used_widget_proofs[widget_proof] = now + 121
        token = secrets.token_urlsafe(32)
        self.active[token] = actor, time.time() + 8 * 3600
        return token

    def revoke(self, token: str | None) -> None:
        self.active.pop(token or "", None)

    def get(self, token: str | None) -> int:
        value = self.active.get(token or "")
        if not value or value[1] <= time.time():
            self.active.pop(token or "", None)
            raise PermissionError("Войдите через Telegram заново")
        require_classification_admin(value[0])
        return value[0]
