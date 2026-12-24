"""Scout — DIY prospecting without expensive tools.

Architecture: Python does ALL web searching/scraping. Claude only
analyzes, scores, and personalizes data that Python already found.
This avoids model-level refusals when asking Claude to research
real people/companies.

Search backends (in priority order):
1. SERP API (Serper.dev) — if SERPER_API_KEY is set, reliable and fast
2. TinyFish Search API — if TINYFISH_API_KEY is set (free, 30 searches a minute)
3. DuckDuckGo HTML — free, no rate limiting, good fallback
4. Bing — free, less aggressive than Google
5. Google — aggressive rate limiting, used last

Each cycle runs 2-3 queries max to avoid rate limits. Queries are
tracked in the DB so they spread across heartbeat cycles.

Hardening notes:
- All outbound HTTP goes through ``_fetch`` which adds timeouts, retries
  with exponential backoff + jitter, rotating user-agents, and detection
  of rate-limit / block / captcha responses.
- Every parse path is defensive: malformed HTML or JSON never crashes a
  cycle, it just yields zero results for that source.
- Prospects and companies are deduplicated both against the DB and
  in-memory across every strategy within a cycle.
"""

import asyncio
import json
import logging
import random
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx
from bs4 import BeautifulSoup

from sellbird.brain import Brain
from sellbird.collectors import people as people_mod
from sellbird.collectors.discover import is_junk, normalize_domain, site_name_from_html
from sellbird.collectors.profile import _reads_like_title, fold_accents, looks_like_challenge
from sellbird.collectors.qualify import qualify_company, read_company_site
from sellbird.collectors.query_planner import icp_fingerprint, plan_search_queries
from sellbird.config import (
    EnvConfig,
    SellbirdConfig,
    company_size_upper,
    live_do_not_contact,
    scout_policy,
)
from sellbird.gate import do_not_contact_domain_match
from sellbird.integrations.email_finder import (
    DEFAULT_PATTERN, SMALL_BUSINESS_PATTERN, find_email, site_email_evidence,
    verify_published_address,
)
from sellbird.integrations.linkedin import LinkedInAutomation, LinkedInBrowserUnavailable
from sellbird.models.company import Company
from sellbird.models.prospect import COMPANY_INBOX_SOURCE, Prospect
from sellbird.public_http import public_http_client
from sellbird.state import StateManager
from sellbird.untrusted import UNTRUSTED_RULE, fence

logger = logging.getLogger("sellbird.scout")

# Max queries per cycle to avoid rate limits
MAX_QUERIES_PER_CYCLE = 3
# Delay between search requests (seconds)
SEARCH_DELAY = (2, 5)

# HTTP hardening knobs
HTTP_TIMEOUT = 15.0
SCRAPE_TIMEOUT = 12.0
MAX_RETRIES = 3
BACKOFF_BASE = 1.5  # seconds; grows exponentially per attempt
MAX_RESULTS_PER_QUERY = 20
# Serper free accounts reject num > 10 with HTTP 400
# "Query pattern not allowed for free accounts" (verified 2026-10-26).
SERPER_MAX_NUM = 10
MAX_COMPANIES_PER_CYCLE = 10

# Reading a company's site: the homepage, then up to five pages its own menu
# links to (team, meet-the-doctors, about, contact...), never more than six
# pages or ten requests per site. The fallback paths are only tried when the
# menu offers fewer than two candidates.
MAX_SITE_PAGES = 6
# Every request Scout makes for one company — homepage variants, menu pages,
# inbox pages, the check that a second domain is theirs — shares this cap.
MAX_SITE_FETCHES = 10
FALLBACK_SITE_PATHS = ("/about", "/about-us", "/team", "/our-team", "/contact", "/contact-us")
# Named decision makers taken from one company per visit, likeliest first.
MAX_CONTACTS_PER_COMPANY = 2
# With no evidence of a company's email format, guess first@ only when
# something independent of its website says it is small: the ICP's company
# size, the company's own size on file, or a local-business listing as its
# source. Otherwise first.last@, and verification decides. (first@ also
# collides as a company grows: two Johns.)
SMALL_COMPANY_MAX = 20
LOCAL_BUSINESS_SOURCES = ("discover:osm", "discover:dataforseo_listings")

# Company-inbox fallback: pages that publish a general address, and the
# only mailboxes it will use, most likely read by the owner first. An
# allowlist, not a blocklist: a personal address (jane.doe@) on a contact
# page is a person Sellbird chose not to target, never "the team".
INBOX_PAGES = ("/contact", "/contact-us")
INBOX_PREFERRED = ("owner", "office", "info", "contact", "contactus", "hello",
                   "team", "service", "sales", "estimates", "quotes",
                   "inquiries", "enquiries", "admin", "support")
MAX_PROSPECTS_PER_CYCLE = 25

# Hunter domain-searches per heartbeat. The monthly budget itself is shared
# with email-pattern lookups and set by HUNTER_MONTHLY_SEARCHES (see
# integrations/email_finder.py); this just paces it, since a heartbeat every
# 15 minutes would spend a free-tier month in a few hours otherwise.
HUNTER_DOMAINS_PER_CYCLE = 1

# Rotate a small pool of realistic desktop user-agents. Scrapers that always
# send one UA are trivially fingerprinted and blocked.
USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.1 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) "
    "Gecko/20100101 Firefox/122.0",
]

# Seniority / title vocabulary reused for ICP heuristics.
_SENIOR_KEYWORDS = (
    "ceo", "cto", "cfo", "cmo", "coo", "cro", "chief", "founder",
    "co-founder", "president", "owner", "partner", "vp", "vice president",
    "svp", "evp", "head of", "director",
    # French (Québec), matched with accents folded
    "pdg", "president", "presidente", "proprietaire", "coproprietaire", "fondateur",
    "fondatrice", "cofondateur", "cofondatrice", "associe", "associee", "vice-president",
    "vice-presidente", "directeur", "directrice",
)


