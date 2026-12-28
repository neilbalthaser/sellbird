"""Sal loopback web bridge (`~/.sal/web.json` → `/v1/web/*`).

Delegates read-only, JavaScript-rendered browsing of user-connected sites
(such as Reddit) to Sal's authenticated loopback web bridge so browser cookies
and session tokens never leave the host process and stay isolated from the
inference and mail bearer tokens.
"""

from __future__ import annotations

import os
from pathlib import Path

import httpx

from sellbird.sal_runtime import SalEndpoint, SalRuntimeError, load_endpoint

DEFAULT_WEB_CONFIG_PATH = Path.home() / ".sal" / "web.json"


def web_config_path() -> Path:
    override = os.environ.get("SAL_WEB_CONFIG", "").strip()
    return Path(override).expanduser() if override else DEFAULT_WEB_CONFIG_PATH


def load_web_endpoint(path: Path | None = None) -> SalEndpoint:
    """Read Sal's dedicated web-bridge loopback endpoint & bearer token."""
    return load_endpoint(path or web_config_path())


class SalWebReadError(Exception):
    """Raised when Sal's loopback web bridge cannot complete a page read."""

    def __init__(self, message: str, *, status: str = "failed") -> None:
        super().__init__(message)
        self.status = status


async def fetch_sal_web_sites(
    *,
    endpoint_path: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, list[dict]]:
    """Return `(reachable, sites)` from Sal's loopback web bridge.

    Distinguishes an unreachable bridge (`reachable=False`) from a reachable
    Sal instance that has zero connected sites (`reachable=True, []`).
    """
    try:
        ep = load_web_endpoint(endpoint_path)
    except SalRuntimeError:
        return False, []
    extra = {"transport": transport} if transport is not None else {}
    try:
        async with httpx.AsyncClient(base_url=ep.base_url, timeout=3.0, trust_env=False, **extra) as client:
            resp = await client.get(
                "/v1/web/sites",
                headers={"Authorization": f"Bearer {ep.token}"},
            )
        if resp.status_code != 200:
            return False, []
        data = resp.json() if resp.content else {}
        sites = data.get("sites") or []
        return True, [s for s in sites if isinstance(s, dict)]
    except (httpx.TransportError, OSError, ValueError):
        return False, []


def site_ready(sites: list[dict] | None, domain: str) -> bool:
    """True when `domain` is connected and enabled for background reads."""
    if not sites:
        return False
    target = domain.strip().lower().removeprefix("www.")
    for entry in sites:
        dom = str(entry.get("domain") or "").strip().lower().removeprefix("www.")
        if dom == target and bool(entry.get("allows_background")):
            return True
    return False


async def read_web_page(
    url: str,
    *,
    scroll_steps: int = 1,
    timeout: float = 25.0,
    endpoint_path: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """Fetch a rendered page + extracted links through Sal's loopback web bridge."""
    try:
        ep = load_web_endpoint(endpoint_path)
    except SalRuntimeError as e:
        raise SalWebReadError(str(e), status="unreachable") from e

    extra = {"transport": transport} if transport is not None else {}
    try:
        async with httpx.AsyncClient(base_url=ep.base_url, timeout=timeout, trust_env=False, **extra) as client:
            resp = await client.post(
                "/v1/web/read",
                json={"url": url, "scroll_steps": max(0, min(int(scroll_steps), 3))},
                headers={"Authorization": f"Bearer {ep.token}"},
            )
    except (httpx.TransportError, OSError) as e:
        raise SalWebReadError(f"Host web bridge unreachable: {e}", status="unreachable") from e

    try:
        data = resp.json() if resp.content else {}
    except ValueError as e:
        raise SalWebReadError(f"Invalid response from host web bridge (HTTP {resp.status_code})", status="failed") from e

    status = str(data.get("status") or ("ok" if resp.status_code == 200 else "failed"))
    if resp.status_code != 200 or status != "ok":
        err_obj = data.get("error")
        if isinstance(err_obj, dict):
            msg = str(err_obj.get("message") or f"HTTP {resp.status_code}")
        else:
            msg = str(err_obj or f"HTTP {resp.status_code}")
        raise SalWebReadError(msg, status=status)

    return {
        "status": "ok",
        "url": str(data.get("url") or url),
        "title": str(data.get("title") or ""),
        "text": str(data.get("text") or ""),
        "links": [
            {"text": str(item.get("text") or ""), "url": str(item.get("url") or "")}
            for item in (data.get("links") or [])
            if isinstance(item, dict) and item.get("url")
        ],
    }
