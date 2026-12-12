"""Sal loopback mail provider (`channels.email.provider: sal`).

Delegates sending and reply reading to Sal's authenticated loopback server
(`~/.sal/inference.json` → `/v1/mail/*`) so OAuth tokens and Keychain mail
credentials never leave Sal's process.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import httpx

from sellbird.integrations.mail_provider import (
    InboundMessage,
    MailProvider,
    SendResult,
    identity_from_config,
    looks_like_bounce,
)
from sellbird.sal_runtime import SalRuntimeError, load_endpoint


class SalMailProvider(MailProvider):
    """MailProvider backed by Sal's connected MailAccountStore accounts."""

    name = "sal"
    carries_headers = True

    def __init__(
        self,
        config,
        env=None,
        *,
        endpoint_path: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.config = config
        self.env = env or {}
        self._endpoint_path = endpoint_path
        self._transport = transport
        self._identity = identity_from_config(config)

    def _http(self, base_url: str, timeout: float = 30.0) -> httpx.AsyncClient:
        extra = {"transport": self._transport} if self._transport is not None else {}
        return httpx.AsyncClient(base_url=base_url, timeout=timeout, **extra)

    def is_configured(self) -> bool:
        try:
            load_endpoint(self._endpoint_path)
            return True
        except SalRuntimeError:
            return False

    async def test_connection(self) -> tuple[bool, str]:
        try:
            ep = load_endpoint(self._endpoint_path)
        except SalRuntimeError as exc:
            return False, str(exc)
        try:
            async with self._http(ep.base_url, timeout=15.0) as client:
                resp = await client.get(
                    "/v1/mail/test",
                    headers={"Authorization": f"Bearer {ep.token}"},
                )
        except (httpx.TransportError, OSError) as exc:
            return False, f"Sal mail bridge unreachable: {exc}"
        try:
            data = resp.json()
        except ValueError:
            return False, f"Sal mail bridge returned HTTP {resp.status_code}"
        return bool(data.get("ok")), str(data.get("detail") or data.get("error") or "")

    async def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        thread_ref: str = "",
        in_reply_to: str = "",
        headers: Sequence[tuple[str, str]] = (),
    ) -> SendResult:
        try:
            ep = load_endpoint(self._endpoint_path)
        except SalRuntimeError as exc:
            return SendResult(ok=False, error=str(exc))

        payload = {
            "to_email": to_email,
            "subject": subject,
            "body": body,
            "from_name": self._identity.display_name,
            "thread_ref": thread_ref,
            "in_reply_to": in_reply_to,
            "headers": [[str(k), str(v)] for k, v in headers],
        }
        try:
            async with self._http(ep.base_url, timeout=45.0) as client:
                resp = await client.post(
                    "/v1/mail/send",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {ep.token}",
                        "Content-Type": "application/json",
                    },
                )
        except httpx.TimeoutException:
            return SendResult(ok=False, error="Sal mail send timed out.", uncertain=True)
        except (httpx.TransportError, OSError) as exc:
            return SendResult(ok=False, error=f"Sal mail bridge unreachable: {exc}")

        try:
            data = resp.json()
        except ValueError:
            return SendResult(
                ok=False,
                error=f"Sal mail bridge returned HTTP {resp.status_code}",
                uncertain=resp.status_code >= 500,
            )

        if resp.status_code >= 400 or not data.get("ok"):
            return SendResult(
                ok=False,
                error=str(data.get("error") or f"HTTP {resp.status_code}"),
                uncertain=bool(data.get("uncertain", False)),
            )

        return SendResult(
            ok=True,
            message_id=str(data.get("message_id") or ""),
            thread_ref=str(data.get("thread_ref") or ""),
        )

    async def get_replies(self, limit: int = 50) -> list[InboundMessage]:
        try:
            ep = load_endpoint(self._endpoint_path)
        except SalRuntimeError:
            return []

        try:
            async with self._http(ep.base_url, timeout=30.0) as client:
                resp = await client.get(
                    f"/v1/mail/replies?limit={int(limit)}",
                    headers={"Authorization": f"Bearer {ep.token}"},
                )
        except (httpx.TransportError, OSError):
            return []

        if resp.status_code >= 400:
            return []
        try:
            data = resp.json()
        except ValueError:
            return []

        raw_messages = data.get("messages") or []
        results: list[InboundMessage] = []
        for item in raw_messages:
            if not isinstance(item, dict):
                continue
            from_email = str(item.get("from_email") or "").strip().lower()
            subject = str(item.get("subject") or "")
            if not from_email:
                continue
            results.append(
                InboundMessage(
                    provider_id=str(item.get("provider_id") or ""),
                    from_email=from_email,
                    subject=subject,
                    body=str(item.get("body") or ""),
                    message_id=str(item.get("message_id") or ""),
                    in_reply_to=str(item.get("in_reply_to") or ""),
                    thread_ref=str(item.get("thread_ref") or ""),
                    date=str(item.get("date") or ""),
                    is_bounce=looks_like_bounce(from_email, subject),
                )
            )
        return results
