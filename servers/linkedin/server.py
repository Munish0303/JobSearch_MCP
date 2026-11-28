"""LinkedIn MCP server (read-only, no login): token-lean job search + job detail.

Uses LinkedIn's public guest endpoints, the same ones the logged-out jobs page
calls:
  search: /jobs-guest/jobs/api/seeMoreJobPostings/search  (HTML cards, 10 per call)
  detail: /jobs-guest/jobs/api/jobPosting/<id>            (HTML fragment)
Output is compact plain text. Detail keeps only the "About the job" text and
drops the company block, premium ads and "More jobs" lists that the logged-in
page carries.

Pacing lives here, not in the prompt: >= 4 s between requests, one 25 s
back-off retry on HTTP 429 / challenge pages. A failure that persists comes back
as a single "ERROR <kind>: ..." line so the caller can switch to its fallback.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
from bs4 import BeautifulSoup
from mcp.server.mcpserver import MCPServer

logging.getLogger("httpx").setLevel(logging.WARNING)

BASE = "https://www.linkedin.com/jobs-guest/jobs/api"
# A browser User-Agent gets a JavaScript challenge page; the plain client UA
# gets the real HTML (verified 2026-11-28). Do not "fix" this to a Chrome UA.
HEADERS = {"Accept-Language": "de-DE,de;q=0.9,en;q=0.8"}
MIN_GAP_S = 4.0
BACKOFF_S = 25.0
PAGE = 10  # cards per guest search call

# State keys match the StepStone server's, so one recipe works for both.
REGIONS = {
    "nrw": "North Rhine-Westphalia, Germany",
    "nordrhein-westfalen": "North Rhine-Westphalia, Germany",
    "niedersachsen": "Lower Saxony, Germany",
    "hessen": "Hesse, Germany",
    "rlp": "Rhineland-Palatinate, Germany",
    "rheinland-pfalz": "Rhineland-Palatinate, Germany",
    "saarland": "Saarland, Germany",
    "bayern": "Bavaria, Germany", "by": "Bavaria, Germany",
    "bw": "Baden-Württemberg, Germany",
    "baden-wuerttemberg": "Baden-Württemberg, Germany",
    "baden-württemberg": "Baden-Württemberg, Germany",
    "berlin": "Berlin, Germany",
    "hamburg": "Hamburg, Germany",
    "bremen": "Bremen, Germany",
    "schleswig-holstein": "Schleswig-Holstein, Germany",
    "mecklenburg-vorpommern": "Mecklenburg-West Pomerania, Germany",
    "brandenburg": "Brandenburg, Germany",
    "sachsen": "Saxony, Germany",
    "sachsen-anhalt": "Saxony-Anhalt, Germany",
    "thueringen": "Thuringia, Germany", "thüringen": "Thuringia, Germany",
    "germany": "Germany", "deutschland": "Germany",
}
JOB_TYPES = {"full_time": "F", "part_time": "P", "contract": "C", "temporary": "T",
             "internship": "I", "volunteer": "V", "other": "O"}
WORK_TYPES = {"onsite": "1", "remote": "2", "hybrid": "3"}

mcp = MCPServer(
    "linkedin-jobs",
    instructions=(
        "Search LinkedIn jobs without logging in. Use search_jobs first (one line per "
        "job; region='nrw,hessen' searches whole states, pacing is handled inside), "
        "then get_job only for ids that survive deduplication. A line starting with "
        "ERROR means LinkedIn is blocking for now; use another source."
    ),
)
_client = httpx.Client(headers=HEADERS, timeout=25, follow_redirects=True)
_last = 0.0


class SourceError(Exception):
    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind


def _get(url: str, params: dict | None = None) -> str:
    """Paced GET with one back-off retry. Raises SourceError on persistent failure."""
    global _last
    for attempt in (1, 2):
        wait = MIN_GAP_S - (time.monotonic() - _last)
        if wait > 0:
            time.sleep(wait)
        try:
            r = _client.get(url, params=params)
        except httpx.HTTPError as e:
            r, err = None, f"network: {e}"
        _last = time.monotonic()
        if r is not None:
            if r.status_code == 404:
                raise SourceError("not_found", "job not found (expired or wrong id)")
            challenge = "<meta http-equiv=\"refresh\"" in r.text[:600]
            if r.status_code == 200 and not challenge:
                return r.text
            err = "challenge page" if challenge else f"HTTP {r.status_code}"
        if attempt == 1:
            time.sleep(BACKOFF_S)
    kind = "rate_limited" if "429" in err or "challenge" in err else "fetch_failed"
    raise SourceError(kind, err)


def _parse_window(spec: str) -> timedelta | None:
    spec = (spec or "").strip().lower()
    if not spec or spec == "0":
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([hdw]?)", spec)
    if not m:
        raise ValueError(f"posted_within must look like 6h, 24h, 3d or 1w, got {spec!r}")
    n, unit = float(m.group(1)), m.group(2) or "d"
    return timedelta(hours=n) if unit == "h" else timedelta(days=n * (7 if unit == "w" else 1))


def _codes(value: str, table: dict, label: str) -> str:
    out = []
    for v in (x.strip().lower() for x in value.split(",") if x.strip()):
        if v not in table:
            raise ValueError(f"unknown {label} {v!r}; options: {', '.join(table)}")
        out.append(table[v])
    return ",".join(out)


def _text(el) -> str:
    """Element text on one line; '|' becomes '/' so it cannot break result columns."""
    if not el:
        return ""
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).replace("|", "/").strip()


def _cards(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for card in soup.select("div.base-search-card, div.job-search-card"):
        urn = card.get("data-entity-urn") or ""
        m = re.search(r"(\d{6,})", urn)
        if not m:
            link = card.select_one("a.base-card__full-link")
            m = re.search(r"-(\d{6,})\?", link["href"]) if link else None
        if not m:
            continue
        t = card.select_one("time")
        out.append({
            "id": m.group(1),
            "title": _text(card.select_one(".base-search-card__title")),
            "company": _text(card.select_one(".base-search-card__subtitle")) or "?",
            "location": _text(card.select_one(".job-search-card__location")) or "?",
            "date": (t.get("datetime") if t else "") or "",
            "age": _text(t),
        })
    return out


@mcp.tool()
def search_jobs(
    query: str,
    region: str = "",
    location: str = "",
    work_type: str = "",
    job_type: str = "part_time,internship",
    posted_within: str = "",
    sort: str = "date",
    exclude: str = "",
    pages: int = 3,
) -> str:
    """Search LinkedIn jobs (no login). One line per job:
    id | title | company | location | posted date (age)

    query: keywords, e.g. "Werkstudent Data Science".
    region: German state key(s), comma = one search per state, e.g.
        "nrw,niedersachsen,hessen,rlp,saarland", or "germany". Keys: nrw, niedersachsen,
        hessen, rlp, saarland, bayern, bw, berlin, hamburg, bremen, schleswig-holstein,
        mecklenburg-vorpommern, brandenburg, sachsen, sachsen-anhalt, thueringen, germany.
    location: free-text place instead of region, e.g. "Dortmund, Germany".
    work_type: onsite, remote, hybrid (comma = OR). For remote-anywhere use
        region="germany", work_type="remote".
    job_type: full_time, part_time, contract, temporary, internship (comma = OR;
        empty = any).
    posted_within: "1h", "24h", "3d", "1w" (empty = any time).
    sort: "date" (newest first) or "relevance".
    exclude: comma-separated words; titles containing any are dropped.
    pages: pages of 10 jobs per state (max 10).
    Pacing (>= 4 s per request) is applied inside, so a 5-state, 3-page call takes
    about a minute.
    """
    pages = max(1, min(pages, 10))
    window = _parse_window(posted_within)
    places = []
    if location.strip():
        places.append(location.strip())
    for key in (x.strip().lower() for x in region.split(",") if x.strip()):
        if key not in REGIONS:
            raise ValueError(f"unknown region {key!r}; options: {', '.join(REGIONS)}")
        if REGIONS[key] not in places:
            places.append(REGIONS[key])
    if not places:
        places = ["Germany"]
    base = {"keywords": query}
    if window:
        base["f_TPR"] = f"r{int(window.total_seconds())}"
    if jt := _codes(job_type, JOB_TYPES, "job_type"):
        base["f_JT"] = jt
    if wt := _codes(work_type, WORK_TYPES, "work_type"):
        base["f_WT"] = wt
    if sort == "date":
        base["sortBy"] = "DD"
    elif sort != "relevance":
        raise ValueError("sort must be 'date' or 'relevance'")
    cutoff_day = (datetime.now(timezone.utc) - window).date().isoformat() if window else ""
    bad = [w.strip().lower() for w in exclude.split(",") if w.strip()]

    lines, seen, errors = [], set(), []
    for place in places:
        start = 0
        for _ in range(pages):
            try:
                cards = _cards(_get(f"{BASE}/seeMoreJobPostings/search",
                                    {**base, "location": place, "start": start}))
            except SourceError as e:
                errors.append(f"ERROR {e.kind}: {place} start={start}: {e}; try another source")
                break
            for c in cards:
                if c["id"] in seen:
                    continue
                if bad and any(w in c["title"].lower() for w in bad):
                    continue
                if cutoff_day and c["date"] and c["date"] < cutoff_day:
                    continue
                seen.add(c["id"])
                lines.append(" | ".join([c["id"], c["title"], c["company"], c["location"],
                                         f"{c['date']} ({c['age']})"]))
            if len(cards) < PAGE:
                break
            start += len(cards)
        if errors and errors[-1].startswith("ERROR rate_limited"):
            # Further states would hit the same limit; stop and report the rest.
            done = places.index(place)
            skipped = places[done + 1:]
            if skipped:
                errors.append("ERROR rate_limited: not searched: " + "; ".join(skipped))
            break
    head = f"{len(lines)} jobs ({len(places)} location(s))"
    return "\n".join([head] + lines + errors)


@mcp.tool()
def get_job(job_id: str, max_chars: int = 8000) -> str:
    """Get one LinkedIn job's full posting text (by numeric id or a /jobs/view/ URL).

    Returns a short header (title, company, location, posted, employment type, URL)
    followed by only the "About the job" text: no company block, ads or similar-jobs
    list. max_chars truncates the total output.
    """
    m = re.search(r"(\d{6,})", job_id)
    if not m:
        raise ValueError("job_id must be a numeric LinkedIn job id or a /jobs/view/ URL")
    jid = m.group(1)
    try:
        html = _get(f"{BASE}/jobPosting/{jid}")
    except SourceError as e:
        tail = "" if e.kind == "not_found" else "; try another source"
        return f"ERROR {e.kind}: job {jid}: {e}{tail}"
    soup = BeautifulSoup(html, "html.parser")
    title = _text(soup.select_one(".top-card-layout__title, .topcard__title"))
    company = _text(soup.select_one(".topcard__org-name-link, .topcard__flavor"))
    place = _text(soup.select_one(".topcard__flavor--bullet"))
    posted = _text(soup.select_one(".posted-time-ago__text"))
    crit = {}
    for li in soup.select("li.description__job-criteria-item"):
        k = _text(li.select_one(".description__job-criteria-subheader"))
        v = _text(li.select_one(".description__job-criteria-text"))
        if k:
            crit[k] = v
    closed = soup.select_one(".closed-job") or "No longer accepting applications" in html

    head = [f"{title} — {company}", " | ".join(x for x in [place, posted and f"posted {posted}",
                                                           crit.get("Employment type", "")] if x)]
    if closed:
        head.append("STATUS: no longer accepting applications")
    head.append(f"URL: https://www.linkedin.com/jobs/view/{jid}/")

    desc = soup.select_one(".show-more-less-html__markup, .description__text")
    if desc:
        for br in desc.find_all("br"):
            br.replace_with("\n")
        for li in desc.find_all("li"):
            li.replace_with("\n- " + li.get_text(" ", strip=True) + "\n")
        for blk in desc.find_all(["p", "div", "h1", "h2", "h3", "h4", "strong", "ul", "ol"]):
            blk.insert_before("\n")
        text = desc.get_text("", strip=False)
        text = re.sub(r"[ \t ]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n", text).strip()
        # Guest markup can end with LinkedIn UI words; cut them if present.
        text = re.split(r"\n\s*(?:Show more|Show less|Mehr anzeigen|Weniger anzeigen|… more"
                        r"|\.\.\. more|Set alert for similar jobs)\b", text)[0].strip()
    else:
        text = "(no description found; open URL)"
    out = "\n".join(head) + "\n\n" + text
    return out if len(out) <= max_chars else out[:max_chars] + "…[truncated]"


if __name__ == "__main__":
    mcp.run()
