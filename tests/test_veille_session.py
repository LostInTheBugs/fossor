"""Session Hermes neuve par tick de veille (en-tête ``X-Hermes-Session-Id``).

Sans en-tête, le gateway Hermes dérive l'id de session d'un hash(system prompt +
1er message user) : le prompt de veille étant identique à chaque tick, tous les
ticks tombaient dans une seule session (~120k tokens de contexte par appel).
"""

from __future__ import annotations

import json

import httpx
import pytest

from app import ai_config, veille
from app.database import SessionLocal

FOSSOR_URL = "http://fossor.test"


def configure_provider(db, **overrides):
    payload = {
        "primary": {
            "provider_type": "hermes-agent",
            "name": "Hermes test",
            "base_url": "http://hermes.test/v1",
            "model": "hermes-agent",
            "timeout_s": 30,
            "api_key": "secret-key",
            "extra_body": {"provider": "deepseek", "reasoning_effort": "low"},
        }
    }
    payload["primary"].update(overrides)
    ai_config.patch_config(db, payload)


def _mock_provider(monkeypatch):
    """Remplace httpx.Client par un transport mock : aucun appel réseau."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "session": request.headers.get("X-Hermes-Session-Id"),
                "body": json.loads(request.content or b"{}"),
            }
        )
        return httpx.Response(
            200,
            json={"model": "hermes-agent", "choices": [{"message": {"content": "[SILENT]"}}]},
        )

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def fake_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(veille.httpx, "Client", fake_client)
    return seen


@pytest.mark.asyncio
async def test_two_ticks_use_distinct_hermes_sessions(client, monkeypatch):
    db = SessionLocal()
    try:
        configure_provider(db)
    finally:
        db.close()

    seen = _mock_provider(monkeypatch)

    state_a = veille.run_tick("cron", FOSSOR_URL, tick_id="tick-alpha")
    state_b = veille.run_tick("cron", FOSSOR_URL, tick_id="tick-beta")

    assert state_a["id"] == "tick-alpha"
    assert state_b["id"] == "tick-beta"
    assert len(seen) == 2

    session_a, session_b = seen[0]["session"], seen[1]["session"]
    assert session_a == "fossor-veille-tick-alpha"
    assert session_b == "fossor-veille-tick-beta"
    assert session_a != session_b
    for session, tick_id in ((session_a, "tick-alpha"), (session_b, "tick-beta")):
        assert session.startswith("fossor-veille-")
        assert tick_id in session

    # extra_body reste fusionné dans le corps, tick après tick.
    for item in seen:
        assert item["body"]["provider"] == "deepseek"
        assert item["body"]["reasoning_effort"] == "low"
        assert item["body"]["stream"] is False
        assert item["body"]["messages"][0]["role"] == "user"


def test_post_chat_without_session_id_sends_no_header(monkeypatch):
    """Le bouton « Tester » (ai_client) et les appels nus restent sans en-tête."""
    seen = _mock_provider(monkeypatch)

    veille._post_chat({"base_url": "http://hermes.test/v1"}, "secret-key", "prompt")

    assert len(seen) == 1
    assert seen[0]["session"] is None
