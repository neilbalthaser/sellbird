"""Smart search query planner for BDR-style prospecting.

Translates the operator's full ICP (industries, company size, geography,
buyer criteria, exclusions) and product context into targeted web searches
aimed at finding real buyer company homepages, rotating past queries and
pivoting away from noisy search angles based on recent rejections.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path

from sellbird.config import company_size_upper
from sellbird.paths import PROJECT_ROOT
from sellbird.textio import read_user_text
from sellbird.untrusted import UNTRUSTED_RULE, fence

logger = logging.getLogger("sellbird.collectors.query_planner")

_LISTICLE_QUERY_RE = re.compile(
    r"\b(?:top|best|list\s+of)\b.*\b(?:companies|firms|startups|agencies|tools)\b",
    re.I,
)


def _read_competitors_text(root: Path | None = None) -> str:
    path = (root or PROJECT_ROOT) / "skills" / "competitive_intel.md"
    try:
        return read_user_text(path).strip()
    except OSError:
        return ""


def icp_fingerprint(config, root: Path | None = None) -> str:
    """Stable short hash of the ICP + product + competitors settings.

    When the operator edits any of these fields, the hash changes so cached
    rejections and past search queries automatically refresh.
    """
    product = getattr(config, "product", None)
    icp = getattr(config, "icp", None)
    payload = {
        "product_name": (getattr(product, "name", "") or "").strip(),
        "product_description": (getattr(product, "description", "") or "").strip(),
        "industries": [s.strip().lower() for s in (getattr(icp, "industries", None) or []) if s and s.strip()],
        "company_size": (getattr(icp, "company_size", "") or "").strip().lower(),
        "titles": [s.strip().lower() for s in (getattr(icp, "titles", None) or []) if s and s.strip()],
        "geography": [s.strip().lower() for s in (getattr(icp, "geography", None) or []) if s and s.strip()],
        "criteria": [s.strip().lower() for s in (getattr(icp, "criteria", None) or []) if s and s.strip()],
        "exclusions": [s.strip().lower() for s in (getattr(icp, "exclusions", None) or []) if s and s.strip()],
        "competitors_hash": hashlib.sha256(_read_competitors_text(root).encode("utf-8")).hexdigest()[:12],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _clean_query(query: str, company_size: str = "") -> str:
    """Normalize and guard against listicle/literal-size query shapes."""
    q = re.sub(r"\s+", " ", (query or "").strip()).strip("\"'")
    if not q or len(q) < 4 or len(q) > 220:
        return ""
    if _LISTICLE_QUERY_RE.search(q):
        return ""
    # Strip literal employee-range phrases that only match directories/articles.
    size_clean = (company_size or "").strip()
    if size_clean and re.search(r"\bemployees?\b", size_clean, re.I):
        q = re.sub(re.escape(f'"{size_clean}"'), "", q, flags=re.I)
        q = re.sub(re.escape(size_clean), "", q, flags=re.I)
        q = re.sub(r"\s+", " ", q).strip()
    return q if len(q) >= 4 else ""


def _fallback_queries(config, recent: set[str], count: int) -> list[str]:
    """Clean deterministic queries used when the AI brain is unavailable.

    Rotates across every configured industry and geography using buyer-homepage
    footprints (pricing, founder/about pages, indie/bootstrapped cues for small
    targets) while keeping away from listicles and literal size ranges.
    """
    icp = config.icp
    industries = [i.strip() for i in (icp.industries or []) if i and i.strip()]
    geos = [g.strip() for g in (icp.geography or []) if g and g.strip()] or [""]
    upper = company_size_upper(icp.company_size)
    is_micro = upper is not None and upper <= 10

    patterns = (
        ('"{industry}" founder pricing {geo} -blog -list -directory',
         '"{industry}" bootstrapped OR "solo founder" {geo} -news -magazine',
         '"{industry}" "about us" founder {geo} -advisory -directory')
        if is_micro else
        ('"{industry}" pricing "book a demo" {geo} -blog -directory',
         '"{industry}" platform "about us" {geo} -list -news',
         '"{industry}" solutions customers {geo} -directory -reviews')
    )

    out: list[str] = []
    seen = set(recent)
    for pat in patterns:
        for industry in industries or [getattr(config.product, "name", "") or "software"]:
            for geo in geos:
                raw = pat.format(industry=industry, geo=f'"{geo}"' if geo else "")
                q = _clean_query(raw, icp.company_size)
                if q and q.lower() not in seen:
                    seen.add(q.lower())
                    out.append(q)
                    if len(out) >= count:
                        return out
    return out


async def plan_search_queries(
    brain,
    state,
    config,
    *,
    count: int = 6,
    icp_hash: str = "",
) -> list[str]:
    """Generate fresh, targeted web search queries for Scout.

    Reads past queries and recent rejections from ``state`` so each cycle
    explores new angles across all configured industries and pivots away from
    noisy patterns.
    """
    count = max(1, int(count))
    icp_hash = icp_hash or icp_fingerprint(config)
    recent_list: list[str] = []
    rejections: list[dict] = []
    try:
        recent_list = await state.recent_discovery_queries(icp_hash, limit=30)
        rejections = await state.recent_rejections(icp_hash, limit=12)
    except Exception as e:
        logger.debug("query_planner: history lookup failed: %s", e)

    recent_lower = {q.strip().lower() for q in recent_list if q and q.strip()}

    if brain is None or getattr(brain, "paused_reason", ""):
        return _fallback_queries(config, recent_lower, count)

    icp = config.icp
    product = config.product
    criteria = list(getattr(icp, "criteria", None) or [])
    exclusions = list(getattr(icp, "exclusions", None) or [])

    history_block = "\n".join(f"- {q}" for q in recent_list[:15]) or "(none yet)"
    rejection_lines = []
    for r in rejections[:10]:
        rtype = r.get("company_type") or "other"
        reason = r.get("reason") or ""
        rejection_lines.append(f"- {r.get('domain', '')} [{rtype}]: {reason}")
    rejection_block = "\n".join(rejection_lines) or "(none yet)"

    prompt = f"""You are a BDR researcher planning web search queries to discover real company homepages that match our Ideal Customer Profile (ICP).

