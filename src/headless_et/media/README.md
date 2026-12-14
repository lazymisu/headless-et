# Fotos de recibos y notas de voz

Este módulo lee los archivos de Telegram. Una foto se convierte en una propuesta de gasto; una
nota de voz se convierte en texto, que el flujo de Telegram trata **exactamente igual que un
mensaje escrito**: si el parser entiende un gasto, borrador; si no (o si es una pregunta), va al
agente. Nada aquí escribe en el ledger: todo gasto es un borrador que el usuario confirma.

```
foto  → descarga (Bot API) → Claude visión (salida estructurada) → check_receipt → borrador
voz   → descarga (Bot API) → Whisper (/audio/transcriptions) → mismo camino que el texto
        (parser → borrador, o agente → respuesta / borradores)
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
La transcripción sigue el mismo camino que un mensaje escrito: parser determinista primero y,
si no es un gasto simple, el agente. Los borradores que salgan de una nota de voz (también los
que proponga el agente) llevan el audio como evidencia.

## Evidencia

El borrador guarda el `file_id` de Telegram (no los bytes). Al confirmar,
`FireflyLedgerWriter` vuelve a descargar el archivo y lo adjunta al *journal* creado o
enriquecido. Si el adjunto falla, el gasto queda registrado igual y el bot avisa que falta el
archivo. Además: `external_id = telegram:<chat>:<mensaje>`, tags `telegram` + `recibo` o
`nota-de-voz`, y en las notas el resumen del recibo o la transcripción.

## Activación

Cada lector se activa por separado (ver `.env.example`): fotos con `ANTHROPIC_API_KEY`, voz con
`TRANSCRIPTION_PROVIDER`. Sin ninguno, el bot sigue aceptando solo texto.
