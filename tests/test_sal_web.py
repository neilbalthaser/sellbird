"""Tests for Sal loopback web bridge (`sellbird/integrations/sal_web.py`) and
Reddit mentions bridge fallback (`sellbird/mentions.py`)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from sellbird import mentions
from sellbird.integrations.sal_web import (
    SalWebReadError,
    fetch_sal_web_sites,
    read_web_page,
    site_ready,
)


def _write_web_config(tmp_path, *, token: str = "web-secret-token", port: int = 11435):
    cfg = tmp_path / "web.json"
    cfg.write_text(json.dumps({"host": "127.0.0.1", "port": port, "token": token}))
    return cfg


@pytest.mark.asyncio
async def test_fetch_sal_web_sites_success_and_auth(tmp_path):
    cfg = _write_web_config(tmp_path, token="tok-web-123")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/web/sites"
        if request.headers.get("Authorization") != "Bearer tok-web-123":
            return httpx.Response(401, json={"error": {"message": "Unauthorized"}})
        return httpx.Response(200, json={
            "sites": [
                {"domain": "reddit.com", "display_name": "Reddit", "allows_background": True, "needs_reauth": False},
                {"domain": "linkedin.com", "display_name": "LinkedIn", "allows_background": False, "needs_reauth": False},
            ]
        })

    reachable, sites = await fetch_sal_web_sites(
        endpoint_path=cfg,
        transport=httpx.MockTransport(handler),
    )
    assert reachable is True
    assert len(sites) == 2
    assert site_ready(sites, "reddit.com") is True
    assert site_ready(sites, "www.reddit.com") is True
    assert site_ready(sites, "linkedin.com") is False

    # Missing config file reports unreachable
    reachable_missing, sites_missing = await fetch_sal_web_sites(endpoint_path=tmp_path / "missing.json")
    assert reachable_missing is False
    assert sites_missing == []


@pytest.mark.asyncio
async def test_read_web_page_ok_and_error_statuses(tmp_path):
    cfg = _write_web_config(tmp_path, token="tok-read-456")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/web/read"
        assert request.headers.get("Authorization") == "Bearer tok-read-456"
        body = json.loads(request.content.decode())
        url = body["url"]
        if "auth-expired" in url:
            return httpx.Response(401, json={"status": "auth_required", "error": {"message": "Reddit session expired"}})
        if "not-connected" in url:
            return httpx.Response(403, json={"status": "not_connected", "error": {"message": "Not connected"}})
        return httpx.Response(200, json={
            "status": "ok",
            "url": url,
            "title": "Search results - Reddit",
            "text": "Sample rendered page text",
            "links": [
                {"text": "Best local AI assistant on Mac", "url": "https://www.reddit.com/r/LocalLLaMA/comments/abc123/best_local_ai/"},
            ],
        })

    transport = httpx.MockTransport(handler)
    page = await read_web_page("https://www.reddit.com/search/?q=local+ai", endpoint_path=cfg, transport=transport)
    assert page["status"] == "ok"
    assert len(page["links"]) == 1

    with pytest.raises(SalWebReadError) as exc_auth:
        await read_web_page("https://www.reddit.com/auth-expired", endpoint_path=cfg, transport=transport)
    assert exc_auth.value.status == "auth_required"

    with pytest.raises(SalWebReadError) as exc_nc:
        await read_web_page("https://www.reddit.com/not-connected", endpoint_path=cfg, transport=transport)
    assert exc_nc.value.status == "not_connected"


def test_mentions_reddit_bridge_status_and_parsing():
    cfg = SimpleNamespace(mentions=SimpleNamespace(sources=["hackernews", "reddit"]))
    sites = [{"domain": "reddit.com", "display_name": "Reddit", "allows_background": True}]

    assert mentions.source_ready("reddit", env={}, web_bridge_sites=None) is False
    assert mentions.source_ready("reddit", env={}, web_bridge_sites=sites) is True

    statuses_connected = mentions.sources_status(cfg, env={}, web_bridge_reachable=True, web_bridge_sites=sites)
    reddit_connected = next(s for s in statuses_connected if s["key"] == "reddit")
    assert reddit_connected["ready"] is True
    assert reddit_connected["needs"] == []
    assert "host browser session" in reddit_connected["cost"]

    statuses_prompt = mentions.sources_status(cfg, env={}, web_bridge_reachable=True, web_bridge_sites=[])
    reddit_prompt = next(s for s in statuses_prompt if s["key"] == "reddit")
    assert reddit_prompt["ready"] is False
    assert any("Connected Sites" in n for n in reddit_prompt["needs"])

    page = {
        "links": [
            {"text": "42 comments", "url": "https://www.reddit.com/r/SaaS/comments/xyz789/cold_email_tips/"},
            {"text": "Best cold email tips for small agencies", "url": "https://www.reddit.com/r/SaaS/comments/xyz789/cold_email_tips/"},
            {"text": "Unrelated meme thread", "url": "https://www.reddit.com/r/funny/comments/zzz111/cat_video/"},
            {"text": "Log in", "url": "https://www.reddit.com/login"},
        ]
    }
    rows = mentions._parse_reddit_bridge_posts(page, "cold email", limit=10)
    assert len(rows) == 1
    assert rows[0]["url"] == "https://www.reddit.com/r/SaaS/comments/xyz789/cold_email_tips/"
    assert rows[0]["title"] == "r/SaaS: Best cold email tips for small agencies"
