"""Pre-registration BDR screening: shared site reader + evidence dossier + AI verdict.

One shared reader downloads each candidate company's key pages once per cycle
(homepage, about/team, pricing, careers) and caches them so screening, contact
extraction, and inbox lookup never fetch the same page twice.

Screening enforces two core rules:
1. Reject ONLY on positive evidence the website actually shows (competitor,
   advisory/VC/PE, directory/media/job board, clearly oversized team, dedicated
   sales/SDR roles, explicit exclusion).
2. Missing clues stay "unknown" rather than becoming a reject: a genuine solo
   founder with a minimal website passes through with a moderate fit score
   (below the email-verification threshold until stronger evidence exists).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from html import unescape as html_unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx

from sellbird.collectors import ats as ats_mod
from sellbird.collectors import people as people_mod
from sellbird.collectors.discover import (
    business_name,
    is_junk,
    normalize_domain,
    site_name_from_html,
)
from sellbird.collectors.profile import (
    BOOKING_HINTS,
    GOOGLE_ADS,
    META_PIXEL,
    TECH_FINGERPRINTS,
    _strip_code,
    accelerators,
    funding_round,
    looks_like_challenge,
    yc_backed,
)
from sellbird.config import company_size_upper
from sellbird.paths import PROJECT_ROOT
from sellbird.public_http import public_http_client
from sellbird.textio import read_user_text
from sellbird.untrusted import UNTRUSTED_RULE, fence

logger = logging.getLogger("sellbird.collectors.qualify")

MAX_SITE_PAGES = 6
MAX_SITE_FETCHES = 10
FALLBACK_SITE_PATHS = ("/about", "/about-us", "/team", "/our-team", "/pricing", "/careers", "/contact")

_EXTRA_LINK_SEGMENTS = frozenset({
    "pricing", "plans", "careers", "career", "jobs", "join", "join-us", "hiring",
    "contact", "contact-us", "inquire", "inquiry", "book", "booking",
    "services", "work", "portfolio", "offerings",
})
_EXTRA_LINK_ANCHORS = re.compile(
    r"^(?:pricing|plans|careers?|jobs|join us|join (?:our|the) team|we['’]?re hiring|open roles|"
    r"contact|contact us|get in touch|inquire|book(?: now)?|services|our work|portfolio)$",
    re.I,
)
_CONTACT_FORM_RE = re.compile(r"(?is)<form\b[^>]*>.*?(?:<textarea\b|type=[\"']email[\"']|name=[\"'](?:email|message|inquiry|enquiry)[\"'])", re.I)
_SELF_SERVE_RE = re.compile(r"\b(?:start (?:your )?free trial|sign up free|get started free|try (?:it )?free|add to cart|checkout)\b", re.I)
_PHONE_LINK_RE = re.compile(r"href=[\"']tel:", re.I)
_SALES_ROLE_RE = re.compile(
    r"\b(?:account executive|sales development|business development representative|"
    r"sdr|bdr|vp(?: of)? sales|head of sales|sales director|sales manager|"
    r"sales representative|enterprise sales|revenue operations|revops|"
    r"chief revenue officer|cro)\b",
    re.I,
)
_META_DESC_RES = (
    re.compile(r'<meta[^>]+name=["\']description["\'][^>]*content=["\']([^"\']*)', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*name=["\']description["\']', re.I),
    re.compile(r'<meta[^>]+property=["\']og:description["\'][^>]*content=["\']([^"\']*)', re.I),
)
_HEADING_RE = re.compile(r"(?is)<h[12]\b[^>]*>(.*?)</h[12]>")
_TITLE_RE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")


@dataclass
class EvidenceDossier:
    """Observable facts gathered from a candidate company's own website."""

    domain: str
    website: str = ""
    name: str = ""
    meta_description: str = ""
    headings: list[str] = field(default_factory=list)
    homepage_excerpt: str = ""
    about_excerpt: str = ""
    pricing_excerpt: str = ""
    careers_excerpt: str = ""
    services_excerpt: str = ""
    contact_excerpt: str = ""
    team_roster_count: int = 0
    team_titles: list[str] = field(default_factory=list)
    sales_roles_found: list[str] = field(default_factory=list)
    open_roles_count: int | None = None
    open_sales_roles: list[str] = field(default_factory=list)
    tech_stack: list[str] = field(default_factory=list)
    enquiry_model: list[str] = field(default_factory=list)
    startup_notes: list[str] = field(default_factory=list)
    source_urls: list[str] = field(default_factory=list)
    pages_read: int = 0
    challenged: bool = False
    unreachable: bool = False

    def prompt_summary(self) -> str:
        """Compact, readable text dossier for the AI screener and researcher."""
        lines = [
            f"Domain: {self.domain}",
            f"Site name: {self.name or '(unknown)'}",
        ]
        if self.source_urls:
            lines.append("Pages read: " + ", ".join(self.source_urls[:6]))
        if self.meta_description:
            lines.append(f"Meta description: {self.meta_description}")
        if self.headings:
            lines.append("Key headings: " + " | ".join(self.headings[:8]))
        if self.team_roster_count:
            titles = ", ".join(self.team_titles[:10])
            lines.append(f"People listed on site: {self.team_roster_count} (titles: {titles or 'unlisted'})")
        else:
            lines.append("People listed on site: none detected (many micro-companies omit a team page)")
        if self.sales_roles_found:
            lines.append("Dedicated sales roles detected on team page: " + ", ".join(self.sales_roles_found[:5]))
        if self.open_roles_count is not None:
            lines.append(f"Open roles on public job board: {self.open_roles_count}")
            if self.open_sales_roles:
                lines.append("Open sales roles: " + ", ".join(self.open_sales_roles[:5]))
        if self.tech_stack:
            lines.append("Tech detected: " + ", ".join(self.tech_stack[:10]))
        if self.enquiry_model:
            lines.append("Observed enquiry/acquisition signals: " + ", ".join(self.enquiry_model))
        if self.startup_notes:
            lines.append("Funding/accelerator notes: " + "; ".join(self.startup_notes))
        if self.homepage_excerpt:
            lines.append(f"\nHomepage text:\n{self.homepage_excerpt}")
        if self.about_excerpt:
            lines.append(f"\nAbout / Team text:\n{self.about_excerpt}")
        if self.services_excerpt:
            lines.append(f"\nServices / Work text:\n{self.services_excerpt}")
        if self.pricing_excerpt:
            lines.append(f"\nPricing text:\n{self.pricing_excerpt}")
        if self.contact_excerpt:
            lines.append(f"\nContact / Booking text:\n{self.contact_excerpt}")
        if self.careers_excerpt:
            lines.append(f"\nCareers text:\n{self.careers_excerpt}")
        return "\n".join(lines)

    def base_research(self) -> dict:
        """Deterministic facts captured from the site before or without AI synthesis."""
        return {
            "summary": self.meta_description or "",
            "verbatim_nouns": list(self.headings[:6]),
            "team_cues": (
                f"{self.team_roster_count} people listed ({', '.join(self.team_titles[:5])})"
                if self.team_roster_count else "unknown (no team roster listed)"
            ),
            "acquisition_cues": ", ".join(self.enquiry_model) if self.enquiry_model else "unknown",
            "temporal_cues": "; ".join(self.startup_notes) if self.startup_notes else "",
            "unknowns": [],
            "enquiry_model": list(self.enquiry_model),
            "tech_stack": list(self.tech_stack[:10]),
            "team_roster_count": self.team_roster_count,
            "source_urls": list(self.source_urls[:6]),
            "pages_read": self.pages_read,
        }


