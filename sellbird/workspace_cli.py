"""Clean CLI contract for external hosts managing isolated Sellbird workspaces.

External launchers (such as desktop agent apps) invoke these subcommands instead
of reading or writing Sellbird's internal YAML files, token files, instance JSON,
or template directories directly.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml

from sellbird import brand, dashboard_auth, dashboard_instance, home
from sellbird.demo_seed import seed_home_demo
from sellbird.integrations.linkedin import expected_chromium_headless_shell_revision

CONTRACT_VERSION = 2


def _read_engine_version() -> str:
    try:
        return importlib.metadata.version("sellbird")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0+unknown"


def _read_build_commit() -> str:
    try:
        from sellbird import _build_info  # type: ignore[attr-defined]
        commit = str(getattr(_build_info, "COMMIT", "") or "").strip()
        if commit:
            return commit
    except ImportError:
        pass
    repo_root = Path(__file__).resolve().parent.parent
    if (repo_root / ".git").exists():
        try:
            out = subprocess.check_output(
                ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).strip()
            if out:
                return out
        except Exception:
            pass
    return "unknown"


def _read_playwright_version() -> str:
    try:
        return importlib.metadata.version("playwright")
    except importlib.metadata.PackageNotFoundError:
        return ""


def read_runtime_version() -> dict[str, Any]:
    """Return engine metadata and protocol/browser compatibility versions."""
    return {
        "engine_version": _read_engine_version(),
        "contract_version": CONTRACT_VERSION,
        "commit": _read_build_commit(),
        "playwright_version": _read_playwright_version(),
        "chromium_headless_shell_revision": expected_chromium_headless_shell_revision(),
    }


def _default_local_config(
    *,
    company: str,
    sender: str,
    timezone_name: str,
    brain_provider: str,
    mail_provider: str,
) -> dict[str, Any]:
    return {
        "brain": {
            "provider": brain_provider,
            "model": "",
        },
        "persona": {
            "name": sender,
            "company": company,
            "role": "Founder",
            "email": "",
            "linkedin": "",
            "tone": "direct, peer-to-peer, thoughtful, zero hype",
        },
        "product": {
            "name": company,
            "description": "",
            "pricing": "",
            "key_benefits": [],
            "objection_responses": {},
            "pain_points": [],
            "offer": {
                "primary": "",
                "entry": "",
                "goal": "book_call",
                "booking_method": "suggest_times",
                "booking_url": "",
                "meeting_duration": "15 minutes",
                "meeting_owner": sender,
            },
        },
        "icp": {
            "industries": [],
            "company_size": "1-50",
            "titles": [],
            "geography": ["United States"],
            "hiring_signals": [],
        },
        "channels": {
            "email": {
                "enabled": True,
                "provider": mail_provider,
                "max_daily_sends": 10,
                "require_approval": True,
                "send_to_risky": False,
                "max_bounce_rate": 0.05,
                "send_window": {
                    "start": "08:00",
                    "end": "17:00",
                    "weekdays_only": True,
                    "recipient_timezone": True,
                },
                "warmup": {
                    "start_date": "",
                    "min_days": 14,
                    "start_sends": 5,
                    "daily_increase": 3,
                    "dkim_selector": "",
                },
            },
            "linkedin": {
                "enabled": False,
                "max_daily_connections": 20,
                "max_daily_messages": 10,
            },
        },
        "usage": {
            "max_daily_claude_percent": 80,
            "heartbeat_interval_minutes": 15,
            "quiet_hours": {
                "start": "22:00",
                "end": "07:00",
                "timezone": timezone_name,
            },
        },
        "compliance": {
            "postal_address": "",
            "opt_out_line": "Not relevant? Just reply and I won't follow up.",
            "do_not_contact": [],
        },
    }


def _publish_file_exclusive(path: Path, text: str) -> bool:
    """Atomically publish ``path`` only if absent, refusing symlinks with no TOCTOU."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        return False
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp_name, path)
            return True
        except FileExistsError:
            return False
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def init_workspace(
    home_dir: Path,
    *,
    company: str,
    sender: str = "Founder",
    timezone_name: str = "UTC",
    brain_provider: str = "sal",
    mail_provider: str = "sal",
) -> dict[str, Any]:
    """Seed a workspace directory and write ``sellbird.local.yaml`` if absent."""
    home_dir = Path(home_dir)
    created = home.seed_home(home_dir, home.bundled_defaults())

    safe_company = company.replace("\r", " ").replace("\n", " ").strip() or "My Company"
    safe_sender = sender.replace("\r", " ").replace("\n", " ").strip() or "Founder"
    safe_tz = timezone_name.replace("\r", " ").replace("\n", " ").strip() or "UTC"
    safe_brain = brain_provider.strip() or "sal"
    safe_mail = mail_provider.strip() or "sal"

    local_cfg = home_dir / "sellbird.local.yaml"
    payload = _default_local_config(
        company=safe_company,
        sender=safe_sender,
        timezone_name=safe_tz,
        brain_provider=safe_brain,
        mail_provider=safe_mail,
    )
    rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    wrote_config = _publish_file_exclusive(local_cfg, rendered)

    return {
        "ok": True,
        "home": str(home_dir),
        "created_defaults": created,
        "created_local_config": wrote_config,
    }


