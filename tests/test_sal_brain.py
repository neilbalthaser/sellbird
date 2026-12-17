"""Tests for Sellbird's Sal local inference brain provider (`brain.provider: sal`)."""

from __future__ import annotations

import json

import httpx
import pytest

from sellbird.brain import Brain
from sellbird.config import BrainConfig
from sellbird.sal_runtime import SalClient, SalRuntimeError, load_endpoint
from sellbird.state import StateManager


def _write_sal_config(tmp_path, *, host="127.0.0.1", port=11435, token="test-secret-token", model="sal-language-model"):
    cfg = tmp_path / "inference.json"
    cfg.write_text(
        json.dumps({"host": host, "port": port, "token": token, "model": model, "pid": 99999}),
        encoding="utf-8",
    )
    return cfg


def test_load_endpoint_rejects_non_loopback(tmp_path):
    cfg = _write_sal_config(tmp_path, host="192.168.1.50")
    with pytest.raises(SalRuntimeError, match="non-loopback"):
        load_endpoint(cfg)


def test_load_endpoint_missing_file(tmp_path):
    with pytest.raises(SalRuntimeError, match="not running"):
        load_endpoint(tmp_path / "missing.json")


@pytest.mark.asyncio
async def test_brain_sal_think_and_usage(tmp_path, monkeypatch):
    cfg = _write_sal_config(tmp_path, token="sal-tok-123")
    monkeypatch.setenv("SAL_INFERENCE_CONFIG", str(cfg))

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"ready": True, "model": "sal-language-model"})
        if request.url.path == "/v1/chat/completions":
            captured["auth"] = request.headers.get("Authorization")
            captured["client"] = request.headers.get("X-Sal-Client")
            captured["agent"] = request.headers.get("X-Sal-Agent")
            captured["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "id": "chatcmpl-local-1",
                    "object": "chat.completion",
                    "model": "sal-language-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": '{"subject":"Quick question","body":"Hi"}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 35, "total_tokens": 155},
                },
            )
        return httpx.Response(404)

    state = StateManager(db_path=str(tmp_path / "test.db"))
    await state.init_db()

    brain = Brain(state, BrainConfig(provider="sal"))
    brain.sal = SalClient(endpoint_path=cfg, transport=httpx.MockTransport(handler))

    assert await brain.preflight() == ""
    assert brain.provider_label == "Sal"
    assert await brain.is_within_budget(max_daily_calls=100, max_percent=80) is True

    parsed = await brain.think_json("Draft an email", agent="writer", task="first_email")
    assert parsed == {"subject": "Quick question", "body": "Hi"}
    assert captured["auth"] == "Bearer sal-tok-123"
    assert captured["client"] == "sellbird"
    assert captured["agent"] == "writer"
    assert captured["body"]["response_format"] == {"type": "json_object"}

    assert await brain.check_usage() == 1.0
    totals = await state.usage_totals()
    assert totals["today"]["calls"] == 1
    assert totals["today"]["input_tokens"] == 120
    assert totals["today"]["output_tokens"] == 35
    assert totals["today"]["cost_usd"] == 0.0


@pytest.mark.asyncio
async def test_sal_preflight_clears_stale_paused_status_after_restart(tmp_path, monkeypatch):
    import json
    from sellbird.brain import BRAIN_STATUS_KEY, Brain, parse_brain_status
    from sellbird.config import BrainConfig
    from sellbird.state import StateManager

    state = StateManager(db_path=str(tmp_path / "sellbird.db"))
    await state.init_db()
    await state.set_setting(
        BRAIN_STATUS_KEY,
        json.dumps({
            "provider": "sal",
            "status": "paused",
            "reason": "Sal local inference is not running (~/.sal/inference.json not found).",
            "since": "2026-12-15T04:05:24Z",
            "kind": "unavailable",
        }),
    )

    brain = Brain(state, BrainConfig(provider="sal", model=""))

    async def fake_preflight():
        return None

    monkeypatch.setattr(brain.sal, "preflight", fake_preflight)
    err = await brain._sal_preflight()
    assert err == ""
    updated = parse_brain_status(await state.get_setting(BRAIN_STATUS_KEY))
    assert updated["provider"] == "sal"
    assert updated["status"] == "ok"


@pytest.mark.asyncio
async def test_sal_client_disables_proxy_env_trust(monkeypatch):
    from sellbird.sal_runtime import SalClient

    monkeypatch.setenv("HTTP_PROXY", "http://198.51.100.1:8080")
    monkeypatch.setenv("ALL_PROXY", "http://198.51.100.1:8080")
    client_wrapper = SalClient()
    async with client_wrapper._http("http://127.0.0.1:11435", 5.0) as client:
        assert client._trust_env is False


