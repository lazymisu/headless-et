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

    # Agente conversacional (API de Claude). Sin clave, el bot solo usa el parser determinista.
    anthropic_api_key: str = ""
    agent_model: str = "claude-opus-5-5"
    agent_effort: str = "medium"
    agent_max_iterations: int = 8
    # Reintento automático en otro modelo si el principal declina por política.
    agent_fallbacks: bool = True
    agent_history_turns: int = 6
    agent_history_ttl_seconds: int = 7200
    # Archivo JSONL con las trazas de cada llamada al LLM. Vacío = solo logs.
    agent_trace_path: str = ""

    @property
    def agent_enabled(self) -> bool:
        return bool(self.anthropic_api_key)

    # Fotos de recibos: Claude (visión), con la misma clave. Sin clave, las fotos no se leen.
    receipt_model: str = "claude-opus-5-5"
    receipt_effort: str = "medium"

    # Notas de voz: "off", "openai" (Whisper en la API de OpenAI) o "local" (contenedor
    # whisper de docker-compose). Ambos hablan la misma API /audio/transcriptions.
    transcription_provider: str = "off"
    transcription_base_url: str = ""
    transcription_api_key: str = ""
    transcription_model: str = ""
    transcription_language: str = "es"

    # Auto-categorización: JSON opcional {"Categoría": ["palabra", ...]} que amplía las reglas.
    category_rules_file: str = ""

    # Avisos proactivos por Telegram (a los chats de TELEGRAM_ALLOWED_CHAT_IDS).
    alerts_enabled: bool = True
    alerts_interval_minutes: int = 60
    # Horas sin avisos, "inicio-fin" en hora local (22-8 = de 22:00 a 07:59). Vacío = siempre.
    alerts_quiet_hours: str = "22-8"
    alerts_max_per_day: int = 4
    alert_budget_thresholds: str = "80,100"
    alert_due_days_ahead: int = 3
    alert_large_amount: str = "500"
    alert_merchant_factor: str = "2.5"

    @property
    def transcription_config(self) -> tuple[str, str] | None:
        """(base_url, model) for the selected provider, or None if voice notes are off."""
        defaults = {
            "openai": ("https://api.openai.com/v1", "gpt-transcribe"),
            "local": ("http://whisper:8000/v1", "Systran/faster-whisper-small"),
        }
        provider = self.transcription_provider.strip().lower()
        if provider not in defaults:
            return None
        if provider == "openai" and not self.transcription_api_key:
            return None
        base_url, model = defaults[provider]
        return (self.transcription_base_url or base_url, self.transcription_model or model)

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_webhook_secret)


@lru_cache
def get_settings() -> Settings:
    return Settings()
