# Agente conversacional

Responde por Telegram preguntas como «¿cuánto gasté en restaurantes este mes?» o «¿me alcanza
para viajar en marzo?» usando la API de Claude con tool use sobre el libro de Firefly III.

## Regla central: ninguna cifra sale del LLM

- El modelo solo elige **qué consultar**; el código hace **todas las cuentas** (en `Decimal`) y
  devuelve los montos ya formateados.
- Antes de enviar una respuesta, `numbers.ungrounded_numbers` comprueba que cada cifra aparezca
  en un resultado de herramienta, en algo que escribió el usuario o en una respuesta anterior
  ya verificada. Si no, el modelo tiene un intento para corregirla; si vuelve a fallar, el
  usuario recibe un mensaje seguro en lugar de un número inventado.
- Los montos que el modelo pasa a las herramientas (gastos planeados, borradores) tienen que
  estar escritos por el usuario; si no, la herramienta devuelve error y el modelo pregunta.

## Herramientas

| Herramienta | Qué hace |
| --- | --- |
| `list_movements` | Lista movimientos con filtros, orden y el total de todo lo que coincide |
| `aggregate` | Totales, conteos, promedios y participación por categoría, comercio, mes, etc.; compara con el periodo anterior. Nunca mezcla monedas |
| `project` | Saldo actual + (ingreso medio - gasto medio) × meses − gastos planeados; dice si alcanza y cuánto se puede gastar |
| `propose_expense` | Prepara un **borrador** con botones Registrar/Cancelar. Nada se escribe en Firefly sin confirmación |

## Flujo en Telegram

1. Comandos (`/start`) → ayuda.
2. Mensajes que parecen pregunta (`¿`, `?`, «cuánto…», «me alcanza…») → agente.
3. Gasto simple («taxi 18 ayer») → parser determinista, sin LLM (vía rápida).
4. Lo que el parser no entiende («pagué 45 de estacionamiento y 12 de propina») → agente, que
   propone uno o varios borradores.

El webhook responde a Telegram al instante y procesa el mensaje en segundo plano; un mensaje por
chat a la vez, con una memoria corta (texto de las últimas preguntas y respuestas, en Redis).

## Modelo y configuración

Variables en `.env` (ver `.env.example`): `ANTHROPIC_API_KEY` (sin ella el agente queda
apagado), `AGENT_MODEL` (por defecto `claude-opus-5-5`), `AGENT_EFFORT` (`low`/`medium`/`high`),
`AGENT_FALLBACKS` (reintento server-side en otro modelo si el principal declina por política),
`AGENT_HISTORY_TURNS`, `AGENT_HISTORY_TTL_SECONDS`, `AGENT_TRACE_PATH`.

## Trazas

Cada llamada al LLM, cada herramienta, el control de cifras y el resumen del turno se escriben
como una línea JSON en `AGENT_TRACE_PATH` (en Docker: volumen `agent_traces`,
`/app/traces/llm.jsonl`). Contienen datos de tus cuentas: no salen del servidor.

```bash
docker compose exec api tail -f /app/traces/llm.jsonl
```

## Evals

`evals/cases.json` tiene 12 casos sobre un libro de prueba fijo (`evals/fixture.py`). Las cifras
esperadas no están escritas a mano: cada caso nombra una consulta de referencia que el código
ejecuta con las mismas primitivas, y la respuesta tiene que contener ese valor. También se
revisa qué herramientas usó, si propuso borradores y que no haya cifras sin verificar.

```bash
export ANTHROPIC_API_KEY=...                  # llama a la API real: cuesta centavos por corrida
uv run python -m headless_et.agent.evals      # todos los casos
uv run python -m headless_et.agent.evals -k viaje --repeat 3
```

Resultados y trazas quedan en `evals-results/`. Corre las evals antes de cambiar el prompt,
las herramientas, el modelo o el esfuerzo.