def read_workspace_credentials(home_dir: Path, *, ensure: bool = True) -> dict[str, Any]:
    """Return local loopback credentials & running instance ID for ``home_dir``.

    Never creates tokens when ``ensure=False``. When ``ensure=True``, uses
    ``dashboard_auth.load_or_create_token`` so Sellbird owns all file permissions
    and atomic token publication.
    """
    data_dir = Path(home_dir) / "data"
    agent_path = data_dir / "agent-token"
    dashboard_path = data_dir / "dashboard-token"

    if ensure:
        home.ensure_private_data_dir(home_dir)
        agent_token = dashboard_auth.load_or_create_token(agent_path)
        dashboard_token = dashboard_auth.load_or_create_token(dashboard_path)
    else:
        agent_token = dashboard_auth.TokenStore(agent_path).peek()
        dashboard_token = dashboard_auth.TokenStore(dashboard_path).peek()

    info = dashboard_instance.read(data_dir)
    return {
        "agent_token": agent_token,
        "dashboard_token": dashboard_token,
        "instance": info.instance if info is not None else None,
        "host": info.host if info is not None else None,
        "port": info.port if info is not None else None,
    }


def read_guide() -> dict[str, Any]:
    """Return the packaged, brand-adapted feature guide JSON (read-only)."""
    guide_path = Path(__file__).resolve().parent / "guide" / "app_guide.json"
    doc = json.loads(guide_path.read_text(encoding="utf-8"))
    return brand.brand_guide_document(doc)


def cmd_workspace(args) -> None:
    from sellbird.paths import PROJECT_ROOT

    action = args.workspace_action
    if action == "init":
        result = init_workspace(
            PROJECT_ROOT,
            company=args.company,
            sender=args.sender,
            timezone_name=args.timezone,
            brain_provider=args.brain,
            mail_provider=args.mail,
        )
        if args.json:
            print(json.dumps(result))
        else:
            print(f"Initialized Sellbird workspace at {result['home']}")
        return

    if action == "credentials":
        result = read_workspace_credentials(PROJECT_ROOT, ensure=args.ensure)
        print(json.dumps(result))
        return

    if action == "version":
        print(json.dumps(read_runtime_version()))
        return

    if action == "guide":
        print(json.dumps(read_guide(), ensure_ascii=False))
        return

    if action == "reset-demo":
        db_path = seed_home_demo(PROJECT_ROOT, quiet=args.json)
        if args.json:
            print(json.dumps({"ok": True, "db_path": str(db_path)}))
        return

    raise ValueError(f"Unknown workspace action: {action}")