Our product: {product.name} — {product.description}

Target ICP:
- Industries: {', '.join(icp.industries or [])}
- Target company size: {icp.company_size or 'any'}
- Target buyer titles: {', '.join(icp.titles or [])}
- Geography: {', '.join(icp.geography or [])}
- Buyer criteria: {'; '.join(criteria) if criteria else '(use product and ICP context)'}
- Non-buyer exclusions: {'; '.join(exclusions) if exclusions else '(exclude directories, media, job boards, and direct competitors)'}

Search strategy guidance:
- Write {count} fresh, distinct web search queries that land directly on real target companies' own websites (homepages, product pages, pricing pages, or founder/about pages).
- Spread queries across different industries and geographies from the list above so every cycle explores new segments.
- Match phrases real target companies actually write on their own sites (for example: product terminology, pricing/signup cues, bootstrapped/independent/founder language for small teams, or niche vertical service terms).
- Use short, natural queries (5 to 12 words) with at most 2-3 helpful exclusion tokens (like -directory -news -advisory) when they sharpen results.
- Choose angles that differ from the recent queries below and steer toward genuine buyers rather than the recently rejected company types.

Recent queries already tried:
{fence(history_block, "recent queries")}

Recently rejected search hits (use this feedback to pick sharper angles):
{fence(rejection_block, "recent rejections")}

{UNTRUSTED_RULE}

Return a JSON object with a single key "queries" containing an array of {count} query strings:
{{"queries": ["query 1", "query 2"]}}"""

    planned: list[str] = []
    try:
        resp = await brain.think_json(
            prompt,
            session_id="sellbird-scout-plan",
            agent="scout",
            task="plan_queries",
        )
        raw_queries = []
        if isinstance(resp, dict) and isinstance(resp.get("queries"), list):
            raw_queries = resp["queries"]
        elif isinstance(resp, list):
            raw_queries = resp
        seen = set(recent_lower)
        for item in raw_queries:
            if not isinstance(item, str):
                continue
            cleaned = _clean_query(item, icp.company_size)
            if cleaned and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                planned.append(cleaned)
                if len(planned) >= count:
                    break
    except Exception as e:
        logger.warning("query_planner: AI planning failed (%s); using fallback queries.", e)

    if len(planned) < count:
        seen = recent_lower | {q.lower() for q in planned}
        planned.extend(_fallback_queries(config, seen, count - len(planned)))

    return planned[:count]
