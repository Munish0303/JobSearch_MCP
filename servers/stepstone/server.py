"""StepStone.de MCP server: token-lean job search + job detail tools.

Scrapes the public search page (embedded __PRELOADED_STATE__ JSON) and the
job detail page (data-at="section-text-*" blocks). Output is compact plain
text, not raw JSON/HTML, to keep LLM token use low.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import logging

import httpx
from bs4 import BeautifulSoup
from mcp.server.mcpserver import MCPServer

logging.getLogger("httpx").setLevel(logging.WARNING)

BASE = "https://www.stepstone.de"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
}
SEEN_FILE = Path(__file__).with_name("seen_jobs.json")
STATE_RE = re.compile(
    r'__PRELOADED_STATE__\["app-unifiedResultlist"\]\s*=\s*(\{.*?\});\s*\n', re.S
)
SECTIONS = {
    "intro": "section-text-introduction-content",
    "tasks": "section-text-description-content",
    "profile": "section-text-profile-content",
    "benefits": "section-text-benefits-content",
}

mcp = MCPServer(
    "stepstone",
    instructions=(
        "Search StepStone.de jobs. Use search_jobs first (compact one-line results; "
        "region='NRW' searches a whole state), list_filters to discover filter values, "
        "then get_job only for promising ids. Keep max_chars low unless needed."
    ),
)
_client = httpx.Client(headers=HEADERS, timeout=20, follow_redirects=True)


def _slug(s: str) -> str:
    s = s.strip().lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    return quote(re.sub(r"\s+", "-", s), safe="-")


def _load_seen() -> set[str]:
    try:
        return set(json.loads(SEEN_FILE.read_text()))
    except Exception:
        return set()


def _save_seen(seen: set[str]) -> None:
    SEEN_FILE.write_text(json.dumps(sorted(seen)))


def _parse_age(spec: str) -> timedelta | None:
    """'6h', '24h', '3d', '2w', or a bare number (= days). Empty/0 = no limit."""
    spec = (spec or "").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([hdw]?)", spec)
    if not m or float(m.group(1)) == 0:
        if spec and spec != "0":
            raise ValueError(f"posted_within must look like 6h, 24h, 3d or 2w, got {spec!r}")
        return None
    n, unit = float(m.group(1)), m.group(2) or "d"
    return timedelta(hours=n) if unit == "h" else timedelta(days=n * (7 if unit == "w" else 1))


# --- Filter vocabularies (StepStone facet ids, verified 2026-11-27) ---------
REGIONS = {
    "nordrhein-westfalen": "38690", "nrw": "38690", "bayern": "38687", "by": "38687",
    "baden-württemberg": "38699", "baden-wuerttemberg": "38699", "bw": "38699",
    "berlin": "548975", "hessen": "38698", "niedersachsen": "38691",
    "hamburg": "548976", "schleswig-holstein": "38692", "sachsen": "38695",
    "rheinland-pfalz": "38689", "rlp": "38689", "bremen": "548977",
    "brandenburg": "38693", "thüringen": "38697", "thueringen": "38697",
    "mecklenburg-vorpommern": "38694", "sachsen-anhalt": "38696", "saarland": "38688",
}
CONTRACTS = {
    "werkstudent": "617606", "student": "617606", "praktikum": "613370",
    "internship": "613370", "festanstellung": "611349", "permanent": "611349",
    "befristet": "611348", "temporary": "611348", "thesis": "611352",
    "abschlussarbeit": "611352", "trainee": "611353", "berufseinstieg": "611353",
    "ausbildung": "611354", "zeitarbeit": "617607", "freelance": "617608",
}
WORK_POLICY = {"remote": "611350", "hybrid": "611351", "onsite": "611347", "vor ort": "611347"}
WORK_TYPE = {
    "teilzeit": "80002", "part-time": "80002", "parttime": "80002",
    "vollzeit": "80001", "full-time": "80001", "fulltime": "80001",
}
# Dynamic facets resolved by name against the live result page.
FACETS = {
    "sector": ("sectors", "se"), "discipline": ("herdwickDisciplines", "hdi"),
    "skill": ("skills", "fsk"), "category": ("categories", "fu"),
    "city": ("cities", "fci"), "country": ("countries", "re"),
}
LIST_TYPES = {
    "workPolicy": "work_policy", "worktypes": "work_type", "contractTypes": "contract",
    "regions": "region", "cities": "city", "herdwickDisciplines": "discipline",
    "sectors": "sector", "categories": "category", "skills": "skill",
    "applicationMethod": "quick_apply",
}


def _lookup(value: str, table: dict, label: str) -> list[str]:
    out = []
    for v in (x.strip().lower() for x in value.split(",") if x.strip()):
        if v not in table:
            opts = ", ".join(sorted(set(table)))
            raise ValueError(f"unknown {label} {v!r}; options: {opts}")
        out.append(table[v])
    return out


def _path(query: str, location: str) -> str:
    path = f"/jobs/{_slug(query)}" if query else "/jobs"
    return path + (f"/in-{_slug(location)}" if location else "")


def _base_params(location, radius, region, contract, work_policy, work_type,
                 quick_apply, sort) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = []
    if location:
        params.append(("radius", str(radius)))
    params += [("fre", i) for i in _lookup(region, REGIONS, "region")]
    params += [("ct", i) for i in _lookup(contract, CONTRACTS, "contract")]
    params += [("wp", i) for i in _lookup(work_policy, WORK_POLICY, "work_policy")]
    params += [("wt", i) for i in _lookup(work_type, WORK_TYPE, "work_type")]
    if quick_apply:
        params.append(("am", "INTERNAL"))
    if sort:
        if sort not in ("date", "relevance"):
            raise ValueError("sort must be 'date' or 'relevance'")
        params.append(("orderByField", sort))
    return params


def _fetch(path: str, params: list[tuple[str, str]]) -> dict:
    r = _client.get(BASE + path, params=params)
    r.raise_for_status()
    m = STATE_RE.search(r.text)
    if not m:
        raise RuntimeError("StepStone page layout changed: result JSON not found")
    return json.loads(m.group(1))["searchResults"]


def _facet_children(res: dict, ftype: str) -> list[dict]:
    for f in res.get("filters") or []:
        if f.get("type") == ftype:
            return f.get("children") or []
    return []


def _resolve_facets(spec: str, res: dict) -> list[tuple[str, str]]:
    """'sector=IT & Tech; skill=Python|SQL' -> [('se','611392'), ('fsk',..), ..]."""
    params = []
    for pair in (x for x in spec.split(";") if x.strip()):
        key, _, vals = pair.partition("=")
        key = key.strip().lower()
        if key not in FACETS:
            raise ValueError(f"unknown facet {key!r}; options: {', '.join(FACETS)}")
        ftype, param = FACETS[key]
        kids = _facet_children(res, ftype)
        for v in (x.strip().lower() for x in vals.split("|") if x.strip()):
            hit = next((c for c in kids if c["text"].lower() == v or str(c["id"]).lower() == v), None)
            if not hit:
                subs = [c for c in kids if v in c["text"].lower()]
                hit = max(subs, key=lambda c: c.get("count") or 0) if subs else None
            if not hit:
                top = ", ".join(c["text"] for c in kids[:15]) or "(none for this search)"
                raise ValueError(f"{key} {v!r} not available here; options: {top}. "
                                 "Use list_filters to see all.")
            params.append((param, str(hit["id"])))
    return params


def _age_bucket(window: timedelta | None) -> str:
    if window and window <= timedelta(days=1):
        return "age_1"
    if window and window <= timedelta(days=7):
        return "age_7"
    if window and window <= timedelta(days=30):
        return "age_30"
    return ""


@mcp.tool()
def search_jobs(
    query: str = "",
    location: str = "",
    radius: int = 30,
    region: str = "",
    contract: str = "",
    work_policy: str = "",
    work_type: str = "",
    facets: str = "",
    quick_apply: bool = False,
    sort: str = "",
    posted_within: str = "",
    exclude: str = "",
    pages: int = 1,
    only_new: bool = False,
    snippets: bool = False,
) -> str:
    """Search StepStone.de. Returns one compact line per job:
    id | title | company | location | posted date [| remote].

    query: keywords, e.g. "werkstudent data science" (empty = all jobs).
    location: city, e.g. "Dortmund". radius: km around it (ignored without location).
    region: German state(s), comma = OR, e.g. "NRW" or "nrw,hessen". Use instead of
        location to search a whole state.
    contract: werkstudent, praktikum, festanstellung, befristet, thesis, trainee,
        ausbildung, zeitarbeit, freelance (comma = OR).
    work_policy: remote, hybrid, onsite (comma = OR).
    work_type: teilzeit or vollzeit.
    facets: name-matched filters, "key=value|value; key=value". Keys: sector,
        discipline, skill, category, city, country. e.g. "discipline=IT; skill=Python".
        Costs one extra request; call list_filters to see valid values.
    quick_apply: only jobs with StepStone quick apply ("Schnelle Bewerbung").
    sort: "date" (newest first) or "relevance".
    posted_within: "6h", "24h", "3d", "1w" (bare number = days; empty = any time).
    exclude: comma-separated words; titles containing any are dropped (e.g. "senior,lead").
    pages: result pages to fetch (25 jobs each, max 5).
    only_new: hide jobs already returned by an earlier only_new search (persisted).
    snippets: add a ~200-char summary per job (costs more tokens).
    """
    pages = max(1, min(pages, 5))
    bad = [w.strip().lower() for w in exclude.split(",") if w.strip()]
    window = _parse_age(posted_within)
    cutoff = datetime.now(timezone.utc) - window if window else None
    path = _path(query, location)
    params = _base_params(location, radius, region, contract, work_policy, work_type,
                          quick_apply, sort)
    # StepStone's own age filter narrows results server-side so pages aren't
    # wasted on old jobs; the exact cutoff below trims to the precise window.
    if ag := _age_bucket(window):
        params.append(("ag", ag))
    if facets.strip():
        params += _resolve_facets(facets, _fetch(path, params))

    seen = _load_seen() if only_new else set()
    lines, total, ids = [], None, set()
    for p in range(1, pages + 1):
        res = _fetch(path, params + [("page", str(p))])
        if total is None:
            total = res.get("meta", {}).get("total")
        items = res.get("items") or []
        for it in items:
            jid = str(it.get("id"))
            title = it.get("title") or ""
            if jid in ids or jid in seen:
                continue
            if bad and any(w in title.lower() for w in bad):
                continue
            posted = it.get("datePosted") or ""
            if cutoff and posted:
                try:
                    if datetime.fromisoformat(posted.replace("Z", "+00:00")) < cutoff:
                        continue
                except ValueError:
                    pass
            ids.add(jid)
            parts = [jid, title, it.get("companyName") or "?", it.get("location") or "?", posted[:10]]
            if it.get("workFromHome"):
                parts.append("remote")
            line = " | ".join(parts)
            if snippets and it.get("textSnippet"):
                line += "\n  " + it["textSnippet"][:200].strip()
            lines.append(line)
        pc = (res.get("unifiedPagination") or {}).get("pageCount") or 1
        if p >= pc or len(items) < 25:
            break

    if only_new:
        _save_seen(seen | ids)
    head = f"{len(lines)} jobs shown ({total} exact matches; rest are nearby/related)"
    return head + ("\n" + "\n".join(lines) if lines else "")


@mcp.tool()
def list_filters(
    query: str = "",
    location: str = "",
    radius: int = 30,
    region: str = "",
    contract: str = "",
    work_policy: str = "",
    types: str = "",
    limit: int = 12,
) -> str:
    """Show the filter values StepStone offers for a search, with job counts, so you
    can pick values for search_jobs (region/contract/work_policy/work_type/facets).

    types: comma-separated subset of work_policy, work_type, contract, region, city,
        discipline, sector, category, skill, quick_apply (empty = all).
    limit: max values per filter.
    """
    want = {t.strip() for t in types.split(",") if t.strip()}
    params = _base_params(location, radius, region, contract, work_policy, "", False, "")
    res = _fetch(_path(query, location), params)
    out = [f"{res.get('meta', {}).get('total')} jobs match"]
    for f in res.get("filters") or []:
        name = LIST_TYPES.get(f.get("type"))
        if not name or (want and name not in want):
            continue
        kids = (f.get("children") or [])[:limit]
        if kids:
            out.append(f"{name}: " + "; ".join(f"{c['text']} ({c.get('count')})" for c in kids))
    return "\n".join(out)


@mcp.tool()
def get_job(
    job_id: str,
    sections: str = "intro,tasks,profile",
    max_chars: int = 2500,
) -> str:
    """Get the text of one StepStone job (by numeric id from search_jobs, or full URL).

    sections: comma-separated subset of intro,tasks,profile,benefits.
    max_chars: truncate total output to this length.
    """
    url = job_id if job_id.startswith("http") else f"{BASE}/stellenangebote--x--{job_id.strip()}-inline.html"
    r = _client.get(url)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    head = []
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            d = json.loads(tag.string or "")
        except Exception:
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting":
            org = (d.get("hiringOrganization") or {}).get("name", "")
            emp = d.get("employmentType")
            head.append(f"{d.get('title', '')} — {org}")
            if emp:
                head.append(f"Type: {', '.join(emp) if isinstance(emp, list) else emp}")
            break
    head.append(f"URL: {r.url}".split("?")[0])

    body = []
    for name in [s.strip() for s in sections.split(",")]:
        el = soup.find(attrs={"data-at": SECTIONS.get(name, "")}) if name in SECTIONS else None
        if not el:
            continue
        for li in el.find_all("li"):
            li.replace_with("- " + li.get_text(" ", strip=True))
        text = re.sub(r"\n\s*\n+", "\n", el.get_text("\n", strip=True))
        body.append(f"## {name}\n{text}")

    if not body:
        body.append("(no sections found — external/custom posting; open URL)")
    out = "\n".join(head) + "\n\n" + "\n\n".join(body)
    return out if len(out) <= max_chars else out[:max_chars] + "…[truncated]"


if __name__ == "__main__":
    mcp.run()