class Scout:
    def __init__(
        self,
        brain: Brain,
        state: StateManager,
        config: SellbirdConfig,
        env: EnvConfig,
    ):
        self.brain = brain
        self.state = state
        self.config = config
        self.env = env
        self.skills = ""
        self._queries_this_cycle = 0
        # In-memory dedup guards, reset each cycle.
        self._seen_prospect_keys: set[str] = set()
        self._seen_domains: set[str] = set()
        # Per-cycle site reads (pages, published addresses) and the hosts
        # that answered with a bot challenge instead of a page.
        self._site_reads: dict[str, dict] = {}
        self._site_evidence: dict[str, dict] = {}
        self._own_domains: dict[str, bool] = {}
        self._challenged: set[str] = set()
        # Polite pacing for DuckDuckGo HTML POST searches (matches Sal's WebFetchService).
        self._ddg_last_call: float = 0.0
        self._last_search_backend: str = ""
        self._search_stats: dict[str, int] = {
            "ddg": 0, "tinyfish": 0, "serper": 0, "serper_capped": 0,
        }
        self.last_discovery_summary: dict = {}

    async def run(self):
        """Main prospecting flow: find leads matching ICP."""
        logger.info("Scout: Starting prospecting cycle...")

        self.skills = self.brain.load_skills_for_agent("scout")
        self._queries_this_cycle = 0
        self._seen_prospect_keys = set()
        self._seen_domains = set()
        self._site_reads, self._site_evidence, self._own_domains = {}, {}, {}
        self._challenged = set()
        self._last_search_backend = ""
        self._search_stats = {"ddg": 0, "tinyfish": 0, "serper": 0, "serper_capped": 0}
        self.last_discovery_summary = {}

        prospects_found = 0

        # Each strategy is isolated so one failing does not abort the cycle.
        strategies = []
        # Hunter first, if configured: real named people with a real
        # verification verdict beats a scrape guess, but the free tier's
        # monthly budget (HUNTER_MONTHLY_SEARCHES, 25 by default) is small —
        # self-skips once it's spent.
        strategies.append(("hunter", self._prospect_via_hunter))
        # Backfill next: companies already on file (e.g. from `sellbird
        # discover`) but with zero prospects. Scrapes each company's own
        # site directly, so it costs no search-query budget and isn't at
        # the mercy of Serper/Bing flakiness — cheapest, most reliable win
        # available before spending any queries.
        strategies.append(("known_companies", self._prospect_via_known_companies))
        if self.config.channels.linkedin.enabled and self.env.linkedin_email:
            strategies.append(("linkedin", self._prospect_via_linkedin))
        # Job boards first: hiring is the strongest intent signal, and the
        # strategy self-skips when python-jobspy isn't installed.
        strategies.append(("hiring_boards", self._prospect_via_hiring_boards))
        # Web search for LinkedIn profiles yields names without a company or
        # email, which Sellbird can't verify; it rides the same switch as the
        # LinkedIn channel (and its login) so it is off unless LinkedIn
        # prospecting is wanted, and doesn't spend the cycle's query budget.
        if self.config.channels.linkedin.enabled and self.env.linkedin_email:
            strategies.append(("profile_search", self._prospect_via_profile_search))
        strategies.append(("company_discovery", self._prospect_via_company_discovery))

        for name, strategy in strategies:
            try:
                prospects_found += await strategy()
            except Exception as e:
                logger.warning(f"Scout: strategy '{name}' failed: {e}")

        details = {"prospects_found": prospects_found}
        if self.last_discovery_summary:
            details["discovery"] = self.last_discovery_summary
        await self.state.log_action(
            action_type="prospect",
            agent="scout",
            details=details,
        )
        logger.info(f"Scout: Found {prospects_found} new prospects this cycle.")

    # ── Do-not-contact ──

    def _do_not_contact_entry(self, domain: str) -> str:
        """The compliance.do_not_contact entry covering ``domain``, or "".

        The send gate is the last word, but it is the wrong place to learn
        a company is off limits: by then Scout has read its site, found a
        person and spent a verification credit on their address. Every
        strategy asks this before touching a company, with the same matcher
        the gate uses, and the list as the config file says it is now.
        """
        try:
            entries = live_do_not_contact(self.config)
        except Exception as e:
            logger.debug(f"do_not_contact list unavailable: {e}")
            return ""
        return do_not_contact_domain_match(domain, entries)

    async def _skip_listed_company(self, company: dict, domain: str) -> bool:
        """True when a known company is on the do-not-contact list. It is
        marked checked so the backfill rotation moves on instead of
        offering it again every cycle."""
        entry = self._do_not_contact_entry(domain)
        if not entry:
            return False
        logger.info(f"Scout: {domain} is on compliance.do_not_contact ({entry}); skipping.")
        try:
            await self.state.mark_prospects_checked(company["id"])
        except Exception as e:
            logger.debug(f"mark_prospects_checked failed for {domain}: {e}")
        return True

    # ── Prospect dedup helpers ──

    def _prospect_key(self, prospect: Prospect) -> str:
        """Stable identity key so we never emit the same person twice."""
        if prospect.email:
            return f"email:{prospect.email.lower().strip()}"
        if prospect.linkedin_url:
            # Normalise LinkedIn URLs (strip protocol/query/trailing slash).
            u = prospect.linkedin_url.lower().split("?")[0].rstrip("/")
            u = re.sub(r"^https?://(www\.)?", "", u)
            return f"li:{u}"
        return (
            f"name:{prospect.first_name.lower().strip()}"
            f"|{prospect.last_name.lower().strip()}"
            f"|{prospect.company.lower().strip()}"
        )

    async def _is_duplicate_prospect(self, prospect: Prospect) -> bool:
        """True if we've already seen this prospect this cycle or in the DB."""
        key = self._prospect_key(prospect)
        if key in self._seen_prospect_keys:
            return True
        try:
            if await self.state.prospect_exists(
                email=prospect.email,
                linkedin_url=prospect.linkedin_url,
                first_name=prospect.first_name,
                last_name=prospect.last_name,
                company=prospect.company,
            ):
                self._seen_prospect_keys.add(key)
                return True
        except Exception as e:
            logger.debug(f"prospect_exists check failed: {e}")
        return False

    def _remember_prospect(self, prospect: Prospect):
        self._seen_prospect_keys.add(self._prospect_key(prospect))

    # ── Central HTTP layer (timeouts, retries, backoff, UA rotation) ──

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _looks_blocked(text: str, status: int = 200) -> bool:
        """A challenge or block page — not a real page that happens to load
        reCAPTCHA for its contact form (which used to read as "blocked" and
        cost Sellbird the whole site)."""
        return looks_like_challenge(text, status)

    @staticmethod
    def _host(url_or_domain: str) -> str:
        host = urlparse(url_or_domain if "://" in url_or_domain else f"http://{url_or_domain}").netloc
        return host.lower().split(":")[0].removeprefix("www.")

    def challenged(self, domain: str) -> bool:
        """True when the site answered with a bot challenge (SiteGround's
        202, Cloudflare's "Just a moment...") — reachable, but not to us."""
        return self._host(domain) in getattr(self, "_challenged", set())

    async def _fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        json_body: dict | None = None,
        headers: dict | None = None,
        timeout: float = HTTP_TIMEOUT,
        retries: int = MAX_RETRIES,
    ) -> httpx.Response | None:
        """Fetch a URL with retries, exponential backoff and jitter.

        Returns the Response on a usable 2xx, or None on exhausted retries,
        block detection, or any transport error. Never raises.
        """
        last_status = None
        for attempt in range(retries):
            try:
                async with public_http_client(timeout=timeout) as client:
                    resp = await client.request(
                        method,
                        url,
                        json=json_body,
                        headers=self._headers(headers),
                    )
            except (httpx.TimeoutException, httpx.TransportError) as e:
                logger.debug(f"Fetch transport error ({url[:80]}): {e}")
                resp = None
            except Exception as e:
                logger.debug(f"Fetch unexpected error ({url[:80]}): {e}")
                return None

            if resp is not None:
                last_status = resp.status_code
                if resp.status_code in (200, 202, 403, 429, 503) and self._looks_blocked(
                        getattr(resp, "text", "") or "", resp.status_code):
                    # A bot challenge won't clear on retry: note it and stop.
                    self.__dict__.setdefault("_challenged", set()).add(self._host(url))
                    logger.debug(f"Fetch got a bot challenge ({resp.status_code}) for {url[:80]}")
                    return None
                # Retryable server / throttle responses.
                if resp.status_code in (429, 500, 502, 503, 504):
                    logger.debug(
                        f"Fetch got {resp.status_code} for {url[:80]} "
                        f"(attempt {attempt + 1}/{retries})"
                    )
                elif resp.status_code == 200:
                    return resp
                else:
                    # 4xx (non-429) — no point retrying.
                    logger.debug(f"Fetch got {resp.status_code} for {url[:80]}")
                    return None

            # Backoff before next attempt.
            if attempt < retries - 1:
                delay = BACKOFF_BASE * (2 ** attempt) + random.uniform(0, 1)
                await asyncio.sleep(delay)

        logger.debug(f"Fetch exhausted retries for {url[:80]} (last={last_status})")
        return None

    @staticmethod
    def _safe_soup(text: str) -> BeautifulSoup | None:
        """Parse HTML without ever raising."""
        try:
            return BeautifulSoup(text, "html.parser")
        except Exception as e:
            logger.debug(f"HTML parse failed: {e}")
            return None

    @staticmethod
    def _attr_str(value) -> str:
        """BS4 attributes can be a str or a list; coerce to a clean string."""
        if isinstance(value, (list, tuple)):
            return str(value[0]) if value else ""
        return str(value) if value else ""

    # ── Search backend abstraction ──

    def _query_limit(self) -> int:
        policy = scout_policy(getattr(self, "config", None))
        return max(MAX_QUERIES_PER_CYCLE, policy.max_queries_per_cycle) if policy.is_local else MAX_QUERIES_PER_CYCLE

    async def _web_search(self, query: str) -> list[tuple[str, str]]:
        """Search the web using DuckDuckGo first (free), then TinyFish (free
        with key), then Serper as a daily-capped failover.

        Returns list of (url, snippet) tuples and records the winning backend
        in ``self._last_search_backend``.
        """
        self._last_search_backend = ""
        stats = self.__dict__.setdefault("_search_stats", {"ddg": 0, "tinyfish": 0, "serper": 0, "serper_capped": 0})
        if self._queries_this_cycle >= self._query_limit():
            logger.info("Scout: Query limit reached for this cycle. Will continue next cycle.")
            return []

        self._queries_this_cycle += 1

        if self._queries_this_cycle > 1:
            await asyncio.sleep(random.uniform(*SEARCH_DELAY))

        policy = scout_policy(getattr(self, "config", None))
        serper_key = getattr(self.env, "serper_api_key", "") or ""
        tinyfish_key = getattr(self.env, "tinyfish_api_key", "") or ""

        # Order: DuckDuckGo (free) -> TinyFish (free if configured) -> Serper (capped failover).
        backends: list[tuple[str, object]] = [("ddg", lambda: self._search_duckduckgo(query))]
        if tinyfish_key:
            backends.append(("tinyfish", lambda: self._search_tinyfish(query, tinyfish_key)))
        if serper_key:
            backends.append(("serper", lambda: self._search_serper_capped(query, serper_key, policy.max_daily_serper_searches)))

        for name, backend in backends:
            try:
                results = await backend()
            except Exception as e:
                logger.debug(f"Search backend '{name}' raised: {e}")
                results = []
            if results:
                self._last_search_backend = name
                stats[name] = stats.get(name, 0) + 1
                return self._dedupe_results(results)

        logger.warning(f"Scout: All search backends returned no results for: {query[:80]}")
        return []

    async def _search_serper_capped(self, query: str, api_key: str, daily_cap: int) -> list[tuple[str, str]]:
        """Run Serper failover only when under the daily safety cap."""
        stats = self.__dict__.setdefault("_search_stats", {"ddg": 0, "tinyfish": 0, "serper": 0, "serper_capped": 0})
        if daily_cap <= 0:
            stats["serper_capped"] = stats.get("serper_capped", 0) + 1
            return []
        try:
            used = await self.state.daily_counter_get("serper_searches")
        except Exception:
            used = 0
        if used >= daily_cap:
            stats["serper_capped"] = stats.get("serper_capped", 0) + 1
            logger.info(f"Scout: Daily Serper backup cap reached ({used}/{daily_cap}); skipping failover.")
            return []
        try:
            await self.state.daily_counter_increment("serper_searches")
        except Exception as e:
            logger.debug(f"daily_counter_increment(serper_searches) failed: {e}")
        return await self._search_serper(query, api_key)

    @staticmethod
    def _dedupe_results(results: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Drop duplicate URLs while preserving order."""
        seen = set()
        out = []
        for url, snippet in results:
            if not url:
                continue
            norm = url.split("#")[0].rstrip("/")
            if norm in seen:
                continue
            seen.add(norm)
            out.append((url, snippet))
        return out

    async def _search_serper(self, query: str, api_key: str) -> list[tuple[str, str]]:
        """Search via Serper.dev API — daily-capped failover when free search blocks."""
        resp = await self._fetch(
            "https://google.serper.dev/search",
            method="POST",
            json_body={"q": query, "num": min(MAX_RESULTS_PER_QUERY, SERPER_MAX_NUM)},
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            retries=2,
        )
        if resp is None:
            return []
        try:
            data = resp.json()
        except (json.JSONDecodeError, ValueError) as e:
            logger.debug(f"Serper returned non-JSON: {e}")
            return []
        if not isinstance(data, dict):
            return []

        results = []
        for item in data.get("organic", []) or []:
            if not isinstance(item, dict):
                continue
            url = item.get("link", "") or ""
            snippet = item.get("snippet", "") or ""
            if url:
                results.append((url, snippet))
        return results[:MAX_RESULTS_PER_QUERY]

    async def _search_tinyfish(self, query: str, api_key: str) -> list[tuple[str, str]]:
        """Search via TinyFish Search API (free with a key, 30 searches a minute)."""
        resp = await self._fetch(
            f"https://api.search.tinyfish.ai?query={quote_plus(query)}",
            headers={"X-API-Key": api_key, "Accept": "application/json"},
            retries=2,
        )
        if resp is None:
            return []
        try:
            data = resp.json()
        except (json.JSONDecodeError, ValueError) as e:
            logger.debug(f"TinyFish returned non-JSON: {e}")
            return []
        if not isinstance(data, dict):
            return []

        results = []
        for item in data.get("results", []) or []:
            if not isinstance(item, dict):
                continue
            url = item.get("url", "") or ""
            snippet = item.get("snippet", "") or ""
            if url:
                results.append((url, snippet))
        return results[:MAX_RESULTS_PER_QUERY]

    _DDG_MIN_INTERVAL = 3.2
    _DDG_CHALLENGE_MARKERS = (
        "anomaly.js",
        "challenge-form",
        "select all squares containing a duck",
    )

    async def _search_duckduckgo(self, query: str) -> list[tuple[str, str]]:
        """Search via DuckDuckGo HTML using polite throttled POST + browser
        headers and explicit bot-challenge detection so failover triggers cleanly."""
        now = time.monotonic()
        wait = self._ddg_last_call + self._DDG_MIN_INTERVAL - now
        if self._ddg_last_call and wait > 0:
            await asyncio.sleep(wait)
        self._ddg_last_call = time.monotonic()

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://html.duckduckgo.com",
            "Referer": "https://html.duckduckgo.com/",
            "Sec-Ch-Ua": '"Chromium";v="122", "Not(A:Brand";v="24", "Google Chrome";v="122"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"macOS"',
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        try:
            async with public_http_client(timeout=12.0) as client:
                resp = await client.post(
                    "https://html.duckduckgo.com/html/",
                    content=f"q={quote_plus(query)}".encode("utf-8"),
                    headers=headers,
                )
        except Exception as e:
            logger.debug(f"DuckDuckGo transport error: {e}")
            return []

        if resp.status_code != 200:
            logger.debug(f"DuckDuckGo returned HTTP {resp.status_code}; failing over.")
            return []

        html = resp.text or ""
        low = html.lower()
        if any(marker in low for marker in self._DDG_CHALLENGE_MARKERS):
            logger.info("Scout: DuckDuckGo returned a bot challenge; failing over.")
            return []

        soup = self._safe_soup(html)
        if soup is None:
            return []

        results = []
        for result in soup.select(".result"):
            link = result.select_one(".result__a")
            snippet_el = result.select_one(".result__snippet")
            if not (link and link.get("href")):
                continue
            href = self._attr_str(link.get("href"))
            if "uddg=" in href:
                try:
                    params = parse_qs(urlparse(href).query)
                    real = params.get("uddg", [])
                    if real:
                        href = real[0]
                except Exception:
                    pass
            snippet = snippet_el.get_text().strip() if snippet_el else ""
            if href.startswith("http"):
                results.append((href, snippet))

        if results:
            logger.debug(f"DuckDuckGo returned {len(results)} results")
        return results[:MAX_RESULTS_PER_QUERY]

    # ── Strategy -1: Hunter named contacts (quota-gated) ──

    _HUNTER_STATUS_MAP = {
        "valid": "verified",
        "accept_all": "risky",
        "invalid": "invalid",
        "disposable": "invalid",
    }

    async def _prospect_via_hunter(self) -> int:
        """Pull Hunter's actual named-people data for companies with zero
        prospects — real name/title/email/verification, not a scrape guess.

        Draws from the same rotating pool as the team-page backfill, but at
        a much smaller pace and against the shared monthly Hunter budget.
        """
        api_key = getattr(self.env, "hunter_api_key", "") or ""
        if not api_key:
            return 0

        from sellbird.integrations.email_finder import (
            hunter_domain_people, hunter_searches_remaining, record_hunter_search,
        )

        remaining = await hunter_searches_remaining(self.state)
        if remaining <= 0:
            return 0

        batch_size = min(remaining, HUNTER_DOMAINS_PER_CYCLE)
        try:
            companies = await self.state.companies_needing_prospects(limit=batch_size)
        except Exception as e:
            logger.debug(f"companies_needing_prospects failed: {e}")
            return 0
        if not companies:
            return 0

        default_industry = (
            self.config.icp.industries[0] if self.config.icp.industries else ""
        )
        count = 0
        for company in companies:
            domain = (company.get("domain") or "").strip()
            if not domain:
                continue

            if await self._skip_listed_company(company, domain):
                continue
            if await hunter_searches_remaining(self.state) <= 0:
                break
            await record_hunter_search(self.state)
            people = await hunter_domain_people(domain, api_key)
            try:
                await self.state.mark_prospects_checked(company["id"])
            except Exception as e:
                logger.debug(f"mark_prospects_checked failed for {domain}: {e}")

            for person in people or []:
                if not isinstance(person, dict):
                    continue
                title = person.get("position") or ""
                if not self._title_matches_icp(title):
                    continue

                verification = person.get("verification") or {}
                hunter_status = (verification.get("status") or "").lower()
                email_status = self._HUNTER_STATUS_MAP.get(hunter_status, "guess")

                prospect = Prospect(
                    first_name=person.get("first_name") or "",
                    last_name=person.get("last_name") or "",
                    email=person.get("value") or "",
                    email_status=email_status,
                    email_verified=(email_status == "verified"),
                    linkedin_url=person.get("linkedin") or "",
                    company=company.get("name") or self._domain_to_name(domain),
                    company_id=company["id"],
                    title=title,
                    seniority=person.get("seniority") or self._infer_seniority(title),
                    industry=company.get("industry") or default_industry,
                    source="hunter_domain_search",
                    source_url=f"https://{domain}",
                )

                if not prospect.is_valid():
                    continue
                if await self._is_duplicate_prospect(prospect):
                    continue

                await self.state.add_prospect(prospect)
                self._remember_prospect(prospect)
                count += 1
                logger.info(
                    f"Scout: Added {prospect.full_name()} ({prospect.title}) "
                    f"at {prospect.company} [hunter]"
                )
                if count >= MAX_PROSPECTS_PER_CYCLE:
                    return count

        return count

    # ── Strategy 0: Known companies with zero prospects ──

    async def _prospect_via_known_companies(self) -> int:
        """Scrape team pages for companies already on file with no contacts.

        Company-only sources (`sellbird discover`, directory scraping, etc.)
        add rows to `companies` without ever finding a named person there.
        Left alone, those companies never get a contacts pass — every other
        strategy here skips a domain the moment it recognizes it, since
        they're built to discover companies and people together, not to
        revisit one after the other. This strategy is the backfill.
        """
        default_industry = (
            self.config.icp.industries[0] if self.config.icp.industries else ""
        )

        try:
            companies = await self.state.companies_needing_prospects(
                limit=MAX_COMPANIES_PER_CYCLE
            )
        except Exception as e:
            logger.debug(f"companies_needing_prospects failed: {e}")
            return 0

        if not companies:
            return 0

        logger.info(f"Scout: Backfilling contacts for {len(companies)} known companies...")

        count = 0
        for company in companies:
            domain = (company.get("domain") or "").strip()
            if not domain:
                continue

            if await self._skip_listed_company(company, domain):
                continue

            contacts = await self._contacts_from_company(
                company_id=company["id"],
                domain=domain,
                company_name=company.get("name") or self._domain_to_name(domain),
                industry=company.get("industry") or default_industry,
                source="known_company_backfill",
            )

            # Mark it checked regardless of outcome, so a company with no
            # scrapable team page rotates out instead of being retried
            # every cycle forever.
            try:
                await self.state.mark_prospects_checked(company["id"])
            except Exception as e:
                logger.debug(f"mark_prospects_checked failed for {domain}: {e}")

            for prospect in contacts:
                await self.state.add_prospect(prospect)
                count += 1
                logger.info(
                    f"Scout: Added {prospect.full_name()} ({prospect.title}) "
                    f"at {prospect.company} [backfill]"
                )
                if count >= MAX_PROSPECTS_PER_CYCLE:
                    return count

        return count

    # ── Strategy 1: LinkedIn ──

    async def _prospect_via_linkedin(self) -> int:
        """Search LinkedIn for ICP-matching profiles."""
        logger.info("Scout: Searching LinkedIn...")
        linkedin = LinkedInAutomation(
            self.env.linkedin_email, self.env.linkedin_password
        )

        try:
            await linkedin.start()
            if not await linkedin.login():
                logger.warning("Scout: LinkedIn login failed. Skipping.")
                return 0

            count = 0
            for title in self.config.icp.titles:
                for industry in self.config.icp.industries:
                    keywords = f"{title} {industry}"
                    try:
                        profiles = await linkedin.search_people(
                            keywords=keywords, max_results=10
                        )
                    except Exception as e:
                        logger.debug(f"LinkedIn search failed for '{keywords}': {e}")
                        continue

                    for profile in profiles or []:
                        if not isinstance(profile, dict):
                            continue

                        first_name = (profile.get("first_name") or "").strip()
                        last_name = (profile.get("last_name") or "").strip()
                        p_title = (profile.get("title") or title).strip()
                        company_name = (profile.get("company") or "").strip()
                        li_url = (profile.get("linkedin_url") or "").strip()

                        domain = ""
                        company_id = ""
                        if company_name:
                            try:
                                domain = await self._guess_domain(company_name)
                            except Exception:
                                domain = ""
                            if domain:
                                company_id = await self._ensure_company(
                                    name=company_name,
                                    domain=domain,
                                    industry=industry,
                                    source="linkedin_search",
                                )

                        email = ""
                        email_status = ""
                        if domain and first_name and last_name:
                            email, email_status = await self._resolve_email(
                                first_name, last_name, domain
                            )

                        prospect = Prospect(
                            first_name=first_name,
                            last_name=last_name,
                            email=email,
                            email_status=email_status,
                            email_verified=(email_status == "verified"),
                            linkedin_url=li_url,
                            company=company_name,
                            company_id=company_id,
                            title=p_title,
                            seniority=self._infer_seniority(p_title),
                            industry=industry,
                            source="linkedin_search",
                            source_url=li_url,
                        )

                        if not prospect.is_valid():
                            continue
                        if await self._is_duplicate_prospect(prospect):
                            continue

                        await self.state.add_prospect(prospect)
                        self._remember_prospect(prospect)
                        count += 1
                        logger.info(
                            f"Scout: Added prospect {prospect.full_name()} "
                            f"at {company_name}"
                        )
                        if count >= MAX_PROSPECTS_PER_CYCLE:
                            return count

            return count

        except LinkedInBrowserUnavailable as e:
            logger.warning("Scout: Skipping LinkedIn prospecting — %s", e)
            return 0
        finally:
            try:
                await linkedin.stop()
            except Exception as e:
                logger.debug(f"LinkedIn stop failed: {e}")

    # ── Strategy 2: Web search → LinkedIn profiles ──

    async def _prospect_via_profile_search(self) -> int:
        """Find LinkedIn profiles via web search (any backend)."""
        logger.info("Scout: Searching for LinkedIn profiles...")
        count = 0

        geo = self.config.icp.geography[0] if self.config.icp.geography else ""
        industry = self.config.icp.industries[0] if self.config.icp.industries else ""

        for title in self.config.icp.titles:
            if self._queries_this_cycle >= MAX_QUERIES_PER_CYCLE:
                break

            query = f'site:linkedin.com/in "{title}"'
            if industry:
                query += f' "{industry}"'
            if geo:
                query += f' "{geo}"'

            results = await self._web_search(query)

            for url, snippet in results:
                if "/in/" not in url:
                    continue

                parsed = self._parse_linkedin_url(url, snippet)
                if not parsed:
                    continue

                prospect = Prospect(
                    first_name=parsed.get("first_name", ""),
                    last_name=parsed.get("last_name", ""),
                    linkedin_url=url,
                    title=title,
                    seniority=self._infer_seniority(title),
                    industry=industry,
                    source="web_search",
                    source_url=url,
                )

                if not prospect.is_valid():
                    continue
                if await self._is_duplicate_prospect(prospect):
                    continue

                await self.state.add_prospect(prospect)
                self._remember_prospect(prospect)
                count += 1

                if count >= 15:
                    return count

        return count

    # ── Strategy 3: Smart Search + Pre-Registration AI Screening ──

    async def _fetch_for_site_reader(self, url: str):
        return await self._fetch(url, timeout=SCRAPE_TIMEOUT, retries=1)

    async def _can_spend_email_check(self) -> bool:
        """True when today's email verification count is below the daily cap."""
        cap = scout_policy(getattr(self, "config", None)).max_daily_email_checks
        if cap <= 0:
            return False
        state = getattr(self, "state", None)
        if state is None or not hasattr(state, "daily_counter_get"):
            return True
        try:
            used = await state.daily_counter_get("email_checks")
        except Exception:
            used = 0
        if used >= cap:
            logger.info(f"Scout: Daily email verification cap reached ({used}/{cap}); saving as guess.")
            return False
        return True

    async def _record_email_check(self) -> None:
        state = getattr(self, "state", None)
        if state is None or not hasattr(state, "daily_counter_increment"):
            return
        try:
            await state.daily_counter_increment("email_checks")
        except Exception as e:
            logger.debug(f"daily_counter_increment(email_checks) failed: {e}")

    async def _prospect_via_company_discovery(self) -> int:
        """Unified BDR prospecting: smart search -> shared site read -> AI
        screening before registration -> gated contact & email resolution.

        Every accepted/rejected decision is persisted immediately so short
        incremental rounds (including overnight research) never lose progress.
        """
        logger.info("Scout: Discovering and screening companies...")

        policy = scout_policy(self.config)
        icp_hash = icp_fingerprint(self.config)
        deadline = time.monotonic() + policy.soft_cycle_seconds
        default_industry = (
            self.config.icp.industries[0] if self.config.icp.industries else ""
        )

        queries = await plan_search_queries(
            self.brain,
            self.state,
            self.config,
            count=policy.max_queries_per_cycle,
            icp_hash=icp_hash,
        )
        if not queries:
            logger.info("Scout: No new search queries planned this cycle.")
            return 0

        checked = 0
        accepted = 0
        rejected = 0
        rejected_by_type: dict[str, int] = {}
        queries_run = 0
        prospects_added = 0
        stopped_reason = ""

        for query in queries:
            if time.monotonic() >= deadline:
                stopped_reason = "round time cap reached"
                break
            if checked >= policy.max_candidates_per_cycle:
                stopped_reason = "candidate cap reached"
                break
            if prospects_added >= MAX_PROSPECTS_PER_CYCLE:
                stopped_reason = "prospect cap reached"
                break

            results = await self._web_search(query)
            backend = self._last_search_backend or "none"
            queries_run += 1
            q_accepted = 0
            q_rejected = 0

            for url, _snippet in results:
                if time.monotonic() >= deadline:
                    stopped_reason = "round time cap reached"
                    break
                if checked >= policy.max_candidates_per_cycle:
                    stopped_reason = "candidate cap reached"
                    break

                domain = normalize_domain(url)
                if not self._is_candidate_domain(domain, url=url):
                    continue
                if entry := self._do_not_contact_entry(domain):
                    logger.info(
                        f"Scout: {domain} is on compliance.do_not_contact ({entry}); skipping."
                    )
                    self._seen_domains.add(domain)
                    continue
                try:
                    if await self.state.company_exists(domain):
                        self._seen_domains.add(domain)
                        continue
                except Exception as e:
                    logger.debug(f"company_exists check failed for {domain}: {e}")
                try:
                    cached = await self.state.get_discovery_evaluation(domain, icp_hash)
                    if cached is not None:
                        self._seen_domains.add(domain)
                        continue
                except Exception as e:
                    logger.debug(f"get_discovery_evaluation failed for {domain}: {e}")

                self._seen_domains.add(domain)
                checked += 1

                qual = await qualify_company(
                    self.brain,
                    domain,
                    self.config,
                    source_url=url,
                    fetch_fn=self._fetch_for_site_reader,
                    site_cache=self._site_reads,
                    challenged_hosts=self._challenged,
                )
                if qual.verdict == "error":
                    logger.info(f"Scout: Skipped {domain} (screening deferred: {qual.reason})")
                    continue

                try:
                    await self.state.record_discovery_evaluation(
                        domain=domain,
                        icp_hash=icp_hash,
                        verdict=qual.verdict,
                        company_type=qual.company_type,
                        estimated_size=qual.estimated_size,
                        fit_score=qual.fit_score,
                        reason=qual.reason,
                        source_url=url,
                    )
                except Exception as e:
                    logger.debug(f"record_discovery_evaluation failed for {domain}: {e}")

                if qual.verdict == "reject":
                    rejected += 1
                    q_rejected += 1
                    bucket = qual.company_type or "other"
                    rejected_by_type[bucket] = rejected_by_type.get(bucket, 0) + 1
                    logger.info(f"Scout: Rejected {domain} [{bucket}] — {qual.reason}")
                    continue

                # Accepted: save immediately with grounded company attributes.
                accepted += 1
                q_accepted += 1
                dossier = qual.dossier
                site = self._site_reads.get(self._host(domain), {})
                homepage_html = site["pages"][0][1] if site.get("pages") else ""
                company_name = (dossier.name if dossier and dossier.name else self._domain_to_name(domain))
                company_desc = (
                    (dossier.meta_description if dossier and dossier.meta_description else "")
                    or qual.bdr_brief
                )
                company_industry = qual.actual_industry or default_industry
                company_size = qual.estimated_size if qual.estimated_size and qual.estimated_size != "unknown" else ""
                company_notes = " ".join(p for p in (qual.bdr_brief, f"Fit ({qual.fit_score}): {qual.reason}" if qual.reason else "") if p).strip()

                company_id = await self._ensure_company(
                    name=company_name,
                    domain=domain,
                    website=(dossier.website if dossier and dossier.website else f"https://{domain}"),
                    description=company_desc[:500],
                    industry=company_industry,
                    company_size=company_size,
                    source="web_search",
                    source_url=url,
                    notes=company_notes[:1000],
                )
                if qual.research:
                    try:
                        await self.state.save_company_research(company_id, qual.research)
                    except Exception as e:
                        logger.debug(f"Scout: saving research dossier failed for {domain}: {e}")

                signal_note = ""
                try:
                    signal_note = await self._enrich_company_signals(
                        company_id, domain, homepage_html=homepage_html
                    )
                except Exception as e:
                    logger.debug(f"Signal enrichment failed for {domain}: {e}")
                combined_note = " ".join(p for p in (qual.bdr_brief, signal_note) if p).strip()[:500]

                # Gate email verification strictly to strong-fit accepted leads.
                strong_fit = qual.fit_score >= policy.min_email_verify_score
                contacts = await self._contacts_from_company(
                    company_id=company_id,
                    domain=domain,
                    company_name=company_name,
                    industry=company_industry,
                    signal_note=combined_note,
                    source="company_website",
                    verify_email=strong_fit,
                )
                if not contacts:
                    continue

                company_context = {
                    company_name.lower(): {
                        "domain": domain,
                        "description": company_desc,
                        "company_size": company_size or "unknown",
                        "industry": company_industry,
                        "bdr_brief": qual.bdr_brief,
                        "fit_score": qual.fit_score,
                    }
                }
                scored_contacts = await self._score_contacts(contacts, company_context=company_context)
                for prospect in scored_contacts:
                    await self.state.add_prospect(prospect)
                    prospects_added += 1
                    logger.info(
                        f"Scout: Added {prospect.full_name()} ({prospect.title}) "
                        f"at {prospect.company} [fit: {qual.fit_score}, score: {prospect.score}, "
                        f"email: {prospect.email_status}]"
                    )
                    if prospects_added >= MAX_PROSPECTS_PER_CYCLE:
                        break

            try:
                await self.state.record_discovery_query(
                    icp_hash=icp_hash,
                    query=query,
                    backend=backend,
                    results_count=len(results),
                    accepted_count=q_accepted,
                    rejected_count=q_rejected,
                )
            except Exception as e:
                logger.debug(f"record_discovery_query failed: {e}")

        self.last_discovery_summary = {
            "queries_run": queries_run,
            "search_backends": dict(self._search_stats),
            "checked": checked,
            "accepted": accepted,
            "rejected": rejected,
            "rejected_by_type": rejected_by_type,
            "prospects_added": prospects_added,
            "stopped": stopped_reason,
        }
        rej_detail = ", ".join(f"{v} {k}" for k, v in sorted(rejected_by_type.items(), key=lambda kv: -kv[1]))
        logger.info(
            f"Scout discovery summary: {queries_run} queries "
            f"(ddg={self._search_stats.get('ddg', 0)}, tinyfish={self._search_stats.get('tinyfish', 0)}, "
            f"serper={self._search_stats.get('serper', 0)}), "
            f"{checked} checked -> {accepted} accepted, {rejected} rejected"
            + (f" ({rej_detail})" if rej_detail else "")
            + f", {prospects_added} prospects added."
        )
        return prospects_added

    def _is_candidate_domain(self, domain: str, url: str = "") -> bool:
        """A domain worth pursuing: real, unseen, passing the unified junk & URL filter."""
        if not domain or len(domain) < 4:
            return False
        if domain in self._seen_domains:
            return False
        if is_junk(domain, url=url):
            return False
        return True

    async def _resolve_email(
        self, first_name: str, last_name: str, domain: str, *, verify: bool = True
    ) -> tuple[str, str]:
        """Find an email and return (address, honest_status).

        Only spends email verification credits when ``verify`` is True and the
        daily verification cap has room; otherwise returns a pattern guess
        without calling external verifiers.
        """
        if not (first_name and last_name and domain):
            return "", "invalid"
        do_verify = bool(verify) and await self._can_spend_email_check()
        evidence = getattr(self, "_site_evidence", {}).get(self._host(domain), {})
        try:
            result = await find_email(
                first_name, last_name, domain,
                verify=do_verify, env=self.env, state=self.state,
                known_emails=evidence.get("known") or None,
                default_pattern=evidence.get("default", DEFAULT_PATTERN),
                other_people=evidence.get("people") or None,
            )
            if do_verify and result.status in ("verified", "risky", "invalid"):
                await self._record_email_check()
        except Exception as e:
            logger.debug(f"find_email failed for {domain}: {e}")
            return "", "invalid"
        return result.email, result.status

    async def _score_contacts(
        self, contacts: list[Prospect], company_context: dict[str, dict] | None = None
    ) -> list[Prospect]:
        """Use the Brain to score and add personalization notes to found contacts,
        grounded in each company's real description, size, and BDR brief."""
        if not contacts:
            return contacts

        for c in contacts:
            c.score = self._heuristic_score(c)

        ctx_map = company_context or {}
        contact_summaries = []
        for i, c in enumerate(contacts):
            info = ctx_map.get((c.company or "").lower()) or {}
            extra_parts = []
            if info.get("domain"):
                extra_parts.append(f"Domain: {info['domain']}")
            if info.get("company_size"):
                extra_parts.append(f"Size: {info['company_size']}")
            if info.get("description"):
                extra_parts.append(f"About: {info['description'][:220]}")
            if info.get("bdr_brief"):
                extra_parts.append(f"BDR brief: {info['bdr_brief'][:240]}")
            extra = (" | " + " | ".join(extra_parts)) if extra_parts else ""
            contact_summaries.append(
                f"{i+1}. {c.full_name()} — {c.title} at {c.company} "
                f"({c.industry}). Email: {c.email or 'none'} [{c.email_status or 'unknown'}]. "
                f"Seniority: {c.seniority or 'unknown'}.{extra}"
            )

        product_name = getattr(self.config.product, "name", "") or ""
        product_desc = getattr(self.config.product, "description", "") or ""
        product_line = f"{product_name} — {product_desc}" if product_name else product_desc

        prompt = f"""You are analyzing a batch of sales prospects that have already been found and screened.
Your job is to score each one (1-100) based on how well they match the ICP, and write a short, grounded personalization note using the company details provided.

Our product: {product_line}
Target industries: {', '.join(self.config.icp.industries)}
Target titles: {', '.join(self.config.icp.titles)}
Target company size: {self.config.icp.company_size}
Buyer criteria: {'; '.join(getattr(self.config.icp, 'criteria', None) or []) or '(use product and ICP)'}

Here are the prospects to score, with website context:
{fence(chr(10).join(contact_summaries), "found prospects")}

{UNTRUSTED_RULE}

Return a JSON array with one object per prospect, in the same order:
[{{"index": 1, "score": 75, "personalization": "Short factual angle for outreach"}}, ...]

Score criteria:
- 80-100: Strong ICP match, right title, right company type and size
- 60-79: Good match, close to ICP
- 40-59: Partial or uncertain match
- 1-39: Weak match

Respond ONLY with the JSON array."""

        try:
            result = await self.brain.think_json(
                prompt, session_id="sellbird-scout-score",
                agent="scout", task="score_contacts",
            )
        except Exception as e:
            logger.warning(f"Scout: Brain scoring errored ({e}); using heuristic scores.")
            result = None

        if isinstance(result, list):
            for item in result:
                if not isinstance(item, dict):
                    continue
                try:
                    idx = int(item.get("index", 0)) - 1
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(contacts):
                    try:
                        score = int(item.get("score", contacts[idx].score))
                    except (TypeError, ValueError):
                        score = contacts[idx].score
                    contacts[idx].score = max(1, min(100, score))
                    note = item.get("personalization", "")
                    if isinstance(note, str) and note.strip():
                        contacts[idx].personalization_notes = note.strip()[:500]
        else:
            logger.warning("Scout: Brain scoring failed, using heuristic scores.")

        contacts = [c for c in contacts if c.score >= 30]
        contacts.sort(key=lambda c: c.score, reverse=True)
        return contacts

    def _heuristic_score(self, contact: Prospect) -> int:
        """Deterministic ICP fit score used as a fallback / baseline."""
        score = 40

        # Title / seniority fit.
        if self._title_matches_icp(contact.title):
            score += 25
        seniority_bonus = {
            "c_suite": 20, "vp": 15, "director": 10, "manager": 5, "individual": 0,
        }
        score += seniority_bonus.get(contact.seniority, 0)

        # Industry fit.
        if contact.industry and self.config.icp.industries:
            if any(
                ind.lower() in contact.industry.lower()
                or contact.industry.lower() in ind.lower()
                for ind in self.config.icp.industries
            ):
                score += 10

        # Deliverability: reward confidence in the address.
        if contact.email_status == "verified":
            score += 8
        elif contact.email_status == "risky":
            score += 3
        elif contact.email:
            score += 1

        # Timely buying signals (hiring for a relevant role right now)
        # outperform static fit — reward them strongly.
        if "Signal: hiring" in (contact.personalization_notes or ""):
            score += 10

        return max(1, min(100, score))

    # ── Shared utilities ──

    async def _ensure_company(
        self,
        name: str,
        domain: str,
        website: str = "",
        description: str = "",
        industry: str = "",
        company_size: str = "",
        location: str = "",
        source: str = "",
        source_url: str = "",
        notes: str = "",
    ) -> str:
        """Get or create a company record. Returns company_id."""
        try:
            existing = await self.state.get_company_by_domain(domain)
            if existing:
                return existing.id
        except Exception as e:
            logger.debug(f"get_company_by_domain failed for {domain}: {e}")

        company = Company(
            name=name,
            domain=domain,
            website=website or f"https://{domain}",
            description=description,
            industry=industry,
            company_size=company_size,
            location=location,
            source=source,
            source_url=source_url,
            notes=notes,
        )
        return await self.state.add_company(company)

    async def _resolve_base_url(
        self, domain: str, retries: int = 1
    ) -> tuple[str, httpx.Response | None]:
        """Return (working base url, its response) for the first scheme/www
        variant that actually answers, or ("", None) if none do.

        A bare `https://{domain}` guess marks plenty of live, real small
        businesses "unreachable" simply because they never got a TLS cert,
        or only answer on www — costing us the whole company or team-page
        scrape for a site that was never actually down.
        """
        for base in (
            f"https://{domain}", f"https://www.{domain}",
            f"http://{domain}", f"http://www.{domain}",
        ):
            resp = await self._fetch(base, timeout=SCRAPE_TIMEOUT, retries=retries)
            if resp is not None:
                return base, resp
            if self.challenged(domain):
                # Every variant lands on the same challenge: don't loop.
                logger.info(f"Scout: {domain} answered with a bot challenge; "
                            "skipped as challenged, not unreachable.")
                break
        return "", None

    async def _scrape_company_info(self, domain: str) -> dict:
        """Scrape a company's homepage for basic info. Pure Python."""
        info = {"name": "", "description": "", "website": f"https://{domain}"}

        base, resp = await self._resolve_base_url(domain, retries=2)
        if resp is None:
            return info
        info["website"] = base

        # Keep the raw HTML so signal detection reuses this fetch.
        info["_homepage_html"] = resp.text

        soup = self._safe_soup(resp.text)
        if soup is None:
            return info

        try:
            title_tag = soup.find("title")
            if title_tag:
                title_text = title_tag.get_text().strip()
                # Split on common separators to isolate the brand name.
                name = re.split(r"[|—–\-:]", title_text)[0].strip()
                if name:
                    info["name"] = name[:120]

            meta_desc = soup.find("meta", attrs={"name": "description"})
            if meta_desc and meta_desc.get("content"):
                info["description"] = self._attr_str(meta_desc.get("content")).strip()[:500]

            og_name = soup.find("meta", attrs={"property": "og:site_name"})
            if og_name and og_name.get("content"):
                og = self._attr_str(og_name.get("content")).strip()
                if og:
                    info["name"] = og[:120]

            if not info["description"]:
                og_desc = soup.find("meta", attrs={"property": "og:description"})
                if og_desc and og_desc.get("content"):
                    info["description"] = self._attr_str(og_desc.get("content")).strip()[:500]
        except Exception as e:
            logger.debug(f"Failed to parse company info for {domain}: {e}")

        return info

    async def _read_site(self, domain: str) -> dict:
        """Shared site reader cached per cycle across screening, people, and inbox passes."""
        cache = self.__dict__.setdefault("_site_reads", {})
        challenged = self.__dict__.setdefault("_challenged", set())
        return await read_company_site(
            domain,
            fetch_fn=self._fetch_for_site_reader,
            site_cache=cache,
            challenged_hosts=challenged,
        )

    async def _site_fetch(self, site: dict, url: str):
        """A fetch charged to the company's request budget (MAX_SITE_FETCHES)."""
        if site.get("fetches", 0) >= MAX_SITE_FETCHES:
            return None
        site["fetches"] = site.get("fetches", 0) + 1
        return await self._fetch(url, timeout=SCRAPE_TIMEOUT, retries=1)

    async def _scrape_team_page(self, domain: str) -> list[dict]:
        """The people a company's own site names, likeliest decision maker
        first: cards and lists, schema.org, and sentences ("owned and
        operated by...") across the pages its menu links to. CSS-class card
        parsing is only a fallback when none of those find anyone.

        Also learns what the site's published addresses say about its email
        format, for _resolve_email.
        """
        site = await self._read_site(domain)
        if not site["pages"]:
            return []
        home_url, home = site["pages"][0]
        site_name = site_name_from_html(home, domain)
        try:
            found = people_mod.find_people(site["pages"], domain, site_name)
        except Exception as e:
            logger.debug(f"People detection failed for {domain}: {e}")
            found = []
        if not found:
            found = self._people_from_cards(site["pages"])

        addresses: list[str] = []
        for _, html in site["pages"]:
            for addr in people_mod.emails_on_page(html):
                if addr not in addresses:
                    addresses.append(addr)
        site["addresses"] = addresses
        await self._learn_email_evidence(domain, addresses, found)
        return found

    async def _learn_email_evidence(self, domain: str, addresses: list[str], found: list[dict]):
        """Published addresses → the domain's pattern (and the exact address of
        anyone named on the site), plus the default to guess with when there
        is no evidence at all."""
        key = self._host(domain)
        named = [(p["first_name"], p["last_name"]) for p in found]
        known, pattern, confidence = site_email_evidence(addresses, named, key)
        self.__dict__.setdefault("_site_evidence", {})[key] = {
            "known": known,
            "people": named,
            "default": SMALL_BUSINESS_PATTERN if await self._known_small(key) else DEFAULT_PATTERN,
        }
        if pattern:
            try:
                await self.state.save_email_pattern(
                    key, pattern=pattern, confidence=confidence,
                    source="site_address" if known else "site_address_guess",
                )
                logger.debug(f"Scout: learned pattern {pattern} for {key} ({confidence:.2f})")
            except Exception as e:
                logger.debug(f"save_email_pattern failed: {e}")

    async def _known_small(self, domain: str) -> bool:
        """Is there a size signal independent of the website? The ICP's
        company size, the company's size on file, or a local-business
        listing (OpenStreetMap, DataForSEO Business Listings) as its source.
        Three executives on a homepage say nothing about headcount."""
        icp = getattr(getattr(self, "config", None), "icp", None)
        bound = company_size_upper(getattr(icp, "company_size", "") or "")
        if bound is not None and bound <= SMALL_COMPANY_MAX:
            return True
        try:
            company = await self.state.get_company_by_domain(domain)
        except Exception:
            company = None
        if company is None:
            return False
        size = company_size_upper(getattr(company, "company_size", "") or "")
        if size is not None and size <= SMALL_COMPANY_MAX:
            return True
        return (getattr(company, "source", "") or "") in LOCAL_BUSINESS_SOURCES

    def _people_from_cards(self, pages: list[tuple[str, str]]) -> list[dict]:
        """Fallback: CSS-class team cards (first heading = name). Only names
        that look like people, and only titles that read like titles — a
        bio paragraph under the name is not a title."""
        members, seen = [], set()
        for url, html in pages:
            soup = self._safe_soup(html)
            if soup is None:
                continue
            try:
                cards = soup.select(
                    ".team-member, .person, .staff, [class*='team'], "
                    "[class*='leadership'], [class*='member'], [class*='person']"
                )
            except Exception:
                cards = []
            for card in cards:
                name_el = card.select_one("h2, h3, h4, .name, [class*='name']")
                if not name_el:
                    continue
                split = people_mod.split_person_name(re.sub(r"\s+", " ", name_el.get_text()))
                if not split or (split[0].lower(), split[1].lower()) in seen:
                    continue
                title = ""
                for el in card.select(".title, .role, .position, [class*='title'], "
                                      "[class*='role'], [class*='position'], p, span"):
                    text = re.sub(r"\s+", " ", el.get_text()).strip()
                    if text and text != name_el.get_text().strip() and len(text) <= 80 \
                            and _reads_like_title(text):
                        title = text
                        break
                seen.add((split[0].lower(), split[1].lower()))
                owner = people_mod.is_owner_title(title)
                members.append({
                    "first_name": split[0], "last_name": split[1], "title": title[:120],
                    "owner": owner, "rank": people_mod.owner_rank(title, owner),
                    "source": "card", "evidence": f"{split[0]} {split[1]} — {title}",
                    "evidence_url": url,
                })
        members.sort(key=lambda m: -m["rank"])
        return members

    async def _contacts_from_company(
        self,
        company_id: str,
        domain: str,
        company_name: str,
        industry: str,
        signal_note: str = "",
        source: str = "company_website",
        verify_email: bool = True,
    ) -> list[Prospect]:
        """Team-page scrape → ICP-matched, email-resolved, deduped prospects."""
        try:
            team_members = await self._scrape_team_page(domain)
        except Exception as e:
            logger.debug(f"Team scrape failed for {domain}: {e}")
            return []

        contacts: list[Prospect] = []
        named_on_site = False
        considered = 0
        ranked = sorted(team_members, key=lambda m: -(m.get("rank") or 0))
        for member in ranked:
            title = member.get("title", "")
            owner = bool(member.get("owner"))
            if not (self._title_matches_icp(title) or (owner and self._icp_wants_owner())):
                continue

            first_name = member.get("first_name", "")
            last_name = member.get("last_name", "")
            if not first_name or not last_name:
                continue
            named_on_site = True
            if considered >= MAX_CONTACTS_PER_COMPANY:
                break
            considered += 1

            email, email_status = (
                await self._resolve_email(first_name, last_name, domain)
                if verify_email else
                await self._resolve_email(first_name, last_name, domain, verify=False)
            )

            prospect = Prospect(
                first_name=first_name,
                last_name=last_name,
                email=email,
                email_status=email_status,
                email_verified=(email_status == "verified"),
                company=company_name,
                company_id=company_id,
                title=title or ("Owner" if owner else ""),
                seniority="c_suite" if owner else self._infer_seniority(title),
                industry=industry,
                source=source,
                source_url=member.get("evidence_url") or f"https://{domain}",
                personalization_notes=signal_note,
            )

            if not prospect.is_valid():
                continue
            if await self._is_duplicate_prospect(prospect):
                continue

            self._remember_prospect(prospect)
            contacts.append(prospect)
            if owner:
                await self._observe_likely_owner(company_id, member)

        # The inbox is the fallback for a company Sellbird can't otherwise
        # reach: nobody named on its site, or a named owner whose address is
        # only a guess (never sent). A named person found here who is
        # already a prospect (a revisit), or anyone already on file from
        # another source, means the company is covered.
        reachable = any(c.email_status in ("verified", "risky") for c in contacts)
        if not reachable and (contacts or not named_on_site) \
                and await self._company_uncontacted(company_id):
            inbox = (
                await self._company_inbox_prospect(
                    company_id, domain, company_name, industry, signal_note,
                )
                if verify_email else
                await self._company_inbox_prospect(
                    company_id, domain, company_name, industry, signal_note,
                    verify=False,
                )
            )
            if inbox:
                contacts.append(inbox)
        return contacts

    async def _observe_likely_owner(self, company_id: str, member: dict):
        """Record LIKELY_OWNER for a company — only when the user confirmed
        that signal. The site's own evidence travels with it."""
        if not company_id:
            return
        try:
            confirmed = await self.state.confirmed_signal_codes()
        except Exception:
            return
        if "LIKELY_OWNER" not in (confirmed or set()):
            return
        name = f"{member.get('first_name', '')} {member.get('last_name', '')}".strip()
        explicit = people_mod.is_owner_title(member.get("title", ""))
        evidence = member.get("evidence") or ""
        try:
            await self.state.add_observations([{
                "signal_code": "LIKELY_OWNER", "company_id": company_id,
                "collector": "people", "value_num": 1,
                "value_text": f"{name} — {member.get('title') or 'owner'}: {evidence}"[:300],
                "confidence": 0.9 if explicit else 0.7,
                "evidence_url": member.get("evidence_url", ""),
            }])
        except Exception as e:
            logger.debug(f"LIKELY_OWNER observation failed for {company_id}: {e}")

    async def _company_uncontacted(self, company_id: str) -> bool:
        """True only when the company is on file and has no prospects yet."""
        if not company_id:
            return False
        try:
            return not await self.state.get_contacts_for_company(company_id)
        except Exception as e:
            logger.debug(f"Contact lookup failed for company {company_id}: {e}")
            return False

    async def _company_inbox_prospect(
        self, company_id: str, domain: str, company_name: str,
        industry: str, signal_note: str = "", *, verify: bool = True,
    ) -> Prospect | None:
        """The company's own published inbox, when its site names nobody.

        Small trade businesses rarely list a team, but most publish an
        info@ or office@ address that the owner or office manager reads.
        Only an address printed on the company's own site is used, never a
        guessed one, and verification follows the same strong-fit and daily-cap
        rules as named contacts.
        """
        email = await self._find_inbox_address(domain)
        if not email:
            return None
        do_verify = bool(verify) and await self._can_spend_email_check()
        if do_verify:
            try:
                status = await verify_published_address(email, env=self.env)
                if status in ("verified", "risky", "invalid"):
                    await self._record_email_check()
            except Exception as e:
                logger.debug(f"Inbox verification failed for {email}: {e}")
                status = "guess"
        else:
            status = "guess"
        prospect = Prospect(
            email=email,
            email_status=status,
            email_verified=(status == "verified"),
            company=company_name,
            company_id=company_id,
            title="General inbox",
            industry=industry,
            source=COMPANY_INBOX_SOURCE,
            source_url=f"https://{domain}",
            personalization_notes=signal_note,
        )
        if not prospect.is_valid() or await self._is_duplicate_prospect(prospect):
            return None
        self._remember_prospect(prospect)
        logger.info(f"Scout: No named owner at {domain}; using its published inbox {email} [{status}]")
        return prospect

    async def _find_inbox_address(self, domain: str) -> str:
        """Best general address published on the company's own pages.

        Reads the same pages as the people pass (plus /contact if it wasn't
        among them), the whole page, not just its top, decoding obfuscated
        addresses. An address on another domain counts only when that
        domain is clearly the business's own (it lands on this site).
        """
        site = await self._read_site(domain)
        if not site["base"]:
            return ""
        domain = self._host(domain)
        pages = list(site["pages"])
        if not any("contact" in url.lower() for url, _ in pages[1:]):
            for path in INBOX_PAGES:
                url = f"{site['base']}{path}"
                if people_mod._norm_url(url) in site["tried"]:
                    continue
                site["tried"].add(people_mod._norm_url(url))
                resp = await self._site_fetch(site, url)
                if resp is not None:
                    pages.append((url, getattr(resp, "text", "") or ""))

        candidates = []
        for _, text in pages:
            for addr in people_mod.emails_on_page(text):
                local, _, adomain = addr.partition("@")
                if local not in INBOX_PREFERRED or addr in candidates:
                    continue
                adomain = adomain.removeprefix("www.")
                if adomain != domain and not adomain.endswith("." + domain) \
                        and not await self._is_own_domain(adomain, site):
                    continue
                candidates.append(addr)
        if not candidates:
            return ""
        return min(candidates, key=lambda a: INBOX_PREFERRED.index(a.partition("@")[0]))

    async def _is_own_domain(self, other: str, site: dict) -> bool:
        """Is ``other`` the business's own second domain? True when its
        homepage lands on this site (phroofing.test redirects to
        prairieheritageroofing.test). One request, cached."""
        cache = self.__dict__.setdefault("_own_domains", {})
        if other in cache:
            return cache[other]
        cache[other] = False
        if not re.fullmatch(r"[a-z0-9\-]+(?:\.[a-z0-9\-]+)+", other or ""):
            return False
        resp = await self._site_fetch(site, f"https://{other}")
        if resp is not None:
            landed = self._host(str(getattr(resp, "url", "") or f"https://{other}"))
            cache[other] = landed == self._host(site["base"]) and landed != other
        return cache[other]

    # ── Strategy 4: Job boards — companies hiring for signal roles ──

    async def _prospect_via_hiring_boards(self) -> int:
        """Discover companies via job postings — the strongest intent signal.

        A company actively hiring a relevant role is in-market *right now*.
        Uses python-jobspy when installed (optional dependency:
        `pip install python-jobspy`); silently skipped otherwise.
        """
        try:
            from jobspy import scrape_jobs
        except ImportError:
            logger.debug("Scout: python-jobspy not installed; skipping job boards.")
            return 0

        keywords = self._signal_role_keywords()
        if not keywords:
            return 0
        search_term = keywords[0]
        geo = self.config.icp.geography[0] if self.config.icp.geography else ""

        logger.info(f"Scout: Searching job boards for '{search_term}' roles...")
        loop = asyncio.get_event_loop()

        def _search():
            return scrape_jobs(
                site_name=["indeed"],
                search_term=search_term,
                location=geo,
                results_wanted=15,
                hours_old=24 * 14,  # fresh signal only: last two weeks
            )

        try:
            df = await asyncio.wait_for(
                loop.run_in_executor(None, _search), timeout=120
            )
        except Exception as e:
            logger.warning(f"Scout: job-board search failed: {e}")
            return 0
        if df is None or getattr(df, "empty", True):
            return 0

        default_industry = (
            self.config.icp.industries[0] if self.config.icp.industries else ""
        )
        today = datetime.now(timezone.utc).date().isoformat()
        all_contacts: list[Prospect] = []
        companies_used = 0

        try:
            rows = df.to_dict("records")
        except Exception:
            return 0

        seen_names: set[str] = set()
        for row in rows:
            if companies_used >= 5:
                break
            company_name = str(row.get("company") or "").strip()
            job_title = str(row.get("title") or "").strip()[:80]
            if not company_name or company_name.lower() in seen_names:
                continue
            seen_names.add(company_name.lower())

            try:
                domain = await self._guess_domain(company_name)
            except Exception:
                domain = ""
            if not self._is_candidate_domain(domain):
                continue
            if entry := self._do_not_contact_entry(domain):
                logger.info(
                    f"Scout: {domain} is on compliance.do_not_contact ({entry}); skipping.")
                continue
            if await self.state.company_exists(domain):
                self._seen_domains.add(domain)
                continue
            self._seen_domains.add(domain)
            companies_used += 1

            info = await self._scrape_company_info(domain)
            company_id = await self._ensure_company(
                name=info.get("name") or company_name,
                domain=domain,
                website=info.get("website", f"https://{domain}"),
                description=info.get("description", ""),
                industry=default_industry,
                source="job_board",
                source_url=str(row.get("job_url") or ""),
            )

            signal = {"type": "hiring", "detail": job_title, "found_at": today}
            try:
                await self.state.update_company_signals(
                    company_id, new_signals=[signal]
                )
            except Exception as e:
                logger.debug(f"update_company_signals failed: {e}")

            signal_note = f"Signal: hiring {job_title} (posted on job board)"
            from sellbird.integrations.tech_detect import detect_tech
            tech = detect_tech(info.get("_homepage_html", ""))
            if tech:
                await self.state.update_company_signals(company_id, tech_stack=tech)
                signal_note += ". Tech on site: " + ", ".join(tech[:5])

            contacts = await self._contacts_from_company(
                company_id=company_id,
                domain=domain,
                company_name=info.get("name") or company_name,
                industry=default_industry,
                signal_note=signal_note[:400],
                source="job_board",
            )
            all_contacts.extend(contacts)

        if not all_contacts:
            logger.info("Scout: job-board sweep found no ICP-matching contacts.")
            return 0

        scored = await self._score_contacts(all_contacts)
        count = 0
        for prospect in scored:
            await self.state.add_prospect(prospect)
            count += 1
            logger.info(
                f"Scout: Added {prospect.full_name()} ({prospect.title}) "
                f"at {prospect.company} via job-board signal [score: {prospect.score}]"
            )
            if count >= MAX_PROSPECTS_PER_CYCLE:
                break
        return count

    # ── Buying signals (tech stack + hiring) ──

    def _signal_role_keywords(self) -> list[str]:
        """Role keywords that indicate in-market intent (config or ICP titles)."""
        from sellbird.collectors.ats import role_keywords
        return role_keywords(self.config.icp)

    async def _enrich_company_signals(
        self, company_id: str, domain: str, homepage_html: str = ""
    ) -> str:
        """Detect tech stack + hiring signals, persist them, return a note.

        The returned note seeds prospects' personalization_notes so the
        Writer references something true and current instead of flattery.
        """
        from sellbird.integrations.tech_detect import detect_tech

        if not homepage_html:
            resp = await self._fetch(
                f"https://{domain}", timeout=SCRAPE_TIMEOUT, retries=1
            )
            homepage_html = resp.text if resp is not None else ""

        tech = detect_tech(homepage_html)

        signals: list[dict] = []
        try:
            hiring_roles = await self._scrape_hiring_signals(domain)
        except Exception as e:
            logger.debug(f"Hiring scan failed for {domain}: {e}")
            hiring_roles = []
        today = datetime.now(timezone.utc).date().isoformat()
        for role in hiring_roles:
            signals.append({"type": "hiring", "detail": role, "found_at": today})

        if tech or signals:
            try:
                await self.state.update_company_signals(
                    company_id, tech_stack=tech, new_signals=signals
                )
            except Exception as e:
                logger.debug(f"update_company_signals failed for {domain}: {e}")

        notes = []
        if hiring_roles:
            notes.append("Signal: hiring " + ", ".join(hiring_roles[:2]))
        if tech:
            notes.append("Tech on site: " + ", ".join(tech[:5]))
        note = ". ".join(notes)
        if note:
            logger.info(f"Scout: signals for {domain} — {note}")
        return note[:400]

    _CAREERS_PATHS = ("/careers", "/jobs", "/careers/", "/join-us", "/join",
                      "/about/careers", "/company/careers", "/work-with-us")

    async def _scrape_hiring_signals(self, domain: str) -> list[str]:
        """Scan the company's careers page for open roles matching our
        signal keywords. Returns matched role titles (deduped, capped)."""
        keywords = self._signal_role_keywords()
        if not keywords:
            return []

        for path in self._CAREERS_PATHS:
            resp = await self._fetch(
                f"https://{domain}{path}", timeout=SCRAPE_TIMEOUT, retries=1
            )
            if resp is None:
                continue
            soup = self._safe_soup(resp.text)
            if soup is None:
                continue

            roles: list[str] = []
            seen = set()
            try:
                elements = soup.select("a, h2, h3, h4, li")
            except Exception:
                elements = []
            for el in elements[:400]:
                text = re.sub(r"\s+", " ", el.get_text()).strip()
                if not (4 <= len(text) <= 80):
                    continue
                low = text.lower()
                if not any(k in low for k in keywords):
                    continue
                key = low[:60]
                if key in seen:
                    continue
                seen.add(key)
                roles.append(text[:80])
                if len(roles) >= 3:
                    return roles
            if roles:
                return roles
            # A reachable careers page with no keyword hits still means we
            # checked — don't try more paths for this domain.
            return []
        return []

    async def _guess_domain(self, company_name: str) -> str:
        """Guess a company's domain from its name and confirm it resolves."""
        name = company_name.lower().strip()
        for suffix in [" inc", " llc", " ltd", " corp", " co", " group",
                       " incorporated", " limited", " company"]:
            if name.endswith(suffix):
                name = name[: -len(suffix)]
        name = re.sub(r"[^a-z0-9]", "", name)
        if not name:
            return ""

        for tld in (".com", ".io", ".co"):
            domain = f"{name}{tld}"
            resp = await self._fetch(
                f"https://{domain}", method="HEAD", timeout=6, retries=1
            )
            if resp is not None and resp.status_code < 400:
                return domain
        return ""

    def _extract_domain(self, url: str) -> str:
        """Extract the registrable-ish domain from a URL."""
        return normalize_domain(url)

    def _domain_to_name(self, domain: str) -> str:
        """Convert a domain to a rough company name."""
        if not domain:
            return ""
        name = domain.split(".")[0]
        return name.replace("-", " ").title()

    def _title_matches_icp(self, title: str) -> bool:
        """Check if a job title matches the ICP target titles.

        Word-based (see people.title_matches): "Vice President" doesn't
        satisfy "President", and owner synonyms (Proprietor, Principal,
        Managing Partner, Founder, CEO) satisfy an owner-type ICP.
        """
        if not title:
            return False
        if self.config.icp.titles:
            return people_mod.title_matches(title, self.config.icp.titles)
        # No explicit ICP titles → fall back to any senior title.
        title_lower = fold_accents(title).lower()
        return any(re.search(rf"(?<![\w-]){re.escape(kw)}\b", title_lower)
                   for kw in _SENIOR_KEYWORDS)

    def _icp_wants_owner(self) -> bool:
        """Does the ICP target owners (Owner, Founder, President, CEO...)?"""
        titles = self.config.icp.titles
        return not titles or people_mod.title_matches("", titles, owner=True)

    def _infer_seniority(self, title: str) -> str:
        """Infer seniority level from a job title."""
        if not title:
            return ""
        t = fold_accents(title).lower()
        # "Directeur général adjoint", "Adjointe à la présidence": below the top.
        deputy = re.search(r"\b(?:adjointe?|assistante?|sous-\w+)\b", t)
        vice = re.search(r"\bvice[- ]president", t)
        if any(kw in t for kw in ["ceo", "cto", "cfo", "cmo", "coo", "cro",
                                  "chief", "founder", "co-founder", "owner",
                                  "president", "pdg", "p.-d.g", "proprietaire",
                                  "fondat"]) and not vice and not deputy:
            return "c_suite"
        # The directeur général runs a Québec small business.
        if re.search(r"\bdirect(?:eur|rice) generale?\b", t) and not deputy:
            return "c_suite"
        if vice or any(kw in t for kw in ["vp", "svp", "evp", "head of"]):
            return "vp"
        if any(kw in t for kw in ["director", "directeur", "directrice"]):
            return "director"
        if any(kw in t for kw in ["manager", "team lead", "lead ", "gerant", "gestionnaire",
                                  "superviseur", "contremaitre", "chef d'equipe"]):
            return "manager"
        return "individual"

    def _parse_linkedin_url(self, url: str, snippet: str) -> dict | None:
        """Parse a LinkedIn profile URL and snippet to extract a name.

        Prefers the snippet (real cased names) and falls back to the URL slug.
        """
        # 1) Snippet often starts with "First Last - Title at Company".
        if snippet:
            name_match = re.match(
                r"^\s*([A-Z][a-z]+)\s+([A-Z][a-z'\-]+)", snippet.strip()
            )
            if name_match:
                return {
                    "first_name": name_match.group(1),
                    "last_name": name_match.group(2),
                }

        # 2) Fall back to the URL slug.
        match = re.search(r"/in/([\w][\w-]+)", url)
        if match:
            slug = match.group(1)
            # Remove trailing hex/numeric IDs that LinkedIn appends.
            slug = re.sub(r"-[0-9a-f]{4,}$", "", slug)
            slug = re.sub(r"-\d+$", "", slug)
            parts = [p for p in slug.split("-") if p]
            # Drop pure-numeric noise tokens.
            parts = [p for p in parts if not p.isdigit()]
            if len(parts) >= 2:
                return {
                    "first_name": parts[0].title(),
                    "last_name": " ".join(p.title() for p in parts[1:]),
                }

        return None
