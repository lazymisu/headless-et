"""Punto de entrada de la API FastAPI."""

from fastapi import FastAPI

from headless_et import __version__
from headless_et.config import get_settings

app = FastAPI(title="Headless Expense Tracker", version=__version__)


@app.get("/health")
def health() -> dict[str, str]:
    """Liveness: responde si el proceso está vivo. No consulta dependencias externas."""
    return {"status": "ok", "version": __version__, "env": get_settings().app_env}
