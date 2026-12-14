import importlib

from fastapi.testclient import TestClient

import headless_et.config as config
import headless_et.main as main


def _reload_app(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    config.get_settings.cache_clear()
    return importlib.reload(main).app


def test_webhook_not_mounted_without_token(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    app = _reload_app(monkeypatch, TELEGRAM_WEBHOOK_SECRET="")
    assert TestClient(app).post("/telegram/webhook", json={}).status_code == 404


def test_webhook_mounted_and_protected(monkeypatch):
    app = _reload_app(
        monkeypatch,
        TELEGRAM_BOT_TOKEN="123:abc",
        TELEGRAM_WEBHOOK_SECRET="s3cret",
        REDIS_URL="redis://localhost:1/0",
    )
    with TestClient(app) as client:
        assert client.post("/telegram/webhook", json={}).status_code == 401
    config.get_settings.cache_clear()
    importlib.reload(main)


def test_agent_built_only_with_api_key():
    import fakeredis

    from headless_et.agent import FinanceAgent
    from headless_et.config import Settings
    from headless_et.firefly import FireflyClient
    from headless_et.telegram.wiring import build_agent

    assert not Settings(anthropic_api_key="").agent_enabled
    settings = Settings(anthropic_api_key="sk-test", agent_effort="low")
    assert settings.agent_enabled
    agent = build_agent(settings, FireflyClient("http://f", "t"), fakeredis.FakeAsyncRedis())
    assert isinstance(agent, FinanceAgent)
