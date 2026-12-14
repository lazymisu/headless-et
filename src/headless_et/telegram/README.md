# Telegram: registrar gastos por texto, foto o voz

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

Las fotos de recibos y las notas de voz siguen el mismo flujo de borrador y confirmación;
se leen en `headless_et.media` (ver `src/headless_et/media/README.md`) y el archivo se adjunta
al movimiento en Firefly al confirmar.

## Montaje

`headless_et.main` monta el router y crea el servicio en el `lifespan` (ver
`wiring.py`) solo si `TELEGRAM_BOT_TOKEN` y `TELEGRAM_WEBHOOK_SECRET` están definidos.
El ledger es `FireflyLedgerWriter`, que usa el cliente compartido de
`headless_et.firefly` (create-or-enrich). Si el gasto ya existe (por ejemplo, desde el
correo de la tarjeta) se enriquece con la evidencia de Telegram; si hay varios
candidatos parecidos, el bot pregunta «¿Es alguno de estos o es un gasto nuevo?».

Registrar el webhook (una vez):

```
curl "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" \
  --form-string "url=https://<host>/telegram/webhook" \
  --form-string "secret_token=$TELEGRAM_WEBHOOK_SECRET" \
  --form-string 'allowed_updates=["message","callback_query"]'
```

## Variables de entorno

Ver `.env.example`: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`,
`TELEGRAM_ALLOWED_CHAT_IDS` (vacío = nadie puede escribir), `TELEGRAM_DRAFT_TTL_SECONDS`,
`FIREFLY_SOURCE_ACCOUNT_ID`, `DEFAULT_CURRENCY` (por defecto `PEN`) y `TZ` para «hoy/ayer».
