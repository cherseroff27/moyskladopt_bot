from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path
from decimal import Decimal
from pydantic import Field, SecretStr
from typing import Literal
from sqlalchemy.engine import URL

from app.core.app_links import ANDROID_APP_URL, IOS_APP_URL

BASE_DIR = Path(__file__).resolve().parents[2]

class Settings(BaseSettings):
    DB_HOST: str
    DB_PORT: int
    DB_NAME: str
    DB_USER: str
    DB_PASSWORD: str
    db_echo: bool = False
    bot_token: str | None = None
    admin_telegram_ids: str = ""
    classification_staff_ids: str = ""
    moysklad_token: str | None = None
    ecz_app_url_android: str | None = ANDROID_APP_URL
    product_thumbnail_base_url: str | None = None
    product_thumbnail_mode: Literal['local', 'remote'] = 'local'
    product_thumbnail_upload_token: SecretStr | None = None
    ecz_app_url_ios: str | None = IOS_APP_URL
    low_stock_drop_percent: int = Field(default=50, ge=1, le=99)
    low_stock_limit: Decimal = Field(default=Decimal("5"), gt=0)
    low_stock_limits_by_unit: dict[str, Decimal] = Field(default_factory=dict)
    low_stock_cooldown_hours: int = Field(default=24, ge=1, le=168)

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @property
    def database_url(self) -> str:
        return URL.create(
            "postgresql+asyncpg", username=self.DB_USER, password=self.DB_PASSWORD,
            host=self.DB_HOST, port=self.DB_PORT, database=self.DB_NAME,
        ).render_as_string(hide_password=False)

    @property
    def admin_ids(self) -> frozenset[int]:
        values = [
            value.strip()
            for value in self.admin_telegram_ids.split(",")
            if value.strip()
        ]

        try:
            return frozenset(int(value) for value in values)
        except ValueError as exc:
            raise ValueError(
                "ADMIN_TELEGRAM_IDS должен содержать "
                "числовые Telegram ID через запятую"
            ) from exc

    @property
    def classification_staff(self) -> frozenset[int]:
        try:
            ids = frozenset(int(part.strip()) for part in self.classification_staff_ids.split(",") if part.strip())
        except ValueError as exc:
            raise ValueError("CLASSIFICATION_STAFF_IDS: ожидаются числовые ID через запятую") from exc
        if any(value <= 0 or value >= 2**63 for value in ids):
            raise ValueError("CLASSIFICATION_STAFF_IDS: недопустимый ID")
        return ids

settings = Settings()
