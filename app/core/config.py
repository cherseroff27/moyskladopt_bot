from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path
from decimal import Decimal
from pydantic import Field

BASE_DIR = Path(__file__).resolve().parents[2]

class Settings(BaseSettings):
    DB_HOST: str
    DB_PORT: int
    DB_NAME: str
    DB_USER: str
    DB_PASSWORD: str
    bot_token: str | None = None
    admin_telegram_ids: str = ""
    moysklad_token: str | None = None
    # Ссылка на приложение задаётся владельцем, не выдумываем её. Только HTTPS.
    ecz_app_url: str | None = None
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
        return (
            f"postgresql+asyncpg://"
            f"{self.DB_USER}:{self.DB_PASSWORD}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
        )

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

settings = Settings()
