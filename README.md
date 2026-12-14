# Headless Expense Tracker

Asistente financiero personal sin interfaz gráfica tradicional. Registra y categoriza
movimientos desde Telegram (texto, voz, fotos de recibos) y desde los correos de las
tarjetas en Gmail, y responde preguntas en lenguaje natural con cifras reales.

**Firefly III** es el ledger de partida doble y la fuente de verdad. Un servicio propio en
**Python (FastAPI)** sanitiza la ingesta, orquesta el agente y habla con Firefly por su API.
**Redis** guarda el estado efímero (borradores pendientes de confirmación).

## Estructura

```
src/headless_et/      # paquete principal
  main.py             # app FastAPI (GET /health) y planificador de avisos
  config.py           # configuración desde variables de entorno (pydantic-settings)
  accounts/           # grupos de cuentas (personal / familiar) y recurrentes
  budgets/            # presupuestos mensuales, su estado y auto-categorización
  alerts/             # reglas de avisos, envío con límites y planificador
tests/                # pytest
docker-compose.yml    # Firefly III + PostgreSQL + Redis + API
Dockerfile            # imagen de la API
.env.example          # variables de entorno documentadas
```

## Requisitos

- Docker con Docker Compose v2
- [uv](https://docs.astral.sh/uv/) y Python 3.12+ para desarrollo local

## Levantar el entorno

```bash
cp .env.example .env
# Rellena FIREFLY_APP_KEY y FIREFLY_CRON_TOKEN (32 caracteres cada uno) y POSTGRES_PASSWORD:
#   openssl rand -hex 16
docker compose up -d --build
```

| Servicio | URL local                     |
| -------- | ----------------------------- |
| Firefly  | http://localhost:8080         |
| API      | http://localhost:8000/health  |

Los puertos se publican solo en `127.0.0.1`. En el servidor, Firefly se expondrá únicamente
por la red privada (Tailscale).

### Primer arranque de Firefly

1. Abre http://localhost:8080 y crea la cuenta de usuario.
2. Ve a *Opciones → Perfil → OAuth → Personal Access Tokens* y crea un token.
3. Pégalo en `FIREFLY_TOKEN` dentro de `.env` y reinicia la API: `docker compose up -d api`.

## Cuentas personales y familiares

Un solo libro de Firefly con dos grupos de cuentas de activo: **personal** y **familiar**. Firefly
no tiene grupos de cuentas, así que el grupo va en las *notas* de cada cuenta de activo:

```
grupo: familiar
```

Una cuenta sin esa línea es personal, así que un libro que nunca usó grupos sigue igual. Con
`grupo: familiar, principal` marcas la cuenta que el bot usa por defecto para los gastos de ese
grupo (si no hay ninguna marcada, usa `FIREFLY_SOURCE_ACCOUNT_ID` en personal o la primera cuenta
que no sea tarjeta). Puedes editar las notas en Firefly o pedírselo al bot.

Todo se gestiona desde el chat, siempre con un borrador y un botón de confirmación:

- **Cuentas**: «crea la cuenta BBVA Casa en familiar con 300 de saldo», «pasa la Visa Casa a
  familiar», «¿cuánto tenemos en las cuentas familiares?».
- **Recurrentes** (gastos e ingresos mensuales de Firefly, que se registran solos): «el alquiler
  de 1500 se paga el 5 de la cuenta familiar», «me pagan 4000 el 28», «sube Netflix a 50»,
  «pausa el gimnasio», «¿cuánto pagamos en fijos al mes?».
- **Presupuestos por grupo**: los presupuestos de Firefly son globales y con nombre único, así que
  uno familiar lleva el grupo en el nombre: «Supermercado (Familiar)». Solo cuenta los gastos de
  las cuentas familiares; «Supermercado» (sin sufijo) cuenta los personales.
- **Cada gasto nuevo** va a un grupo: el que digas («súper 200 familiar»), el único que exista,
  o el de la cuenta que usaste para ese comercio en los últimos 6 meses. Si no está claro, el
  borrador trae botones *Personal* / *Familiar* que registran con un toque, y siempre puedes
  *Cambiar* el grupo antes de confirmar. El presupuesto sugerido se ajusta al grupo.
- **Consultas**: el agente filtra por grupo («¿cuánto gastamos en casa este mes?») o suma ambos,
  y puede proyectar el saldo de un solo grupo. Las transferencias entre grupos no cuentan como
  gasto ni ingreso.

## Presupuestos, categorías y avisos

**Categorías.** Cada gasto nuevo (texto, voz, foto o propuesto por el agente) llega al borrador
con una categoría sugerida: primero la que tú usaste para ese comercio o descripción en los
últimos 6 meses, y si no hay, unas reglas de palabras clave (`src/headless_et/budgets/categorize.py`,
ampliables con `CATEGORY_RULES_FILE`). Solo se guarda al confirmar el borrador.

**Presupuestos.** Son presupuestos mensuales de Firefly. Pídeselos al bot («ponme 800 al mes
para restaurantes»): te muestra un borrador y, al tocar *Guardar*, crea o actualiza en Firefly
un auto-presupuesto mensual (`reset`) y el límite del mes actual. Un gasto cuenta para un
presupuesto si Firefly lo tiene asignado a él o, si no tiene ninguno, si su categoría se llama
igual; por eso conviene nombrar el presupuesto como la categoría. El bot asigna el presupuesto
automáticamente cuando la categoría sugerida coincide. Pregúntale «¿cómo voy con mis
presupuestos?» y responde con gastado, restante y proyección a fin de mes.

**Avisos.** Un planificador dentro de la API revisa el libro cada `ALERTS_INTERVAL_MINUTES` y
te escribe por Telegram cuando:

- un presupuesto llega al 80 % o al 100 %, o al ritmo actual se agotaría antes de fin de mes;
- hay un cargo inusual: posible cobro duplicado, un monto muy por encima de lo habitual en ese
  comercio, un primer cargo alto en un comercio nuevo o un cargo en otra moneda de un comercio
  nuevo;
- vence una factura de Firefly (*Facturas*/*Suscripciones*), el pago de una tarjeta de crédito
  (cuenta de activo con rol *Tarjeta de crédito* y día de pago) o un gasto recurrente activo
  (alquiler, colegio…) en los próximos días.

Todas las cifras las calcula el código, no el LLM. Cada aviso se envía una sola vez, nunca en
horario de silencio, como máximo `ALERTS_MAX_PER_DAY` mensajes al día, y ningún aviso cambia
nada en el libro. Para ver qué avisaría ahora sin enviar nada:

```bash
docker compose exec api python -m headless_et.alerts --dry-run
```

## Desarrollo

```bash
uv sync                      # crea .venv con dependencias de runtime y desarrollo
uv run uvicorn headless_et.main:app --reload
uv run ruff check .          # lint
uv run ruff format .         # formato
uv run pytest                # tests
```

Para añadir dependencias: `uv add <paquete>` (o `uv add --dev <paquete>`), y commitea
`pyproject.toml` junto con `uv.lock`.

## CI

GitHub Actions (`.github/workflows/ci.yml`) ejecuta en cada PR y push a la rama principal:

- `ruff check` y `ruff format --check`
- `pytest`
- validación de `docker-compose.yml` y build de la imagen de la API
