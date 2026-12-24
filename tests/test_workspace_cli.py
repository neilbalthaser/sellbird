"""Tests for the ``sellbird workspace`` CLI firewall contract, file safety, and hostPrompt."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from sellbird import dashboard_instance, home
from sellbird.demo_seed import seed_home_demo
from sellbird.home import seed_home as REAL_SEED_HOME
from sellbird.workspace_cli import init_workspace, read_workspace_credentials


def test_init_workspace_seeds_defaults_and_skips_generated_skills(tmp_path, monkeypatch):
    source = tmp_path / "defaults"
    (source / "prompts").mkdir(parents=True)
    (source / "skills").mkdir(parents=True)
    (source / "sellbird.yaml").write_text("brain:\n  provider: claude\n", encoding="utf-8")
    (source / ".env.example").write_text("# example\n", encoding="utf-8")
    (source / "prompts" / "writer.md").write_text("prompt", encoding="utf-8")
    (source / "skills" / "sales_methodology.md").write_text("stock", encoding="utf-8")
    (source / "skills" / "product_knowledge.md").write_text("demo-only", encoding="utf-8")
    (source / "skills" / "competitive_intel.md").write_text("demo-only", encoding="utf-8")

    monkeypatch.setattr(home, "seed_home", REAL_SEED_HOME)  # conftest stubs it out
    monkeypatch.setattr(home, "bundled_defaults", lambda: source)

    ws_home = tmp_path / "ws"
    res = init_workspace(
        ws_home,
        company="Acme: Legal *2026\nInc",
        sender="-Jane Doe",
        timezone_name="America/Los_Angeles",
        brain_provider="sal",
        mail_provider="sal",
    )

    assert res["ok"] is True
    assert res["created_local_config"] is True
    assert "sellbird.yaml" in res["created_defaults"]
    assert (ws_home / "sellbird.yaml").is_file()
    assert (ws_home / "prompts" / "writer.md").is_file()
    assert (ws_home / "skills" / "sales_methodology.md").is_file()
    assert not (ws_home / "skills" / "product_knowledge.md").exists()
    assert not (ws_home / "skills" / "competitive_intel.md").exists()
    if os.name != "nt":
        assert stat.S_IMODE((ws_home / "data").stat().st_mode) == 0o700

    cfg = yaml.safe_load((ws_home / "sellbird.local.yaml").read_text(encoding="utf-8"))
    assert cfg["brain"]["provider"] == "sal"
    assert cfg["channels"]["email"]["provider"] == "sal"
    assert cfg["channels"]["email"]["send_window"] == {
        "start": "08:00",
        "end": "17:00",
        "weekdays_only": True,
        "recipient_timezone": True,
    }
    assert cfg["persona"]["company"] == "Acme: Legal *2026 Inc"
    assert cfg["persona"]["name"] == "-Jane Doe"
    assert cfg["usage"]["quiet_hours"]["timezone"] == "America/Los_Angeles"

    # Re-running init never overwrites existing sellbird.local.yaml
    (ws_home / "sellbird.local.yaml").write_text("custom: true\n", encoding="utf-8")
    res2 = init_workspace(ws_home, company="Other Co")
    assert res2["created_local_config"] is False
    assert (ws_home / "sellbird.local.yaml").read_text(encoding="utf-8") == "custom: true\n"


def test_read_workspace_credentials_creates_tokens_and_reads_instance(tmp_path):
    ws_home = tmp_path / "ws"
    creds0 = read_workspace_credentials(ws_home, ensure=False)
    assert creds0["agent_token"] is None
    assert creds0["dashboard_token"] is None
    assert not ws_home.exists()

    creds1 = read_workspace_credentials(ws_home, ensure=True)
    assert creds1["agent_token"]
    assert creds1["dashboard_token"]
    assert creds1["agent_token"] != creds1["dashboard_token"]
    assert creds1["instance"] is None
    if os.name != "nt":
        assert stat.S_IMODE((ws_home / "data").stat().st_mode) == 0o700
        assert stat.S_IMODE((ws_home / "data" / "agent-token").stat().st_mode) == 0o600
        assert stat.S_IMODE((ws_home / "data" / "dashboard-token").stat().st_mode) == 0o600

    # Second read returns identical persisted tokens
    creds2 = read_workspace_credentials(ws_home, ensure=False)
    assert creds2["agent_token"] == creds1["agent_token"]
    assert creds2["dashboard_token"] == creds1["dashboard_token"]

    # After dashboard_instance writes dashboard.json, credentials reports it
    dashboard_instance.write(ws_home / "data", host="127.0.0.1", port=5555, instance="inst-abc123")
    creds3 = read_workspace_credentials(ws_home, ensure=False)
    assert creds3["instance"] == "inst-abc123"
    assert creds3["host"] == "127.0.0.1"
    assert creds3["port"] == 5555


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks and chmod semantics")
def test_symlink_guards_in_home_workspace_and_demo_seed(tmp_path, monkeypatch):
    # 1. home.seed_home refuses symlinked skills/ directory
    source = tmp_path / "defaults"
    (source / "skills").mkdir(parents=True)
    (source / "skills" / "sales_methodology.md").write_text("stock", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    (ws1 / "skills").symlink_to(outside)
    created = REAL_SEED_HOME(ws1, source)
    assert "skills/sales_methodology.md" not in created
    assert not (outside / "sales_methodology.md").exists()

    # 2. init_workspace refuses symlinked sellbird.local.yaml without following it
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    outside_cfg = outside / "target.yaml"
    (ws2 / "sellbird.local.yaml").symlink_to(outside_cfg)
    monkeypatch.setattr(home, "seed_home", REAL_SEED_HOME)
    monkeypatch.setattr(home, "bundled_defaults", lambda: source)
    res = init_workspace(ws2, company="NoFollow")
    assert res["created_local_config"] is False
    assert not outside_cfg.exists()

    # 3. demo_seed refuses dangling symlink at data/sellbird.db
    ws3 = tmp_path / "ws3"
    (ws3 / "data").mkdir(parents=True)
    outside_db = outside / "pwned.db"
    (ws3 / "data" / "sellbird.db").symlink_to(outside_db)
    with pytest.raises(OSError, match="symlink"):
        seed_home_demo(ws3, quiet=True)
    assert not outside_db.exists()


def test_workspace_cli_end_to_end_subprocess(tmp_path):
    ws_home = tmp_path / "cli_ws"
    env = os.environ.copy()
    env["SELLBIRD_HOME"] = str(ws_home)
    env["HARVEY_TEST_LEGACY"] = "1"  # verify carry-over logs stay off stdout

    def run_cli(*args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "sellbird", "workspace", *args],
            env=env,
            capture_output=True,
            text=True,
            check=check,
        )

    # Read-only credentials before init must NOT create the workspace directory or files
    pre_creds = json.loads(run_cli("credentials", "--json").stdout)
    assert pre_creds["agent_token"] is None
    assert pre_creds["dashboard_token"] is None
    assert not ws_home.exists()

    # Leading-hyphen values + YAML special chars work with --opt=value syntax,
    # and created_defaults is accurately populated (not swallowed by cli.main pre-seeding)
    init_out = json.loads(run_cli(
        "init",
        "--company=-Test: Co *1",
        "--sender=--Neil",
        "--timezone=America/Los_Angeles",
        "--brain=sal",
        "--mail=sal",
        "--json",
    ).stdout)
    assert init_out["ok"] is True
    assert init_out["created_local_config"] is True
    assert "sellbird.yaml" in init_out["created_defaults"]

    cfg = yaml.safe_load((ws_home / "sellbird.local.yaml").read_text(encoding="utf-8"))
    assert cfg["persona"]["company"] == "-Test: Co *1"
    assert cfg["persona"]["name"] == "--Neil"

    creds_out = json.loads(run_cli("credentials", "--ensure", "--json").stdout)
    assert len(creds_out["agent_token"]) >= 43
    assert len(creds_out["dashboard_token"]) >= 43

    # Invalid provider choices fail fast with non-zero exit & stderr
    bad_brain = run_cli("init", "--company=X", "--brain=invalid_provider", check=False)
    assert bad_brain.returncode != 0
    assert bad_brain.stderr.strip()

    bad_mail = run_cli("init", "--company=X", "--mail=invalid_mail", check=False)
    assert bad_mail.returncode != 0
    assert bad_mail.stderr.strip()

    # Self-contained demo seeding populates config, product_knowledge.md, and DB in an isolated home
    demo_home = tmp_path / "demo_ws"
    demo_env = env.copy()
    demo_env["SELLBIRD_HOME"] = str(demo_home)
    demo_proc = subprocess.run(
        [sys.executable, "-m", "sellbird", "workspace", "reset-demo", "--json"],
        env=demo_env,
        capture_output=True,
        text=True,
        check=True,
    )
    demo_out = json.loads(demo_proc.stdout)
    assert demo_out["ok"] is True
    assert Path(demo_out["db_path"]).is_file()
    assert (demo_home / "sellbird.yaml").is_file()
    assert (demo_home / "sellbird.local.yaml").is_file()
    assert (demo_home / "skills" / "product_knowledge.md").is_file()
    demo_cfg = yaml.safe_load((demo_home / "sellbird.local.yaml").read_text(encoding="utf-8"))
    assert demo_cfg["brain"]["provider"] == "sal"
    assert demo_cfg["channels"]["email"]["provider"] == "sal"
    assert demo_cfg["persona"]["company"] == "LegalTechSkills"


@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod 0500 read-only test")
def test_workspace_cli_errors_go_to_stderr(tmp_path):
    ro_parent = tmp_path / "readonly"
    ro_parent.mkdir()
    os.chmod(ro_parent, 0o500)
    try:
        env = os.environ.copy()
        env["SELLBIRD_HOME"] = str(ro_parent / "cant_create")
        proc = subprocess.run(
            [sys.executable, "-m", "sellbird", "workspace", "init", "--company=X", "--json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert proc.stdout.strip() == ""
        assert proc.stderr.strip() != ""
    finally:
        os.chmod(ro_parent, 0o700)


def test_web_app_uses_generic_host_prompt_handler():
    import sellbird

    app_js = (Path(sellbird.__file__).resolve().parent / "web" / "app.js").read_text(encoding="utf-8")
    assert "messageHandlers.hostPrompt" in app_js
    assert "messageHandlers.salPrompt" not in app_js
    for host_tool in ("sellbird_workspace", "sellbird_people", "sellbird_outreach", "sellbird_social"):
        assert host_tool not in app_js


def test_brand_rendering_defaults_and_custom_app_name(monkeypatch):
    import sellbird
    from sellbird import brand

    raw_html = (Path(sellbird.__file__).resolve().parent / "web" / "index.html").read_text(encoding="utf-8")

    # Default (unset) keeps Sellbird branding and injects meta tag
    monkeypatch.delenv("SELLBIRD_APP_NAME", raising=False)
    assert brand.app_name() == "Sellbird"
    assert brand.is_custom_brand() is False
    default_html = brand.render_branded_html(raw_html)
    assert '<meta name="app-display-name" content="Sellbird">' in default_html
    assert '<span class="logo" role="img" aria-label="Sellbird"></span>' in default_html

    # Custom host display name replaces header wordmark, titles, and visible prose cleanly
    monkeypatch.setenv("SELLBIRD_APP_NAME", "AcmeOutreach")
    assert brand.app_name() == "AcmeOutreach"
    assert brand.is_custom_brand() is True
    branded_html = brand.render_branded_html(raw_html)
    assert '<meta name="app-display-name" content="AcmeOutreach">' in branded_html
    assert "<title>AcmeOutreach</title>" in branded_html
    assert '<span class="logo-text">AcmeOutreach</span>' in branded_html
    assert 'aria-label="AcmeOutreach, Today"' in branded_html
    assert "'acmeoutreach-never-email.csv'" in branded_html
    assert "What is AcmeOutreach?" in branded_html
    assert "Everything AcmeOutreach does" in branded_html
    assert "@sellbirdagent" not in branded_html
    # Honest AGPL-3.0 engine attribution and source link stay intact in About
    assert "powered by the Sellbird open-source outreach engine (AGPL-3.0)" in branded_html
    assert "https://github.com/neilbalthaser/sellbird" in branded_html

    # Escapes HTML special characters and backslashes safely (no regex backreference crash)
    monkeypatch.setenv("SELLBIRD_APP_NAME", 'Acme\\1<Outreach>&"1"\\g<0>\n')
    escaped_html = brand.render_branded_html(raw_html)
    assert 'content="Acme\\1&lt;Outreach&gt;&amp;&quot;1&quot;\\g&lt;0&gt;"' in escaped_html
    assert '<span class="logo-text">Acme\\1&lt;Outreach&gt;&amp;&quot;1&quot;\\g&lt;0&gt;</span>' in escaped_html


def test_ui_theme_and_host_display_fonts(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import sellbird
    from sellbird import brand, dashboard

    raw_html = (Path(sellbird.__file__).resolve().parent / "web" / "index.html").read_text(encoding="utf-8")

    # Unset -> standalone default untouched
    monkeypatch.delenv("SELLBIRD_THEME", raising=False)
    monkeypatch.delenv("SELLBIRD_FONT_DIR", raising=False)
    monkeypatch.delenv("SELLBIRD_DISPLAY_FONTS", raising=False)
    assert brand.ui_theme() == ""
    assert brand.host_display_fonts() == {}
    plain = brand.render_branded_html(raw_html)
    assert "data-ui-theme=" not in plain
    assert "/static/themes/" not in plain
    assert "host-display-fonts" not in plain

    # Invalid / path-traversal theme names are rejected silently
    for bad in ("../app", "nonexistent", "editorial.css", "EDITORIAL/../../x"):
        monkeypatch.setenv("SELLBIRD_THEME", bad)
        assert brand.ui_theme() == ""

    # Valid bundled theme injects attribute + stylesheet link
    monkeypatch.setenv("SELLBIRD_THEME", "editorial")
    assert brand.ui_theme() == "editorial"
    themed = brand.render_branded_html(raw_html)
    assert '<html lang="en" data-ui-theme="editorial">' in themed
    assert '<link rel="stylesheet" href="/static/themes/editorial.css">' in themed

    # Host display fonts: valid slots served, traversal/disallowed extensions rejected
    font_dir = tmp_path / "fonts"
    font_dir.mkdir()
    outside = tmp_path / "escape.ttf"
    outside.write_bytes(b"OUTSIDE")
    (font_dir / "serif-light.ttf").write_bytes(b"TTF-LIGHT")
    (font_dir / "serif-regular.ttf").write_bytes(b"TTF-REG")
    (font_dir / "bad.py").write_bytes(b"print(1)")

    monkeypatch.setenv("SELLBIRD_FONT_DIR", str(font_dir))
    monkeypatch.setenv(
        "SELLBIRD_DISPLAY_FONTS",
        "light:serif-light.ttf,regular:../escape.ttf,italic:bad.py",
    )
    resolved = brand.host_display_fonts()
    assert list(resolved.keys()) == ["light"]
    assert resolved["light"][0] == (font_dir / "serif-light.ttf").resolve()

    html_with_fonts = brand.render_branded_html(raw_html)
    assert "font-family:'HostDisplay'" in html_with_fonts
    assert "/static/host-font/light" in html_with_fonts
    assert "/static/host-font/regular" not in html_with_fonts

    # Serve theme, vendored OFL woff2 fonts, and host-font slot via loopback FastAPI routes
    client = TestClient(dashboard.app, base_url="http://127.0.0.1:5555")
    r_css = client.get("/static/themes/editorial.css")
    assert r_css.status_code == 200 and "text/css" in r_css.headers["content-type"]
    for woff in (
        "/static/fonts/google-sans.woff2",
        "/static/fonts/google-sans-italic.woff2",
        "/static/fonts/jetbrains-mono-regular.woff2",
        "/static/fonts/jetbrains-mono-medium.woff2",
    ):
        r_font = client.get(woff)
        assert r_font.status_code == 200 and r_font.headers["content-type"] == "font/woff2"

    r_host = client.get("/static/host-font/light")
    assert r_host.status_code == 200 and r_host.content == b"TTF-LIGHT"
    assert r_host.headers["content-type"] == "font/ttf"
    assert client.get("/static/host-font/regular").status_code == 404
    assert client.get("/static/host-font/evil").status_code == 404


def test_app_js_escapes_hostile_app_name_in_html_builders():
    import re
    import shutil

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    import sellbird

    source = (Path(sellbird.__file__).resolve().parent / "web" / "app.js").read_text(encoding="utf-8")
    funcs = [
        re.search(rf"^function {name}\(.*?^}}\n", source, re.S | re.M).group(0)
        for name in ("escHtml", "appNameHtml", "sendingModeBanner", "sendingModeCard")
    ]
    script = (
        'const document = { querySelector: () => ({ content: "<img src=x onerror=alert(1)>&" }) };\n'
        'const icon = () => "";\n'
        + re.search(r"^function appName\(.*?^}\n", source, re.S | re.M).group(0)
        + "\n".join(funcs)
        + '\nlet _modeBusy = false, _autopilotArmed = false;'
        + '\nconst mode = {mode: "approval", provider: "gmail", file: "sellbird.local.yaml", your_domains: [], booking_page: "", held: 0};'
        + '\nconst out = sendingModeBanner(mode) + sendingModeCard(mode);'
        + '\nif (out.includes("<img")) throw new Error("Unescaped HTML in output: " + out);'
        + '\nif (!out.includes("&lt;img src=x onerror=alert(1)&gt;&amp;")) throw new Error("Expected escaped app name");'
        + '\nprocess.stdout.write("XSS-ESCAPED-OK");'
    )
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True, timeout=30)
    assert res.stdout == "XSS-ESCAPED-OK"


def test_workspace_version_cli_returns_pure_json(tmp_path):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "SELLBIRD_HOME": str(tmp_path / "ws"),
    }
    res = subprocess.run(
        [sys.executable, "-m", "sellbird", "workspace", "version", "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    from sellbird.workspace_cli import CONTRACT_VERSION
    assert data["contract_version"] == CONTRACT_VERSION
    assert isinstance(data["engine_version"], str) and data["engine_version"]
    assert isinstance(data["commit"], str) and data["commit"]
    assert isinstance(data["playwright_version"], str) and data["playwright_version"]
    assert isinstance(data["chromium_headless_shell_revision"], str) and data["chromium_headless_shell_revision"].isdigit()


def test_tray_dependencies_are_optional_in_pyproject():
    import tomllib

    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    meta = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = [d.lower() for d in meta["project"]["dependencies"]]
    assert not any(d.startswith("pystray") for d in deps)
    assert not any(d.startswith("pillow") for d in deps)
    tray_extra = [d.lower() for d in meta["project"]["optional-dependencies"]["tray"]]
    assert any(d.startswith("pystray") for d in tray_extra)
    assert any(d.startswith("pillow") for d in tray_extra)


def test_linkedin_browser_unavailable_when_missing_or_mismatched(tmp_path, monkeypatch):
    import asyncio
    from sellbird.integrations import linkedin as li

    rev = li.expected_chromium_headless_shell_revision()
    assert rev.isdigit()

    # With SELLBIRD_DISABLE_SYSTEM_BROWSERS=1 and unset PLAYWRIGHT_BROWSERS_PATH -> unavailable
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setenv("SELLBIRD_DISABLE_SYSTEM_BROWSERS", "1")
    assert li.linkedin_browser_available() is False
    with pytest.raises(li.LinkedInBrowserUnavailable) as exc_info:
        asyncio.run(li.LinkedInAutomation("a@example.com", "secret").start())
    assert exc_info.value.code == "linkedin_browser_unavailable"

    # Standalone fallback (SELLBIRD_DISABLE_SYSTEM_BROWSERS unset) checks default OS cache
    monkeypatch.delenv("SELLBIRD_DISABLE_SYSTEM_BROWSERS", raising=False)
    fake_cache = tmp_path / "default-cache"
    default_exe = fake_cache / f"chromium_headless_shell-{rev}" / "chrome-headless-shell"
    default_exe.parent.mkdir(parents=True)
    default_exe.write_text("#!/bin/sh\nexit 0\n")
    default_exe.chmod(0o755)
    monkeypatch.setattr(li, "_default_playwright_cache_dir", lambda: fake_cache)
    assert li.linkedin_browser_available() is True

    # Mismatched explicit PLAYWRIGHT_BROWSERS_PATH -> unavailable even when default cache has a browser
    wrong_dir = tmp_path / "browsers"
    wrong_exe = wrong_dir / "chromium_headless_shell-999999" / "chrome-headless-shell"
    wrong_exe.parent.mkdir(parents=True)
    wrong_exe.write_text("#!/bin/sh\nexit 0\n")
    wrong_exe.chmod(0o755)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(wrong_dir))
    assert li.linkedin_browser_available() is False

    # Matching explicit PLAYWRIGHT_BROWSERS_PATH -> available even with SELLBIRD_DISABLE_SYSTEM_BROWSERS=1
    monkeypatch.setenv("SELLBIRD_DISABLE_SYSTEM_BROWSERS", "1")
    good_exe = wrong_dir / f"chromium_headless_shell-{rev}" / "chrome-headless-shell-mac-arm64" / "chrome-headless-shell"
    good_exe.parent.mkdir(parents=True)
    good_exe.write_text("#!/bin/sh\nexit 0\n")
    good_exe.chmod(0o755)
    assert li.linkedin_browser_available() is True
    assert li.find_chromium_headless_shell() == good_exe


def test_scout_skips_linkedin_cleanly_when_browser_unavailable(monkeypatch, caplog):
    import asyncio
    import logging
    from types import SimpleNamespace
    from sellbird.agents.scout import Scout

    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setenv("SELLBIRD_DISABLE_SYSTEM_BROWSERS", "1")
    scout = Scout.__new__(Scout)
    scout.env = SimpleNamespace(linkedin_email="user@example.com", linkedin_password="pw")
    with caplog.at_level(logging.WARNING, logger="sellbird.scout"):
        count = asyncio.run(scout._prospect_via_linkedin())
    assert count == 0
    assert any("Skipping LinkedIn prospecting" in r.message for r in caplog.records)


def test_dashboard_exposes_linkedin_browser_unavailable(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import sellbird.dashboard as dash

    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setenv("SELLBIRD_DISABLE_SYSTEM_BROWSERS", "1")
    monkeypatch.setattr(dash, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(dash, "DB_PATH", tmp_path / "dash.db")
    dash.token_store.configure(tmp_path / "data" / "dashboard-token")
    token = dash.token_store.get()
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(dash.app, base_url="http://127.0.0.1:5555") as client:
        creds = client.get("/api/settings", headers=headers)
        assert creds.status_code == 200
        cdata = creds.json()
        assert cdata["linkedin_browser_available"] is False
        assert cdata["linkedin_browser_error_code"] == "linkedin_browser_unavailable"

        setup = client.get("/api/setup-status", headers=headers)
        assert setup.status_code == 200
        li_check = next(c for c in setup.json()["checks"] if c["id"] == "linkedin")
        assert li_check["browser_available"] is False
        assert li_check["error_code"] == "linkedin_browser_unavailable"
