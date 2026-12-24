"""Sal local inference runtime for Sellbird (`brain.provider: sal`).

Connects Sellbird's Brain to Sal's loopback-only local MLX inference server
discovered via ``~/.sal/inference.json`` (or ``SAL_INFERENCE_CONFIG``).
Every call stays on 127.0.0.1 with zero cloud API keys or per-seat model
subscriptions.
"""

from __future__ import annotations

import ipaddress
import json
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

import httpx

DEFAULT_CONFIG_PATH = Path.home() / ".sal" / "inference.json"
PREFLIGHT_TIMEOUT_SECONDS = 5.0
NESTED_TOOL_TOKEN: ContextVar[str] = ContextVar("sal_nested_tool_token", default="")


class SalRuntimeError(Exception):
    """Error communicating with Sal's local inference server."""

    def __init__(self, message: str, *, kind: str = "unavailable", retryable: bool = False):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable


@dataclass(frozen=True)
class SalEndpoint:
    host: str
    port: int
    token: str
    model: str = ""
    pid: int | None = None

    @property
    def base_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"http://{host}:{self.port}"


@dataclass(frozen=True)
class SalResult:
    text: str
    model: str
    duration_ms: int
    usage: dict


def config_path() -> Path:
    override = os.environ.get("SAL_INFERENCE_CONFIG", "").strip()
    return Path(override).expanduser() if override else DEFAULT_CONFIG_PATH


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def load_endpoint(path: Path | None = None) -> SalEndpoint:
    """Read Sal's active loopback endpoint & bearer token from disk."""
    target = path or config_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        from sellbird.brand import app_name
        raise SalRuntimeError(
            "Sal local inference is not running (~/.sal/inference.json not found). "
            f"Launch Sal to power {app_name()} locally.",
            kind="unavailable",
            retryable=False,
        ) from exc
    except OSError as exc:
        raise SalRuntimeError(
            f"Could not read Sal inference config at {target}: {exc}",
            kind="setup",
            retryable=False,
        ) from exc

    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise SalRuntimeError(
            f"Sal inference config at {target} is not valid JSON.",
            kind="setup",
            retryable=False,
        ) from exc

    if not isinstance(data, dict):
        raise SalRuntimeError("Sal inference config has unexpected shape.", kind="setup")

    host = str(data.get("host") or "127.0.0.1").strip()
    if not _is_loopback(host):
        raise SalRuntimeError(
            f"Refusing non-loopback Sal inference host '{host}'.",
            kind="setup",
        )

    try:
        port = int(data.get("port") or 0)
    except (TypeError, ValueError) as exc:
        raise SalRuntimeError("Sal inference config has invalid port.", kind="setup") from exc
    if port <= 0 or port > 65535:
        raise SalRuntimeError("Sal inference config has invalid port.", kind="setup")

    token = str(data.get("token") or "").strip()
    if not token:
        raise SalRuntimeError("Sal inference config is missing bearer token.", kind="auth")

    model = str(data.get("model") or "").strip()
    pid_raw = data.get("pid")
    pid = int(pid_raw) if isinstance(pid_raw, int) else None
    return SalEndpoint(host=host, port=port, token=token, model=model, pid=pid)


def fingerprint(path: Path | None = None) -> tuple:
    """Changes when Sal restarts and writes a fresh ~/.sal/inference.json."""
    target = path or config_path()
    try:
        st = target.stat()
        return (str(target), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(target), None, None)


class SalQuotaClient:
    """Local inference has no cloud subscription quota window."""

    async def get_utilization(self):
        return None


