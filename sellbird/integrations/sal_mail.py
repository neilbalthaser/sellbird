"""Sal loopback mail provider (`channels.email.provider: sal`).

Delegates sending and reply reading to Sal's authenticated loopback mail bridge
(`~/.sal/mail.json` → `/v1/mail/*`) so OAuth tokens and Keychain mail credentials
never leave Sal's process and stay isolated from the inference bearer token.
"""

from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
from urllib.parse import quote

import httpx

from sellbird.integrations.mail_provider import (
    InboundMessage,
    MailIdentity,
    MailProvider,
    SendResult,
    identity_from_config,
    looks_like_bounce,
)
from sellbird.sal_runtime import SalEndpoint, SalRuntimeError, load_endpoint

DEFAULT_MAIL_CONFIG_PATH = Path.home() / ".sal" / "mail.json"


def mail_config_path() -> Path:
    override = os.environ.get("SAL_MAIL_CONFIG", "").strip()
    return Path(override).expanduser() if override else DEFAULT_MAIL_CONFIG_PATH


def load_mail_endpoint(path: Path | None = None) -> SalEndpoint:
    """Read Sal's dedicated mail-bridge loopback endpoint & bearer token."""
    return load_endpoint(path or mail_config_path())


class SalMailReadError(Exception):
    """Raised when Sal's loopback mail bridge fails to read replies (fail-closed)."""


def is_sal_dry_run() -> bool:
    """True when Sal launched this Sellbird workspace in Demo Dry-Run mode."""
    return os.environ.get("SAL_MAIL_DRY_RUN", "").strip() == "1"


async def fetch_sal_accounts(
    *,
    endpoint_path: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, list[dict]]:
    """Return `(reachable, accounts)` from Sal's loopback bridge.

    Distinguishes an unreachable bridge (`reachable=False`) from a reachable
    Sal instance that genuinely has zero configured accounts (`reachable=True, []`).
    """
    try:
        ep = load_mail_endpoint(endpoint_path)
    except SalRuntimeError:
        return False, []
    extra = {"transport": transport} if transport is not None else {}
    try:
        async with httpx.AsyncClient(base_url=ep.base_url, timeout=3.0, trust_env=False, **extra) as client:
            resp = await client.get(
                "/v1/mail/accounts",
                headers={"Authorization": f"Bearer {ep.token}"},
            )
        if resp.status_code != 200:
            return False, []
        data = resp.json() if resp.content else {}
        accounts = data.get("accounts") or []
        return True, [a for a in accounts if isinstance(a, dict)]
    except (httpx.TransportError, OSError, ValueError):
        return False, []


async def list_sal_accounts(
    *,
    endpoint_path: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict]:
    """Return all configured Sal mail accounts from Sal's loopback bridge."""
    _, accounts = await fetch_sal_accounts(endpoint_path=endpoint_path, transport=transport)
    return accounts


class SalMailProvider(MailProvider):
    """MailProvider backed by a specific Sal MailAccountStore account."""

    name = "sal"
    carries_headers = True

    def __init__(
        self,
        config,
        env=None,
        *,
        account_id: str = "",
        identity: MailIdentity | None = None,
        eligible: bool | None = None,
        endpoint_path: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.config = config
        self.env = env or {}
        self.account_id = (account_id or "").strip()
        self._eligible = eligible
        self._endpoint_path = endpoint_path
        self._transport = transport
        self._identity = identity if identity is not None else identity_from_config(config)
        self._last_uid: int = 0
        self._uid_validity: int = 0

    def set_live_eligibility(self, eligible: bool | None) -> None:
        self._eligible = eligible

    def _http(self, base_url: str, timeout: float = 30.0) -> httpx.AsyncClient:
        extra = {"transport": self._transport} if self._transport is not None else {}
        return httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False, **extra)

    def is_configured(self) -> bool:
        if is_sal_dry_run():
            # Hold Demo Dry-Run drafts cleanly instead of attempting real sends & marking them failed.
            return False
        if self._eligible is False:
            return False
        if not self.account_id:
            return False
        try:
            load_mail_endpoint(self._endpoint_path)
            return True
        except SalRuntimeError:
            return False

    async def test_connection(self) -> tuple[bool, str]:
        if is_sal_dry_run():
            return True, "Demo Dry-Run mode — no live email is sent."
        if not self.account_id:
            return False, "No Sal mail account linked. Connect an unmanaged Sal account under Set up → Inboxes."
        try:
            ep = load_mail_endpoint(self._endpoint_path)
        except SalRuntimeError as exc:
            return False, str(exc)
        try:
            async with self._http(ep.base_url, timeout=15.0) as client:
                resp = await client.get(
                    f"/v1/mail/test?account_id={quote(self.account_id, safe='')}",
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
        if is_sal_dry_run():
            return SendResult(ok=False, error="Demo Dry-Run mode — live sending is disabled.")
        if not self.account_id:
            return SendResult(ok=False, error="No Sal mail account linked to this inbox.")
        try:
            ep = load_mail_endpoint(self._endpoint_path)
        except SalRuntimeError as exc:
            return SendResult(ok=False, error=str(exc))

        payload = {
            "account_id": self.account_id,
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
        if is_sal_dry_run():
            return []
        if not self.account_id:
            raise SalMailReadError("No Sal mail account linked to this inbox.")
        try:
            ep = load_mail_endpoint(self._endpoint_path)
        except SalRuntimeError as exc:
            raise SalMailReadError(f"Sal mail bridge unavailable: {exc}") from exc

        query = f"/v1/mail/replies?account_id={quote(self.account_id, safe='')}&limit={int(limit)}"
        if self._last_uid > 0 and self._uid_validity > 0:
            query += f"&since_uid={self._last_uid}&uid_validity={self._uid_validity}"

        try:
            async with self._http(ep.base_url, timeout=45.0) as client:
                resp = await client.get(
                    query,
                    headers={"Authorization": f"Bearer {ep.token}"},
                )
        except (httpx.TransportError, OSError) as exc:
            raise SalMailReadError(f"Sal mail bridge read error: {exc}") from exc

        if resp.status_code >= 400:
            detail = ""
            try:
                detail = str((resp.json() or {}).get("error") or "")
            except ValueError:
                detail = resp.text[:200]
            raise SalMailReadError(f"Sal mail bridge HTTP {resp.status_code}: {detail}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise SalMailReadError("Sal mail bridge returned non-JSON replies payload.") from exc
        if not isinstance(data, dict) or data.get("ok") is False:
            raise SalMailReadError(str(data.get("error") if isinstance(data, dict) else "Invalid reply response"))

        uid_validity = int(data.get("uid_validity") or 0)
        highest_uid = int(data.get("highest_uid") or 0)
        if uid_validity > 0:
            if uid_validity != self._uid_validity:
                self._uid_validity = uid_validity
                self._last_uid = highest_uid
            elif highest_uid > self._last_uid:
                self._last_uid = highest_uid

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