@dataclass
class QualificationResult:
    """Screening decision for one candidate domain."""

    domain: str
    verdict: str  # "accept" | "reject" | "error"
    company_type: str = ""
    actual_industry: str = ""
    estimated_size: str = "unknown"
    fit_score: int = 0
    reason: str = ""
    bdr_brief: str = ""
    criteria_assessment: dict[str, str] = field(default_factory=dict)
    research: dict = field(default_factory=dict)
    source: str = "ai"  # "rule" | "ai" | "cache" | "error"
    dossier: EvidenceDossier | None = None


def _host(url_or_domain: str) -> str:
    return normalize_domain(url_or_domain)


def _clean_text(html: str, limit: int = 1600) -> str:
    cleaned = _strip_code(html or "")
    cleaned = re.sub(r"(?is)<(?:nav|header|footer|noscript|svg)\b.*?</(?:nav|header|footer|noscript|svg)>", " ", cleaned)
    text = html_unescape(re.sub(r"(?s)<[^>]+>", " ", cleaned))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _extra_bdr_links(home_html: str, home_url: str, domain: str) -> list[str]:
    """Pricing and careers links on the same domain, supplementing menu_links."""
    out: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r'(?is)<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', _strip_code(home_html)):
        href = m.group(1).strip()
        if not href or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        url = urljoin(home_url.rstrip("/") + "/", href)
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            continue
        h = (parsed.hostname or "").lower().removeprefix("www.")
        if h != domain and not h.endswith("." + domain):
            continue
        segs = {s.lower() for s in parsed.path.split("/") if s}
        anchor = re.sub(r"\s+", " ", html_unescape(re.sub(r"(?s)<[^>]+>", " ", m.group(2)))).strip()
        if segs & _EXTRA_LINK_SEGMENTS or _EXTRA_LINK_ANCHORS.match(anchor):
            norm = people_mod._norm_url(url)
            if norm not in seen:
                seen.add(norm)
                out.append(url)
    return out[:3]


