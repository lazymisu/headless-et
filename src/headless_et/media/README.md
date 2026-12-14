# Fotos de recibos y notas de voz

Este módulo convierte un archivo de Telegram en la misma propuesta de gasto que produce el
parser de texto. Nada aquí escribe en el ledger: el flujo de Telegram muestra un borrador y
solo registra cuando el usuario toca «Registrar».

```
foto  → descarga (Bot API) → Claude visión (salida estructurada) → check_receipt → borrador
voz   → descarga (Bot API) → Whisper (/audio/transcriptions) → parse_expense → borrador
confirmar → Firefly (create-or-enrich) → adjunta la foto/audio al movimiento
```

## Recibos (`receipts.py`)

- Modelo: `claude-opus-5-5` (`RECEIPT_MODEL`), con `effort` configurable (`RECEIPT_EFFORT`) y
  *fallback* del lado del servidor si un clasificador de seguridad rechaza la petición.
- El modelo solo **lee**: devuelve los importes como texto (`"23.60"`), y `check_receipt` los
  parsea de forma estricta. Ninguna cifra se corrige ni se calcula con el LLM.
- Validaciones que se muestran al usuario como ⚠️ en el borrador:
  - subtotal + impuestos + propina − descuento ≠ total,
  - la suma de los ítems no coincide con el subtotal ni con el total,
  - fecha ilegible (usa hoy), futura (usa hoy) o de hace más de un año,
  - moneda ilegible (usa `DEFAULT_CURRENCY`), total marcado como difícil de leer.
- Sin total legible, o si no es un recibo, no hay borrador: el bot pide otra foto.
- La leyenda (caption) de la foto se usa como descripción y como pista para el modelo.

## Notas de voz (`transcription.py`)

Un único cliente para cualquier servidor compatible con `POST /v1/audio/transcriptions`:

| `TRANSCRIPTION_PROVIDER` | Servidor | Modelo por defecto |
|---|---|---|
| `off` (defecto) | — | — |
| `openai` | API de OpenAI (necesita `TRANSCRIPTION_API_KEY`) | `gpt-transcribe` (`whisper-1` está obsoleto) |
| `local` | contenedor `whisper` (Speaches, faster-whisper) en docker-compose | `Systran/faster-whisper-small` |

`TRANSCRIPTION_BASE_URL` y `TRANSCRIPTION_MODEL` sobreescriben los valores por defecto (por
ejemplo, para apuntar a un servidor Whisper en otra máquina del homelab).
La transcripción pasa por el mismo parser determinista que los mensajes de texto, así que el
monto sale de lo que el usuario dijo, no de un LLM.

## Evidencia

El borrador guarda el `file_id` de Telegram (no los bytes). Al confirmar,
`FireflyLedgerWriter` vuelve a descargar el archivo y lo adjunta al *journal* creado o
enriquecido. Si el adjunto falla, el gasto queda registrado igual y el bot avisa que falta el
archivo. Además: `external_id = telegram:<chat>:<mensaje>`, tags `telegram` + `recibo` o
`nota-de-voz`, y en las notas el resumen del recibo o la transcripción.

## Activación

Cada lector se activa por separado (ver `.env.example`): fotos con `ANTHROPIC_API_KEY`, voz con
`TRANSCRIPTION_PROVIDER`. Sin ninguno, el bot sigue aceptando solo texto.
