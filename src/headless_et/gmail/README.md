# Gmail: leer los correos de las tarjetas

Flujo: correo nuevo en Gmail → aviso (Pub/Sub) o sondeo → historial de Gmail desde el
último cursor → **solo remitentes de bancos** → plantilla del banco (o Claude si el formato
es desconocido) → `create-or-enrich` en Firefly → correo original adjunto como `.eml`.

- **Solo lectura**: el único permiso sobre Gmail es `gmail.readonly`.
- **Privacidad**: de cada correo nuevo se lee primero solo el remitente. Si no es un banco
  conocido (plantillas + `GMAIL_EXTRA_SENDERS`), el cuerpo no se descarga ni sale de la máquina.
- **Ninguna cifra sale del LLM**: Claude solo señala *dónde* está el monto en el correo
  (cita textual). El código comprueba que la cita está en el correo y lee el monto de ella;
  si no aparece o no tiene moneda, no se escribe nada y el correo va a revisión.
- **Evidencia**: `external_id = gmail:<id>`, enlace al correo (`external_url`), tags
  `gmail`, `<banco>`, `tarjeta-<últimos 4>` (y `gmail-ia` si lo leyó Claude), notas con el
  monto tal como aparece en el correo, y el `.eml` adjunto.
- **Sin duplicados**: si el gasto ya estaba (por ejemplo, registrado por Telegram), se
  enriquece. El id de Gmail queda como `Ref: gmail:<id>` en las notas cuando la transacción
  ya tenía otro `external_id`. Dos correos distintos del mismo monto nunca se fusionan.
- **Ambiguo**: si hay varios candidatos (o uno sin comercio), no se escribe nada y el correo
  queda en la cola `gmail:review` de Redis con los candidatos, para que el agente pregunte.
  `GmailSync.resolve(gmail_id, group_id | None)` aplica la respuesta.
- **Reintentos**: si Firefly, Gmail o Claude fallan, el mensaje queda en `gmail:retry` y se
  reintenta en la siguiente sincronización.

## Plantillas

`templates/peru.py` trae BCP e Interbank (`RegexTemplate`: remitentes, asunto de
movimiento, y una regex por campo). Para añadir un banco, crea otra `RegexTemplate` y
agrégala a `DEFAULT_TEMPLATES` en `templates/__init__.py`, con un correo real anonimizado en
`tests/gmail/fixtures/`. Las dos plantillas actuales están escritas según el formato público
de esos avisos y **hay que calibrarlas con un correo real**: si el banco cambia el formato,
el correo pasa a Claude (verificado), nunca se pierde en silencio.

## Configuración (una vez)

1. En [Google Cloud Console](https://console.cloud.google.com/): crea un proyecto, habilita
   **Gmail API** (y **Cloud Pub/Sub API** si quieres push).
2. Pantalla de consentimiento OAuth: tipo *Externo*, agrégate como usuario. Pásala a
   **En producción**: en modo *Prueba* Google vence el token cada 7 días. Como es tu propia
   app sin verificar, Google mostrará un aviso de «app no verificada» al autorizar.
3. Credenciales → *ID de cliente de OAuth* → tipo **App de escritorio**. Descarga el JSON
   como `client_secret.json` en la raíz del repo (está en `.gitignore`).
4. Autoriza (abre el navegador; el token se guarda en `secrets/gmail_token.json`):

   ```
   uv run python -m headless_et.gmail.authorize --client-secrets client_secret.json
   ```

   Añade `--pubsub` si vas a usar el push por Pub/Sub (pide también ese permiso).
5. En `.env`: `GMAIL_ENABLED=true`, `GMAIL_CARD_ACCOUNTS` y, si quieres leer formatos
   desconocidos, `ANTHROPIC_API_KEY`.

### Push con Pub/Sub (opcional; sin esto se sondea cada 5 minutos)

1. Crea un tema, p. ej. `projects/<proyecto>/topics/gmail`, y dale el rol **Pub/Sub
   Publisher** a `gmail-api-push@system.gserviceaccount.com`.
2. En tu PC (sin URL pública) crea una suscripción **pull** y define
   `GMAIL_PUBSUB_TOPIC` y `GMAIL_PUBSUB_SUBSCRIPTION`. El servicio renueva el `watch` cada día.
3. Con URL pública (homelab con túnel) puedes usar una suscripción **push** a
   `https://<host>/gmail/pubsub?token=<GMAIL_PUSH_TOKEN>`.

El aviso solo despierta la sincronización; lo que se procesa sale siempre del historial de
Gmail, así que un aviso perdido lo recoge el siguiente sondeo.

## Variables de entorno

`GMAIL_ENABLED`, `GMAIL_CREDENTIALS_FILE`, `GMAIL_CARD_ACCOUNTS` (`1234=5,1234/USD=6`),
`GMAIL_EXTRA_SENDERS`, `GMAIL_PUBSUB_TOPIC`, `GMAIL_PUBSUB_SUBSCRIPTION`, `GMAIL_PUSH_TOKEN`,
`GMAIL_WATCH_LABEL_IDS` (por defecto `INBOX`), `GMAIL_POLL_INTERVAL_SECONDS`,
`GMAIL_LOOKBACK_DAYS`, `GMAIL_CLAUDE_FALLBACK`, `GMAIL_EXTRACTION_MODEL`
(por defecto `claude-opus-5-5`) y `ANTHROPIC_API_KEY`.
