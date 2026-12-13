# Telegram: registrar gastos por texto

Flujo: mensaje de texto → parser determinista → borrador en Redis → botones
«Registrar / Cancelar» → escritura en el ledger (Firefly) solo tras confirmar.

- El monto siempre sale del texto del usuario (sin LLM).
- Evidencia: `external_id = telegram:<chat_id>:<message_id>`, tag `telegram`,
  y el texto original en las notas.
- Doble toque en «Registrar» escribe una sola vez (`GETDEL` en Redis).
- Si Firefly falla, el borrador vuelve a Redis y el botón sigue activo.
- Telegram reintenta webhooks: cada `update_id` se procesa una vez.
- Webhook protegido con `X-Telegram-Bot-Api-Secret-Token` y lista de chats
  permitidos (vacía = nadie puede escribir).

## Montaje

```python
from headless_et.telegram import TelegramSettings, build_telegram_router
from headless_et.telegram.bot_api import HttpBotApi
from headless_et.telegram.drafts import DraftStore
from headless_et.telegram.ledger import FireflyHttpLedger  # o el cliente compartido
from headless_et.telegram.service import TelegramExpenseService

s = TelegramSettings.from_env()
service = TelegramExpenseService(
    settings=s,
    bot=HttpBotApi(http, s.bot_token),
    drafts=DraftStore(redis, ttl_seconds=s.draft_ttl_seconds),
    ledger=FireflyHttpLedger(firefly_http, source_account_id=...),
)
app.include_router(build_telegram_router(service, webhook_secret=s.webhook_secret))
```

Registrar el webhook (una vez):

```
curl "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" \
  --form-string "url=https://<host>/telegram/webhook" \
  --form-string "secret_token=$TELEGRAM_WEBHOOK_SECRET" \
  --form-string 'allowed_updates=["message","callback_query"]'
```

## Variables de entorno

| Variable | Uso |
|---|---|
| `TELEGRAM_BOT_TOKEN` | token de BotFather |
| `TELEGRAM_WEBHOOK_SECRET` | secreto del header del webhook |
| `TELEGRAM_ALLOWED_CHAT_IDS` | ids separados por comas |
| `DEFAULT_CURRENCY` | moneda si el texto no la dice (por defecto `PEN`) |
| `TZ_USER` | zona horaria para «hoy/ayer» (por defecto `America/Lima`) |
| `TELEGRAM_DRAFT_TTL_SECONDS` | vida del borrador (por defecto 86400) |