class SalClient:
    """Async OpenAI-compatible client talking to Sal's local MLX server."""

    def __init__(
        self,
        model: str = "",
        *,
        endpoint_path: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.model = model
        self._endpoint_path = endpoint_path
        self._transport = transport

    def fingerprint(self) -> tuple:
        return fingerprint(self._endpoint_path)

    def _http(self, base_url: str, timeout: float) -> httpx.AsyncClient:
        extra = {"transport": self._transport} if self._transport is not None else {}
        return httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False, **extra)

    async def preflight(self) -> dict:
        """Verify Sal's local inference server is reachable and ready."""
        ep = load_endpoint(self._endpoint_path)
        try:
            async with self._http(ep.base_url, PREFLIGHT_TIMEOUT_SECONDS) as client:
                resp = await client.get("/health")
        except (httpx.TransportError, OSError) as exc:
            raise SalRuntimeError(
                "Sal local inference server is not reachable. Open Sal to resume.",
                kind="unavailable",
                retryable=True,
            ) from exc

        if resp.status_code != 200:
            raise SalRuntimeError(
                f"Sal local inference server returned HTTP {resp.status_code} on /health.",
                kind="unavailable",
                retryable=True,
            )
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if isinstance(payload, dict) and payload.get("ready") is False:
            raise SalRuntimeError(
                "Sal is still loading its local model. Try again in a moment.",
                kind="unavailable",
                retryable=True,
            )
        return payload if isinstance(payload, dict) else {"ready": True}

    async def run(
        self,
        prompt: str,
        *,
        expect_json: bool = False,
        timeout: float = 300.0,
        agent: str = "",
        task: str = "",
    ) -> SalResult:
        """Send one prompt to Sal's local /v1/chat/completions endpoint."""
        ep = load_endpoint(self._endpoint_path)
        target_model = self.model or ep.model or "sal-local"
        body: dict = {
            "model": target_model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
        }
        if expect_json:
            body["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {ep.token}",
            "Content-Type": "application/json",
            "X-Sal-Client": "sellbird",
        }
        if agent:
            headers["X-Sal-Agent"] = agent
        if task:
            headers["X-Sal-Task"] = task
        nested_tok = NESTED_TOOL_TOKEN.get("")
        if nested_tok:
            headers["X-Sal-Nested-Token"] = nested_tok

        started = time.monotonic()
        try:
            async with self._http(ep.base_url, timeout) as client:
                resp = await client.post("/v1/chat/completions", json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise SalRuntimeError(
                f"Sal local inference timed out after {timeout:.0f}s.",
                kind="transient",
                retryable=True,
            ) from exc
        except (httpx.TransportError, OSError) as exc:
            raise SalRuntimeError(
                "Could not reach Sal local inference server. Ensure Sal is open.",
                kind="unavailable",
                retryable=True,
            ) from exc

        duration_ms = int((time.monotonic() - started) * 1000)

        if resp.status_code in (401, 403):
            from sellbird.brand import app_name
            raise SalRuntimeError(
                f"Sal local inference rejected the session token. Restart Sal or {app_name()}.",
                kind="auth",
                retryable=False,
            )
        if resp.status_code == 503:
            raise SalRuntimeError(
                "Sal local model is still loading or busy.",
                kind="unavailable",
                retryable=True,
            )
        if resp.status_code >= 500:
            detail = ""
            try:
                detail = str((resp.json() or {}).get("error", {}).get("message") or "")
            except ValueError:
                detail = resp.text[:200]
            raise SalRuntimeError(
                f"Sal local inference error ({resp.status_code}): {detail or 'server error'}",
                kind="transient",
                retryable=True,
            )
        if resp.status_code >= 400:
            raise SalRuntimeError(
                f"Sal local inference refused request ({resp.status_code}): {resp.text[:200]}",
                kind="setup",
                retryable=False,
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise SalRuntimeError(
                "Sal local inference returned non-JSON response.",
                kind="transient",
                retryable=True,
            ) from exc

        choices = payload.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise SalRuntimeError(
                "Sal local inference returned no choices.",
                kind="transient",
                retryable=True,
            )
        message = choices[0].get("message") or {}
        text = str(message.get("content") or "")
        model_used = str(payload.get("model") or target_model)
        raw_usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        usage = {
            "input_tokens": int(raw_usage.get("prompt_tokens") or 0),
            "output_tokens": int(raw_usage.get("completion_tokens") or 0),
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "cost_usd": 0.0,
        }
        return SalResult(
            text=text,
            model=model_used,
            duration_ms=duration_ms,
            usage=usage,
        )
