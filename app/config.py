from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Hardcover tokens and Nuvio profile IDs are per-member now; the matching Settings
# fields only seed the default member on first startup.
SERVICE_FIELDS = (
    "komga_url", "komga_api_key", "nuvio_email", "nuvio_password",
    "nuvio_api_key", "ntfy_url", "ntfy_token", "quip_engine_url", "tastedive_api_key", "tmdb_api_key", "steam_api_key",
    "digest_enabled", "digest_day", "digest_time",
)
DIGEST_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
SECRET_FIELDS = frozenset(("komga_api_key", "nuvio_password", "nuvio_api_key", "ntfy_token",
                           "tastedive_api_key", "tmdb_api_key", "steam_api_key"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    tz: str = "Europe/London"
    database_path: str = "/data/media-pulse.sqlite3"
    hardcover_token: SecretStr = SecretStr("")
    komga_url: str = ""
    komga_api_key: SecretStr = SecretStr("")
    nuvio_email: str = ""
    nuvio_password: SecretStr = SecretStr("")
    nuvio_api_key: SecretStr = SecretStr("")
    nuvio_profile_id: int = Field(default=1, ge=0)
    ntfy_url: str = ""
    ntfy_token: SecretStr = SecretStr("")
    quip_engine_url: str = ""
    tastedive_api_key: SecretStr = SecretStr("")
    tmdb_api_key: SecretStr = SecretStr("")
    steam_api_key: SecretStr = SecretStr("")
    digest_enabled: str = "1"
    digest_day: str = "sun"
    digest_time: str = "19:00"

    @field_validator("tz")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @property
    def komga_enabled(self) -> bool:
        return bool(self.komga_url and self.komga_api_key.get_secret_value())

    @property
    def nuvio_enabled(self) -> bool:
        return bool(self.nuvio_email and self.nuvio_password.get_secret_value() and self.nuvio_api_key.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()
