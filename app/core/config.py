from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path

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