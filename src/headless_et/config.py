"""Configuración del servicio, leída de variables de entorno (o de .env)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "local"
    log_level: str = "info"

    firefly_url: str = "http://firefly:8080"
    firefly_token: str = ""

    redis_url: str = "redis://redis:6379/0"

    # Zona horaria del usuario: define qué es «hoy» y «ayer» al registrar gastos.
    tz: str = "America/Lima"
    default_currency: str = "PEN"

    # Cuenta de activo de Firefly desde la que salen los gastos registrados por chat.
    firefly_source_account_id: str = ""

    # Telegram. Si falta el token o el secreto, el webhook no se monta.
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""
    # Ids de chat separados por comas. Vacío = nadie puede registrar gastos.
    telegram_allowed_chat_ids: str = ""
    telegram_draft_ttl_seconds: int = 86400

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_webhook_secret)


@lru_cache
def get_settings() -> Settings:
    return Settings()