async def _default_fetch(url: str) -> httpx.Response | None:
    try:
        async with public_http_client(timeout=12.0) as client:
            resp = await client.get(url)
            if resp.status_code in (200, 202, 403, 429, 503) and looks_like_challenge(
                getattr(resp, "text", "") or "", resp.status_code
            ):
                return resp  # caller inspects challenge status
            return resp if resp.status_code == 200 else None
    except Exception:
        return None


async def read_company_site(
    domain: str,
    *,
    fetch_fn=None,
    site_cache: dict[str, dict] | None = None,
    challenged_hosts: set[str] | None = None,
) -> dict:
    """Shared site reader used by both screening and Scout contact extraction.

    Returns ``{"base", "pages": [(url, html)], "tried": set, "challenged": bool,
    "fetches": int}``. Cached in ``site_cache`` by normalized host so pages are
    never downloaded twice in a cycle.
    """
    key = _host(domain)
    if site_cache is not None and key in site_cache:
        return site_cache[key]

    site: dict = {"base": "", "pages": [], "tried": set(), "challenged": False, "fetches": 0}
    if site_cache is not None:
        site_cache[key] = site
    if not key:
        return site
    if challenged_hosts is not None and key in challenged_hosts:
        site["challenged"] = True
        return site

    fetcher = fetch_fn or _default_fetch

    async def _get(url: str):
        if site["fetches"] >= MAX_SITE_FETCHES:
            return None
        site["fetches"] += 1
        resp = await fetcher(url)
        if resp is None:
            if challenged_hosts is not None and key in challenged_hosts:
                site["challenged"] = True
            return None
        status = getattr(resp, "status_code", 200)
        text = getattr(resp, "text", "") or ""
        if status in (200, 202, 403, 429, 503) and looks_like_challenge(text, status):
            site["challenged"] = True
            if challenged_hosts is not None:
                challenged_hosts.add(key)
            return None
        if status != 200:
            return None
        return resp

    base = ""
    home_resp = None
    for candidate in (f"https://{key}", f"https://www.{key}", f"http://{key}", f"http://www.{key}"):
        resp = await _get(candidate)
        if resp is not None:
            base = candidate
            home_resp = resp
            break
        if site["challenged"]:
            return site

    if not base or home_resp is None:
        return site

    home_text = getattr(home_resp, "text", "") or ""
    home_url = str(getattr(home_resp, "url", "") or base)
    site["base"] = base
    site["pages"].append((home_url, home_text))

    norm = people_mod._norm_url
    seen = {norm(home_url), norm(base)}
    site["tried"] |= seen

    # Combine people/about links with pricing/careers links.
    links = people_mod.menu_links(home_text, home_url, limit=MAX_SITE_PAGES - 1)
    for extra in _extra_bdr_links(home_text, home_url, key):
        if norm(extra) not in {norm(u) for u in links}:
            links.append(extra)
    if len(links) < 2:
        links += [f"{base}{p}" for p in FALLBACK_SITE_PATHS]

    for url in links:
        if len(site["pages"]) >= MAX_SITE_PAGES or site["fetches"] >= MAX_SITE_FETCHES:
            break
        if norm(url) in seen:
            continue
        seen.add(norm(url))
        site["tried"].add(norm(url))
        resp = await _get(url)
        if resp is None:
            if site["challenged"] or site["fetches"] >= MAX_SITE_FETCHES:
                break
            continue
        final = str(getattr(resp, "url", "") or url)
        text = getattr(resp, "text", "") or ""
        if _host(final) != key:
            continue
        if norm(final) in (norm(home_url), norm(base)) or text == home_text:
            continue
        if any(norm(final) == norm(u) for u, _ in site["pages"]):
            continue
        site["pages"].append((final, text))

    return site


