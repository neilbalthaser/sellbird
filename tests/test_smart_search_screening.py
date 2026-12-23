"""Tests for local-first BDR smart search, unified hygiene, AI screening gate,
DuckDuckGo-first + capped Serper failover, Reoon quality/daily caps, and
overnight research-only mode."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from sellbird.agents.scout import Scout
from sellbird.collectors.discover import is_junk, is_non_company_url
from sellbird.collectors.qualify import (
    EvidenceDossier,
    QualificationResult,
    build_evidence_dossier,
    deterministic_precheck,
    qualify_company,
    read_company_site,
)
from sellbird.collectors.query_planner import _clean_query, icp_fingerprint, plan_search_queries
from sellbird.config import (
    BrainConfig,
    ChannelsConfig,
    EmailChannelConfig,
    EnvConfig,
    ICPConfig,
    PersonaConfig,
    ProductConfig,
    QuietHoursConfig,
    SellbirdConfig,
    UsageConfig,
    company_size_upper,
    scout_policy,
)
from sellbird.main import researches_through_quiet_hours
from sellbird.offer import company_view, save_company
from sellbird.state import StateManager


def _make_config(
    *,
    brain_provider: str = "sal",
    research_overnight: bool | None = None,
    max_serper: int = 50,
    max_email_checks: int = 50,
    company_size: str = "1-5 employees",
    criteria: list[str] | None = None,
    exclusions: list[str] | None = None,
) -> SellbirdConfig:
    return SellbirdConfig(
        brain=BrainConfig(provider=brain_provider),
        persona=PersonaConfig(
            name="Neil", company="HelloPartner", role="Founder",
            email="neil@hellopartner.ai", linkedin="", tone="direct",
        ),
        product=ProductConfig(
            name="Sal",
            description="Local AI sales agent that finds prospects and drafts outreach for solo founders.",
            pricing="$9.99/mo",
            key_benefits=["Automated prospecting", "Personalized cold outreach"],
            objection_responses={},
        ),
        icp=ICPConfig(
            industries=["SaaS", "Design services", "Consulting Services"],
            company_size=company_size,
            titles=["Founder", "Co-founder", "CEO", "Owner"],
            geography=["United States", "Canada"],
            criteria=criteria if criteria is not None else [
                "Founder or owner personally does sales",
                "No dedicated sales team",
            ],
            exclusions=exclusions if exclusions is not None else [
                "M&A advisory", "PE or VC funds", "Job boards", "AI sales tools",
            ],
        ),
        channels=ChannelsConfig(email=EmailChannelConfig(provider="sal")),
        usage=UsageConfig(
            quiet_hours=QuietHoursConfig(research_overnight=research_overnight),
            max_daily_serper_searches=max_serper,
            max_daily_email_checks=max_email_checks,
        ),
    )


class _StubBrain:
    def __init__(self, responses):
        self._responses = list(responses)
        self.prompts: list[str] = []
        self.paused_reason = ""

    def load_skills_for_agent(self, _name: str) -> str:
        return ""

    async def think_json(self, prompt: str, **_kw):
        self.prompts.append(prompt)
        if not self._responses:
            return None
        nxt = self._responses.pop(0)
        return nxt(prompt) if callable(nxt) else nxt


# ── 1. Unified junk & non-company URL filtering ──

@pytest.mark.parametrize("url", [
    "https://www.l40.com/insights/best-saas-m-a-advisory-firms",
    "https://procloser.ai/blog/best-ma-advisors-mid-market",
    "https://agentjesse.ai/lists/top-100-venture-capital-firms",
    "https://www.prnewswire.com/news-releases/keybanc-saas-survey.html",
    "https://himalayas.app/companies/pine-services",
    "https://privateequitylist.com/investors/private-equity-firms",
    "https://busyless.space/blog/b2b-seo-agencies",
])
def test_non_company_urls_and_aggregators_are_rejected(url):
    assert is_junk("", url=url) or is_non_company_url(url)


@pytest.mark.parametrize("domain,url", [
    ("microinvoice.example", "https://microinvoice.example/"),
    ("tinycrm.example", "https://tinycrm.example/pricing"),
    ("founderstool.example", "https://founderstool.example/about"),
])
def test_real_company_pages_pass_unified_junk_filter(domain, url):
    assert not is_junk(domain, url=url)
    assert not is_non_company_url(url)


# ── 2. Policy, size parser, ICP criteria/exclusions & fingerprint ──

def test_company_size_upper_and_scout_policy():
    assert company_size_upper("1-5 employees") == 5
    assert company_size_upper("10-200") == 200
    assert company_size_upper("") is None

    local_cfg = _make_config(brain_provider="sal")
    local_pol = scout_policy(local_cfg)
    assert local_pol.is_local is True
    assert local_pol.research_overnight is True
    assert local_pol.max_queries_per_cycle > 3
    assert researches_through_quiet_hours(local_cfg) is True

    cloud_cfg = _make_config(brain_provider="claude")
    cloud_pol = scout_policy(cloud_cfg)
    assert cloud_pol.is_local is False
    assert cloud_pol.research_overnight is False
    assert cloud_pol.max_queries_per_cycle == 3
    assert researches_through_quiet_hours(cloud_cfg) is False

    # Explicit override respected
    off_local = _make_config(brain_provider="sal", research_overnight=False)
    assert scout_policy(off_local).research_overnight is False


def test_icp_criteria_and_exclusions_roundtrip_and_fingerprint(tmp_path):
    cfg_file = tmp_path / "sellbird.local.yaml"
    cfg_file.write_text(
        "persona: {name: A, company: B, role: C, email: a@b.com, linkedin: '', tone: direct}\n"
        "product: {name: P, description: D, pricing: '', key_benefits: [], objection_responses: {}}\n"
        "icp: {industries: [SaaS], company_size: 1-5, titles: [Founder], geography: [US]}\n",
        encoding="utf-8",
    )
    saved = save_company(cfg_file, "icp", {
        "industries": ["SaaS"],
        "titles": ["Founder"],
        "company_size": "1-5 employees",
        "geography": ["United States"],
        "criteria": ["Founder does own sales"],
        "exclusions": ["M&A advisory"],
    })
    assert saved["criteria"] == ["Founder does own sales"]
    assert saved["exclusions"] == ["M&A advisory"]

    c1 = _make_config(criteria=["Founder does own sales"])
    c2 = _make_config(criteria=["Uses Stripe"])
    assert icp_fingerprint(c1, root=tmp_path) != icp_fingerprint(c2, root=tmp_path)
    view = company_view(c1, tmp_path)
    assert view["icp"]["criteria"] == ["Founder does own sales"]


# ── 3. Smart query planner: clean queries, rotation, rejection feedback ──

@pytest.mark.asyncio
async def test_query_planner_strips_listicles_and_rotates(tmp_path):
    state = StateManager(db_path=str(tmp_path / "test.db"))
    await state.init_db()
    cfg = _make_config()
    h = icp_fingerprint(cfg, root=tmp_path)
    await state.record_discovery_query(icp_hash=h, query="bootstrapped b2b invoicing founder", backend="ddg")
    await state.record_discovery_evaluation(
        domain="windsordrake.com", icp_hash=h, verdict="reject",
        company_type="advisory", reason="Sell-side M&A advisory firm.",
    )

    brain = _StubBrain([
        {
            "queries": [
                "bootstrapped b2b invoicing founder",  # duplicate -> dropped
                'top "SaaS" companies United States',  # listicle -> dropped
                '"SaaS" "1-5 employees" pricing',      # literal size stripped
                "indie b2b analytics founder pricing -advisory",
                "solo founder design studio retainer US",
            ]
        }
    ])
    queries = await plan_search_queries(brain, state, cfg, count=3, icp_hash=h)
    assert len(queries) == 3
    assert all("top " not in q.lower() for q in queries)
    assert all("1-5 employees" not in q.lower() for q in queries)
    assert "bootstrapped b2b invoicing founder" not in queries
    # Prompt included recent rejection feedback for pivoting
    assert "windsordrake.com" in brain.prompts[0]


# ── 4. Shared site reader + deterministic + AI screening gate ──

@pytest.mark.asyncio
async def test_shared_site_reader_caches_pages_and_catches_challenge():
    calls: list[str] = []
    pages = {
        "https://acme.example": httpx.Response(
            200,
            text=(
                "<html><head><title>Acme Tool</title>"
                "<meta name='description' content='Simple time tracking for solo freelancers.'></head>"
                "<body><h1>Simple Time Tracking</h1>"
                "<a href='/about'>About</a><a href='/pricing'>Pricing</a></body></html>"
            ),
            request=httpx.Request("GET", "https://acme.example"),
        ),
        "https://acme.example/about": httpx.Response(
            200,
            text="<html><body><h1>About</h1><p>Founded by Jane Doe, Founder &amp; CEO.</p></body></html>",
            request=httpx.Request("GET", "https://acme.example/about"),
        ),
        "https://acme.example/pricing": httpx.Response(
            200,
            text="<html><body><h1>Pricing</h1><p>$19/month self-serve.</p></body></html>",
            request=httpx.Request("GET", "https://acme.example/pricing"),
        ),
    }

    async def fake_fetch(url: str):
        calls.append(url)
        return pages.get(url)

    cache: dict = {}
    site1 = await read_company_site("acme.example", fetch_fn=fake_fetch, site_cache=cache)
    count_after_first = len(calls)
    site2 = await read_company_site("acme.example", fetch_fn=fake_fetch, site_cache=cache)
    assert site1 is site2
    assert len(calls) == count_after_first  # zero duplicate downloads
    assert len(site1["pages"]) == 3

    # Bot challenge rejected deterministically
    async def challenge_fetch(url: str):
        return httpx.Response(
            202,
            text="<html><title>Just a moment...</title><body>Checking your browser</body></html>",
            request=httpx.Request("GET", url),
        )

    ch_site = await read_company_site("f6s-like.example", fetch_fn=challenge_fetch)
    dossier = await build_evidence_dossier("f6s-like.example", ch_site, read_ats=False)
    res = deterministic_precheck("f6s-like.example", dossier, _make_config())
    assert res is not None and res.verdict == "reject" and res.company_type == "challenged"


def test_deterministic_size_ceiling_rejects_large_team():
    cfg = _make_config(company_size="1-5 employees")
    large = EvidenceDossier(domain="bigcorp.example", name="BigCorp", pages_read=2, team_roster_count=35)
    res = deterministic_precheck("bigcorp.example", large, cfg)
    assert res is not None and res.verdict == "reject" and res.company_type == "too_large"

    # Missing team page (0 people listed) is NEVER rejected deterministically
    minimal = EvidenceDossier(domain="solosaas.example", name="SoloSaaS", pages_read=1, team_roster_count=0)
    assert deterministic_precheck("solosaas.example", minimal, cfg) is None


@pytest.mark.asyncio
async def test_ai_screening_rejects_bad_types_and_keeps_unknown_micro_founder():
    cfg = _make_config()

    async def fake_fetch(url: str):
        html_by_host = {
            "windsordrake.example": "<html><title>Windsor Drake</title><body><h1>Sell-Side M&amp;A Advisory for SaaS</h1></body></html>",
            "agentjesse.example": "<html><title>Agent Jesse</title><body><h1>AI Sales Agent for Founders</h1></body></html>",
            "quietfounder.example": "<html><title>QuietBooks</title><body><h1>Simple bookkeeping app for indie consultants</h1></body></html>",
        }
        for host, body in html_by_host.items():
            if url == f"https://{host}":
                return httpx.Response(200, text=body, request=httpx.Request("GET", url))
        return None

    brain = _StubBrain([
        {
            "verdict": "reject", "company_type": "advisory",
            "actual_industry": "M&A Advisory", "estimated_size": "6-20",
            "fit_score": 10, "reason": "Sell-side M&A advisory firm serving SaaS exits.",
            "bdr_brief": "",
        },
        {
            "verdict": "reject", "company_type": "competitor",
            "actual_industry": "AI Sales Software", "estimated_size": "1-5",
            "fit_score": 5, "reason": "Direct competitor building an AI sales agent.",
            "bdr_brief": "",
        },
        {
            "verdict": "accept", "company_type": "saas",
            "actual_industry": "Bookkeeping SaaS", "estimated_size": "unknown",
            "fit_score": 62,
            "criteria_assessment": {"Founder or owner personally does sales": "unknown"},
            "reason": "Genuine bookkeeping product; headcount not stated (unknown).",
            "bdr_brief": "Builds lightweight bookkeeping software for solo consultants.",
        },
    ])

    r1 = await qualify_company(brain, "windsordrake.example", cfg, fetch_fn=fake_fetch, read_ats=False)
    r2 = await qualify_company(brain, "agentjesse.example", cfg, fetch_fn=fake_fetch, read_ats=False)
    r3 = await qualify_company(brain, "quietfounder.example", cfg, fetch_fn=fake_fetch, read_ats=False)

    assert r1.verdict == "reject" and r1.company_type == "advisory"
    assert r2.verdict == "reject" and r2.company_type == "competitor"
    assert r3.verdict == "accept" and r3.estimated_size == "unknown" and r3.fit_score == 62


# ── 5. Scout: DDG-first + capped Serper failover + Reoon high-fit & daily cap ──

@pytest.mark.asyncio
async def test_scout_ddg_first_and_capped_serper_failover(tmp_path):
    state = StateManager(db_path=str(tmp_path / "test.db"))
    await state.init_db()
    cfg = _make_config(max_serper=1)
    env = EnvConfig(serper_api_key="serper_test_key")
    scout = Scout(_StubBrain([]), state, cfg, env)

    order: list[str] = []

    async def ddg_ok(q):
        order.append("ddg")
        return [("https://good.example", "Good")]

    async def serper_stub(q, key):
        order.append("serper")
        return [("https://backup.example", "Backup")]

    scout._search_duckduckgo = ddg_ok
    scout._search_serper = serper_stub

    # 1. DDG succeeds -> Serper is NOT called
    r1 = await scout._web_search("query one")
    assert r1[0][0] == "https://good.example"
    assert order == ["ddg"]
    assert await state.daily_counter_get("serper_searches") == 0

    # 2. DDG blocked -> Serper failover runs (1/1)
    async def ddg_blocked(q):
        order.append("ddg_blocked")
        return []

    scout._search_duckduckgo = ddg_blocked
    r2 = await scout._web_search("query two")
    assert r2[0][0] == "https://backup.example"
    assert await state.daily_counter_get("serper_searches") == 1

    # 3. Daily Serper cap (1/1) reached -> Serper skipped
    r3 = await scout._web_search("query three")
    assert r3 == []
    assert scout._search_stats["serper_capped"] == 1


@pytest.mark.asyncio
async def test_reoon_verification_gated_on_strong_fit_and_daily_cap(tmp_path, monkeypatch):
    state = StateManager(db_path=str(tmp_path / "test.db"))
    await state.init_db()
    cfg = _make_config(max_email_checks=1)
    env = EnvConfig(reoon_api_key="reoon_key")
    scout = Scout(_StubBrain([]), state, cfg, env)

    verify_calls: list[tuple[str, bool]] = []
    inbox_verify_calls: list[str] = []

    async def fake_find_email(first, last, domain, *, verify=True, **_kw):
        verify_calls.append((domain, verify))
        return SimpleNamespace(
            email=f"{first.lower()}@{domain}",
            status="verified" if verify else "guess",
        )

    async def fake_verify_published(email, **_kw):
        inbox_verify_calls.append(email)
        return "verified"

    monkeypatch.setattr("sellbird.agents.scout.find_email", fake_find_email)
    monkeypatch.setattr("sellbird.agents.scout.verify_published_address", fake_verify_published)

    # Low-confidence ("unknown") lead: verify=False -> ZERO Reoon calls (named OR inbox)
    email, status = await scout._resolve_email("Jane", "Doe", "unknown.example", verify=False)
    assert status == "guess"
    assert verify_calls == [("unknown.example", False)]
    assert await state.daily_counter_get("email_checks") == 0

    scout._find_inbox_address = AsyncMock(return_value="info@unknown.example")
    inbox_p = await scout._company_inbox_prospect(
        "c1", "unknown.example", "Unknown Co", "SaaS", verify=False,
    )
    assert inbox_p is not None and inbox_p.email_status == "guess"
    assert inbox_verify_calls == []
    assert await state.daily_counter_get("email_checks") == 0

    # Strong-fit lead: verify=True -> spends 1/1 daily check
    email2, status2 = await scout._resolve_email("Sam", "Lee", "strong.example", verify=True)
    assert status2 == "verified"
    assert await state.daily_counter_get("email_checks") == 1

    # Second strong-fit lead hits daily cap (1/1) -> both named and inbox stay "guess"
    email3, status3 = await scout._resolve_email("Pat", "Kim", "cap.example", verify=True)
    assert status3 == "guess"
    assert verify_calls[-1] == ("cap.example", False)

    scout._find_inbox_address = AsyncMock(return_value="owner@cap.example")
    inbox_cap = await scout._company_inbox_prospect(
        "c2", "cap.example", "Cap Co", "SaaS", verify=True,
    )
    assert inbox_cap is not None and inbox_cap.email_status == "guess"
    assert inbox_verify_calls == []


@pytest.mark.asyncio
async def test_rejection_cache_skips_recheck_until_icp_changes(tmp_path):
    state = StateManager(db_path=str(tmp_path / "test.db"))
    await state.init_db()
    c1 = _make_config(exclusions=["M&A advisory"])
    c2 = _make_config(exclusions=["M&A advisory", "Agencies"])
    h1 = icp_fingerprint(c1, root=tmp_path)
    h2 = icp_fingerprint(c2, root=tmp_path)

    await state.record_discovery_evaluation(
        domain="windsordrake.com", icp_hash=h1, verdict="reject",
        company_type="advisory", reason="M&A firm",
    )
    assert await state.get_discovery_evaluation("windsordrake.com", h1) is not None
    # Changing ICP invalidates cache cleanly
    assert await state.get_discovery_evaluation("windsordrake.com", h2) is None
