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
  main.py             # app FastAPI (GET /health)
  config.py           # configuración desde variables de entorno (pydantic-settings)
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