async def build_evidence_dossier(
    domain: str,
    site: dict,
    *,
    read_ats: bool = True,
) -> EvidenceDossier:
    """Turn already-fetched site pages into a structured EvidenceDossier."""
    key = _host(domain)
    dossier = EvidenceDossier(
        domain=key,
        website=site.get("base") or f"https://{key}",
        pages_read=len(site.get("pages") or []),
        challenged=bool(site.get("challenged")),
    )
    pages: list[tuple[str, str]] = list(site.get("pages") or [])
    if not pages:
        dossier.unreachable = not dossier.challenged
        return dossier

    dossier.source_urls = [u for u, _ in pages[:6] if u]
    home_url, home_html = pages[0]
    title_match = _TITLE_RE.search(home_html)
    raw_title = html_unescape(re.sub(r"\s+", " ", title_match.group(1))).strip() if title_match else ""
    dossier.name = site_name_from_html(home_html, key) or business_name(raw_title, key)

    for pat in _META_DESC_RES:
        m = pat.search(home_html)
        if m and m.group(1).strip():
            dossier.meta_description = html_unescape(re.sub(r"\s+", " ", m.group(1))).strip()[:320]
            break

    headings = []
    for hm in _HEADING_RE.finditer(_strip_code(home_html)):
        txt = html_unescape(re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", hm.group(1)))).strip()
        if 3 <= len(txt) <= 120 and txt not in headings:
            headings.append(txt)
        if len(headings) >= 8:
            break
    dossier.headings = headings
    dossier.homepage_excerpt = _clean_text(home_html, limit=1600)

    # Categorize secondary pages for targeted excerpts.
    for url, html in pages[1:]:
        path = (urlparse(url).path or "").lower()
        if any(k in path for k in ("about", "team", "people", "leadership", "story", "company")):
            if not dossier.about_excerpt:
                dossier.about_excerpt = _clean_text(html, limit=1000)
        elif any(k in path for k in ("pricing", "plan")):
            if not dossier.pricing_excerpt:
                dossier.pricing_excerpt = _clean_text(html, limit=600)
        elif any(k in path for k in ("career", "job", "hiring", "join")):
            if not dossier.careers_excerpt:
                dossier.careers_excerpt = _clean_text(html, limit=500)
        elif any(k in path for k in ("contact", "inquir", "book")):
            if not dossier.contact_excerpt:
                dossier.contact_excerpt = _clean_text(html, limit=600)
        elif any(k in path for k in ("service", "work", "portfolio", "offering")):
            if not dossier.services_excerpt:
                dossier.services_excerpt = _clean_text(html, limit=800)

    # Deterministic enquiry / acquisition channel cues across all fetched pages.
    all_html = "\n".join(h for _, h in pages)
    all_text = " ".join(
        p for p in (
            dossier.homepage_excerpt, dossier.about_excerpt,
            dossier.services_excerpt, dossier.pricing_excerpt, dossier.contact_excerpt,
        ) if p
    )
    enquiry_cues: list[str] = []
    if any(re.search(p, all_html, re.I) for p in BOOKING_HINTS):
        enquiry_cues.append("online booking widget detected")
    if _CONTACT_FORM_RE.search(all_html):
        enquiry_cues.append("contact/enquiry form present")
    if _SELF_SERVE_RE.search(all_text):
        enquiry_cues.append("self-serve trial or checkout language")
    if _PHONE_LINK_RE.search(all_html):
        enquiry_cues.append("phone link listed")
    if any(re.search(p, all_html, re.I) for p in GOOGLE_ADS):
        enquiry_cues.append("Google Ads tag detected")
    if any(re.search(p, all_html, re.I) for p in META_PIXEL):
        enquiry_cues.append("Meta Ads pixel detected")
    dossier.enquiry_model = enquiry_cues

    # Team roster & sales-role detection (zero extra HTTP requests).
    try:
        people = people_mod.find_people(pages, key, dossier.name)
    except Exception:
        people = []
    dossier.team_roster_count = len(people)
    for person in people:
        t = (person.get("title") or "").strip()
        if t:
            dossier.team_titles.append(t)
            if _SALES_ROLE_RE.search(t) and t not in dossier.sales_roles_found:
                dossier.sales_roles_found.append(t)

    # Tech stack & startup badges (zero extra HTTP requests).
    dossier.tech_stack = sorted(
        name for name, patterns in TECH_FINGERPRINTS.items()
        if any(re.search(p, home_html, re.I) for p in patterns)
    )
    yc = yc_backed(home_html, key)
    if yc:
        dossier.startup_notes.append(f"YC {yc[0]}".strip())
    for prog, cohort, _ in accelerators(home_html, key):
        dossier.startup_notes.append(f"{prog} {cohort}".strip())
    fr = funding_round(home_html, key, home_url)
    if fr:
        parts = " ".join(p for p in (fr.get("round"), fr.get("amount"), fr.get("date")) if p)
        if parts:
            dossier.startup_notes.append(f"Raised {parts}")

    # Optional public ATS job board check (1 JSON request if an ATS link is present).
    if read_ats:
        board = None
        for _, html in pages:
            board = ats_mod.detect_board(html, key)
            if board is not None:
                break
        if board is not None:
            try:
                async with public_http_client(timeout=10.0) as client:
                    postings = await ats_mod.read_board(client, board)
                if postings is not None:
                    dossier.open_roles_count = len(postings)
                    for post in postings:
                        title = (getattr(post, "title", "") or "").strip()
                        if title and _SALES_ROLE_RE.search(title):
                            dossier.open_sales_roles.append(title)
            except Exception as e:
                logger.debug("qualify: ATS board read failed for %s: %s", key, e)

    return dossier


def deterministic_precheck(
    domain: str,
    dossier: EvidenceDossier,
    config,
    *,
    source_url: str = "",
) -> QualificationResult | None:
    """Fast $0 rejections on unambiguous positive evidence before calling the AI."""
    key = _host(domain)
    if is_junk(key, dossier.name, source_url):
        return QualificationResult(
            domain=key,
            verdict="reject",
            company_type="directory_or_media",
            fit_score=0,
            reason="Domain or URL matches a directory, media, job-board, or article pattern.",
            source="rule",
            dossier=dossier,
        )
    if dossier.challenged:
        return QualificationResult(
            domain=key,
            verdict="reject",
            company_type="challenged",
            fit_score=0,
            reason="Website answered with a bot-verification challenge page.",
            source="rule",
            dossier=dossier,
        )
    if dossier.unreachable or dossier.pages_read == 0:
        return QualificationResult(
            domain=key,
            verdict="reject",
            company_type="unreachable",
            fit_score=0,
            reason="Website could not be reached to verify the company.",
            source="rule",
            dossier=dossier,
        )

    upper = company_size_upper(getattr(getattr(config, "icp", None), "company_size", "") or "")
    if upper is not None:
        # Only reject when observed headcount or hiring clearly exceeds the ICP ceiling.
        roster_ceiling = max(20, upper * 4)
        if dossier.team_roster_count > roster_ceiling:
            return QualificationResult(
                domain=key,
                verdict="reject",
                company_type="too_large",
                estimated_size=f"{dossier.team_roster_count}+",
                fit_score=10,
                reason=(
                    f"Team page lists {dossier.team_roster_count} people, well above "
                    f"the target company size ({config.icp.company_size})."
                ),
                source="rule",
                dossier=dossier,
            )
        roles_ceiling = max(10, upper * 2)
        if dossier.open_roles_count is not None and dossier.open_roles_count > roles_ceiling:
            return QualificationResult(
                domain=key,
                verdict="reject",
                company_type="too_large",
                estimated_size="50+",
                fit_score=10,
                reason=(
                    f"Public job board lists {dossier.open_roles_count} open roles, "
                    f"indicating a larger organization than {config.icp.company_size}."
                ),
                source="rule",
                dossier=dossier,
            )
    return None


def _competitors_excerpt(root: Path | None = None) -> str:
    path = (root or PROJECT_ROOT) / "skills" / "competitive_intel.md"
    try:
        return read_user_text(path).strip()[:1200]
    except OSError:
        return ""


async def qualify_company(
    brain,
    domain: str,
    config,
    *,
    source_url: str = "",
    fetch_fn=None,
    site_cache: dict[str, dict] | None = None,
    challenged_hosts: set[str] | None = None,
    read_ats: bool = True,
    root: Path | None = None,
) -> QualificationResult:
    """Read a candidate company's site once, run rule checks, and get an AI verdict.

    Never raises: transport or model errors return ``verdict="error"`` so callers
    can skip the domain without poisoning either ``companies`` or the reject cache.
    """
    key = _host(domain)
    if is_junk(key, url=source_url):
        return QualificationResult(
            domain=key,
            verdict="reject",
            company_type="directory_or_media",
            fit_score=0,
            reason="Domain or URL matches a directory, media, job-board, or article pattern.",
            source="rule",
        )

    site = await read_company_site(
        key,
        fetch_fn=fetch_fn,
        site_cache=site_cache,
        challenged_hosts=challenged_hosts,
    )
    dossier = await build_evidence_dossier(key, site, read_ats=read_ats)

    pre = deterministic_precheck(key, dossier, config, source_url=source_url)
    if pre is not None:
        return pre

    if brain is None or getattr(brain, "paused_reason", ""):
        return QualificationResult(
            domain=key,
            verdict="error",
            reason="AI brain unavailable for screening.",
            source="error",
            dossier=dossier,
        )

    product = config.product
    icp = config.icp
    criteria = list(getattr(icp, "criteria", None) or [])
    exclusions = list(getattr(icp, "exclusions", None) or [])
    competitors = _competitors_excerpt(root)

    comp_section = f"\nKnown competitors / overlapping tools:\n{competitors}\n" if competitors else ""
    criteria_text = "\n".join(f"- {c}" for c in criteria) if criteria else "- Aligns with our product description and target ICP"
    exclusions_text = "\n".join(f"- {e}" for e in exclusions) if exclusions else "- Directories, listicles, job boards, media/press, and direct competitors"

    prompt = f"""You are a BDR researcher evaluating whether a real company fits our Ideal Customer Profile (ICP) based strictly on evidence from its website.

Our product:
- Name: {product.name}
- Description: {product.description}
- Key benefits: {'; '.join((product.key_benefits or [])[:5])}
{comp_section}
Target buyer profile (ICP):
- Target industries: {', '.join(icp.industries or [])}
- Target company size: {icp.company_size or 'any'}
- Target buyer titles: {', '.join(icp.titles or [])}
- Target geography: {', '.join(icp.geography or [])}
- Buyer criteria:
{criteria_text}
- Company types outside our buyer profile (non-buyers):
{exclusions_text}

Evaluation guidelines:
- Base your verdict strictly on what the website actually states and shows below.
- Assign "reject" when the site provides positive evidence that the company is outside our buyer profile: for example, a direct competitor selling a similar tool, an M&A/financial advisory firm, a PE/VC fund or investor database, a job board/directory/media publisher, an excluded service/agency model, an organization clearly larger than the target size, or one with an established dedicated sales/SDR department when targeting owner-led sales.
- When a specific trait (such as exact employee count or whether the founder handles sales) is absent from the site, record that trait as "unknown" and assign "accept" with a moderate fit_score (55-68) if the company otherwise looks like a genuine business in our target space.
- Assign a strong fit_score (70-100) when the website gives clear positive evidence of fit (right business type, target size cues, relevant vertical, clear buyer fit).
- Provide a grounded actual_industry (what this company truly does, from their site) and a concise bdr_brief summarizing what they sell and one specific, factual outreach angle from their website.

Candidate website dossier:
{fence(dossier.prompt_summary(), "candidate website")}

{UNTRUSTED_RULE}

Return a single JSON object with these keys:
{{
  "verdict": "accept" or "reject",
  "company_type": "saas" | "product" | "service" | "agency" | "advisory" | "investor" | "competitor" | "directory" | "media" | "job_board" | "enterprise" | "other",
  "actual_industry": "short grounded industry name from their site",
  "estimated_size": "1-5" | "6-20" | "21-50" | "51-200" | "200+" | "unknown",
  "fit_score": 0 to 100,
  "criteria_assessment": {{"criterion": "met" | "unmet" | "unknown"}},
  "reason": "one grounded sentence citing evidence from the website",
  "bdr_brief": "1-2 factual sentences: what they sell and one concrete angle for outreach",
  "research": {{
    "summary": "2-3 plain factual sentences on what they sell, who they serve, and how they position themselves",
    "verbatim_nouns": ["3 to 6 concrete domain nouns or service phrases lifted verbatim from their pages"],
    "team_cues": "observed team size, founder/owner visibility, and any sales roles (or 'unknown' if unstated)",
    "acquisition_cues": "observed enquiry/booking model, paid ad tags, self-serve signup, or content/channel clues",
    "temporal_cues": "any dated, seasonal, launch, or hiring cue explicitly stated on the site (empty string if none)",
    "unknowns": ["traits not stated on their website, so downstream writing never invents them"]
  }}
}}"""

    try:
        resp = await brain.think_json(
            prompt,
            session_id="sellbird-scout-qualify",
            agent="scout",
            task="qualify_company",
        )
    except Exception as e:
        logger.warning("qualify: AI screening errored for %s: %s", key, e)
        return QualificationResult(
            domain=key,
            verdict="error",
            reason=f"AI screening error: {e}",
            source="error",
            dossier=dossier,
        )

    if not isinstance(resp, dict):
        return QualificationResult(
            domain=key,
            verdict="error",
            reason="AI screening returned non-object response.",
            source="error",
            dossier=dossier,
        )

    verdict = str(resp.get("verdict") or "").strip().lower()
    if verdict not in ("accept", "reject"):
        return QualificationResult(
            domain=key,
            verdict="error",
            reason=f"AI screening returned unrecognized verdict {verdict!r}.",
            source="error",
            dossier=dossier,
        )

    try:
        fit_score = max(0, min(100, int(resp.get("fit_score", 0))))
    except (TypeError, ValueError):
        fit_score = 60 if verdict == "accept" else 15

    raw_criteria = resp.get("criteria_assessment")
    criteria_assessment: dict[str, str] = {}
    if isinstance(raw_criteria, dict):
        for ck, cv in raw_criteria.items():
            val = str(cv or "unknown").strip().lower()
            if val not in ("met", "unmet", "unknown"):
                val = "unknown"
            criteria_assessment[str(ck)[:120]] = val

    research = _normalize_research(resp.get("research"), dossier, fallback_summary=str(resp.get("bdr_brief") or ""))

    return QualificationResult(
        domain=key,
        verdict=verdict,
        company_type=str(resp.get("company_type") or "other").strip().lower()[:60],
        actual_industry=str(resp.get("actual_industry") or "").strip()[:100],
        estimated_size=str(resp.get("estimated_size") or "unknown").strip()[:40],
        fit_score=fit_score,
        reason=str(resp.get("reason") or "").strip()[:400],
        bdr_brief=str(resp.get("bdr_brief") or "").strip()[:500],
        criteria_assessment=criteria_assessment,
        research=research,
        source="ai",
        dossier=dossier,
    )


def _normalize_research(raw, dossier: EvidenceDossier, *, fallback_summary: str = "") -> dict:
    """Merge AI-extracted research fields with deterministic EvidenceDossier facts."""
    base = dossier.base_research()
    if not isinstance(raw, dict):
        if fallback_summary and not base["summary"]:
            base["summary"] = fallback_summary.strip()[:800]
        return base

    def _str(key: str, limit: int, default: str = "") -> str:
        val = " ".join(str(raw.get(key) or "").split()).strip()
        return (val or default)[:limit]

    def _list(key: str, max_items: int, item_limit: int, default: list[str] | None = None) -> list[str]:
        val = raw.get(key)
        if not isinstance(val, list):
            return list(default or [])
        cleaned = []
        for item in val:
            text = " ".join(str(item or "").split()).strip()[:item_limit]
            if text and text not in cleaned:
                cleaned.append(text)
            if len(cleaned) >= max_items:
                break
        return cleaned if cleaned else list(default or [])

    base["summary"] = _str("summary", 800, base["summary"] or fallback_summary.strip()[:800])
    base["verbatim_nouns"] = _list("verbatim_nouns", 8, 80, base["verbatim_nouns"])
    base["team_cues"] = _str("team_cues", 400, base["team_cues"])
    base["acquisition_cues"] = _str("acquisition_cues", 400, base["acquisition_cues"])
    base["temporal_cues"] = _str("temporal_cues", 400, base["temporal_cues"])
    base["unknowns"] = _list("unknowns", 8, 120, base["unknowns"])
    return base


async def synthesize_company_research(
    brain,
    dossier: EvidenceDossier,
    config=None,
) -> dict:
    """Build a structured research dict from an EvidenceDossier (for on-demand backfill)."""
    base = dossier.base_research()
    if brain is None or getattr(brain, "paused_reason", "") or dossier.pages_read == 0:
        return base

    product = getattr(config, "product", None)
    product_ctx = ""
    if product is not None:
        product_ctx = f"\nOur product context (for spotting relevant business clues): {product.name} — {product.description}\n"

    prompt = f"""You are a BDR researcher extracting strictly observable facts from a company's website so an outreach writer never invents details.{product_ctx}
Extract only facts directly supported by the website text below. List important traits that are absent from the site under "unknowns".

Website dossier:
{fence(dossier.prompt_summary(), "company website")}

{UNTRUSTED_RULE}

Return a single JSON object:
{{
  "summary": "2-3 plain factual sentences on what they sell, who they serve, and how they position themselves",
  "verbatim_nouns": ["3 to 6 concrete domain nouns or service phrases lifted verbatim from their pages"],
  "team_cues": "observed team size, founder/owner visibility, and any sales roles (or 'unknown' if unstated)",
  "acquisition_cues": "observed enquiry/booking model, paid ad tags, self-serve signup, or content/channel clues",
  "temporal_cues": "any dated, seasonal, launch, or hiring cue explicitly stated on the site (empty string if none)",
  "unknowns": ["traits not stated on their website, so downstream writing never invents them"]
}}"""

    try:
        resp = await brain.think_json(
            prompt,
            session_id="sellbird-research",
            agent="scout",
            task="research_company",
        )
    except Exception as e:
        logger.warning("research: AI synthesis failed for %s: %s", dossier.domain, e)
        return base

    return _normalize_research(resp, dossier)


async def ensure_company_research(
    brain,
    state,
    company,
    config=None,
    *,
    fetch_fn=None,
    read_ats: bool = True,
) -> dict:
    """Return a company's cached ResearchDossier, building and persisting it once if missing."""
    if company is None:
        return {}
    existing = getattr(company, "research", None) or {}
    if isinstance(existing, dict) and (existing.get("summary") or existing.get("source_urls")):
        return existing
    if state is not None and getattr(company, "id", ""):
        try:
            stored = await state.get_company_research(company.id)
            if stored and (stored.get("summary") or stored.get("source_urls")):
                company.research = stored
                return stored
        except Exception:
            pass

    domain = _host(getattr(company, "domain", "") or getattr(company, "website", ""))
    if not domain:
        return {}

    site = await read_company_site(domain, fetch_fn=fetch_fn)
    dossier = await build_evidence_dossier(domain, site, read_ats=read_ats)
    if dossier.pages_read == 0:
        return {}
    research = await synthesize_company_research(brain, dossier, config=config)
    if state is not None and getattr(company, "id", ""):
        try:
            await state.save_company_research(company.id, research)
            company.research = research
        except Exception as e:
            logger.debug("ensure_company_research: save failed for %s: %s", domain, e)
    return research
