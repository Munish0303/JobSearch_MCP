"""Bundesagentur für Arbeit Jobbörse MCP server (read-only): token-lean job search
+ job detail.

Uses the public REST API behind the Jobsuche app (X-API-Key: jobboerse-jobsuche):
  search: /pc/v6/jobs                         (v4 search returns 403 since 2026)
  detail: /pc/v4/jobdetails/<base64(refnr)>   (v6 detail returns 403; v4 still works)
Both verified 2026-11-28. The API is undocumented and has moved before, so a
403/404 on search comes back as "ERROR api_changed: ..." for the caller to
switch to the browser fallback.
"""
from __future__ import annotations

import base64
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
from mcp.server.mcpserver import MCPServer

logging.getLogger("httpx").setLevel(logging.WARNING)

API = "https://rest.arbeitsagentur.de/jobboerse/jobsuche-service"
HEADERS = {"X-API-Key": "jobboerse-jobsuche", "Accept": "application/json"}
WEB = "https://www.arbeitsagentur.de/jobsuche/jobdetail/"
MIN_GAP_S = 1.0
BACKOFF_S = 20.0
PAGE_SIZE = 100  # API maximum

# Same state keys as the StepStone and LinkedIn servers, mapped to the API's
# address.region codes. States are filtered on that field after one nationwide
# query, because `wo=<state>` is unreliable: "Hessen", "Sachsen" and
# "Brandenburg" resolve to small towns of those names (verified 2026-11-28).
REGIONS = {
    "nrw": "NORDRHEIN_WESTFALEN", "nordrhein-westfalen": "NORDRHEIN_WESTFALEN",
    "niedersachsen": "NIEDERSACHSEN", "hessen": "HESSEN",
    "rlp": "RHEINLAND_PFALZ", "rheinland-pfalz": "RHEINLAND_PFALZ",
    "saarland": "SAARLAND", "bayern": "BAYERN", "by": "BAYERN",
    "bw": "BADEN_WUERTTEMBERG", "baden-wuerttemberg": "BADEN_WUERTTEMBERG",
    "baden-württemberg": "BADEN_WUERTTEMBERG", "berlin": "BERLIN", "hamburg": "HAMBURG",
    "bremen": "BREMEN", "schleswig-holstein": "SCHLESWIG_HOLSTEIN",
    "mecklenburg-vorpommern": "MECKLENBURG_VORPOMMERN", "brandenburg": "BRANDENBURG",
    "sachsen": "SACHSEN", "sachsen-anhalt": "SACHSEN_ANHALT",
    "thueringen": "THUERINGEN", "thüringen": "THUERINGEN",
    "germany": "", "deutschland": "",
}
REGION_SHORT = {
    "NORDRHEIN_WESTFALEN": "NRW", "NIEDERSACHSEN": "Niedersachsen", "HESSEN": "Hessen",
    "RHEINLAND_PFALZ": "RLP", "SAARLAND": "Saarland", "BAYERN": "Bayern",
    "BADEN_WUERTTEMBERG": "BW", "BERLIN": "Berlin", "HAMBURG": "Hamburg", "BREMEN": "Bremen",
    "SCHLESWIG_HOLSTEIN": "SH", "MECKLENBURG_VORPOMMERN": "MV", "BRANDENBURG": "Brandenburg",
    "SACHSEN": "Sachsen", "SACHSEN_ANHALT": "Sachsen-Anhalt", "THUERINGEN": "Thüringen",
}
# Werkstudent postings are filed under both "Arbeit" and "Praktikum/Trainee",
# so the search does not filter by angebotsart; titles are filtered instead.
STUDENT_TITLE = re.compile(
    r"werks?student|working[\s-]?student|student(?:ische|ischer)?\s*(?:hilfskraft|aushilfe|mitarbeit)"
    r"|studentische|student\s+assistant|studierende|\bhiwi\b|\bshk\b|\bwhk\b|student\s+job",
    re.I,
)

mcp = MCPServer(
    "arbeitsagentur",
    instructions=(
        "Search the Bundesagentur für Arbeit Jobbörse. Use search_jobs first (one line "
        "per job; region='nrw,hessen' searches whole states; Werkstudent titles only by "
        "default), then get_job only for refnrs that survive deduplication. A line "
        "starting with ERROR means the API failed or changed; use another source."
    ),
)
_client = httpx.Client(headers=HEADERS, timeout=25, follow_redirects=True)
_last = 0.0


class SourceError(Exception):
    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind


def _get(path: str, params: dict | None = None) -> dict:
    global _last
    err = ""
    for attempt in (1, 2):
        wait = MIN_GAP_S - (time.monotonic() - _last)
        if wait > 0:
            time.sleep(wait)
        try:
            r = _client.get(API + path, params=params)
            _last = time.monotonic()
            if r.status_code == 200:
                return r.json()
            if r.status_code in (403, 404, 410):
                kind = "not_found" if "jobdetails" in path and r.status_code != 403 else "api_changed"
                raise SourceError(kind, f"HTTP {r.status_code} on {path.split('?')[0]}")
            err = f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            _last = time.monotonic()
            err = f"network: {e}"
        except ValueError:
            err = "response was not JSON"
        if attempt == 1:
            time.sleep(BACKOFF_S)
    raise SourceError("rate_limited" if "429" in err else "fetch_failed", err)


def _days(spec: str) -> int | None:
    """'24h' / '3d' / '1w' / bare number of days -> API day count (0 = today)."""
    spec = (spec or "").strip().lower()
    if not spec:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([hdw]?)", spec)
    if not m:
        raise ValueError(f"posted_within must look like 24h, 3d or 1w, got {spec!r}")
    n, unit = float(m.group(1)), m.group(2) or "d"
    hours = n if unit == "h" else n * 24 * (7 if unit == "w" else 1)
    now = datetime.now().astimezone()
    start = now - timedelta(hours=hours)
    return max(0, (now.date() - start.date()).days)


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("|", "/")).strip()


def _regions(job: dict) -> list[str]:
    return [(loc.get("adresse") or {}).get("region", "") for loc in job.get("stellenlokationen") or []]


def _place(job: dict) -> str:
    locs = job.get("stellenlokationen") or ([job["arbeitsort"]] if job.get("arbeitsort") else [])
    out = []
    for loc in locs[:3]:
        a = loc.get("adresse", loc)
        if a.get("ort"):
            st = REGION_SHORT.get(a.get("region", ""), "")
            out.append(a["ort"] + (f" ({st})" if st else ""))
    more = len(locs) - 3
    return ", ".join(out) + (f" +{more}" if more > 0 else "") if out else "?"


@mcp.tool()
def search_jobs(
    query: str,
    region: str = "",
    location: str = "",
    radius: int = 25,
    posted_within: str = "",
    remote: bool = False,
    title_filter: bool = True,
    exclude: str = "",
    pages: int = 3,
) -> str:
    """Search the Arbeitsagentur Jobbörse. One line per job:
    refnr | title | company | place (state) | first published [| homeoffice]

    query: keywords, e.g. "Werkstudent Data Science" (the API matches title and text).
    region: German state key(s), comma = OR, e.g. "nrw,niedersachsen,hessen,rlp,saarland".
        Keys as the StepStone server; empty or "germany" = all of Germany. One nationwide
        query is made and lines are kept by the job's state, so several states cost no
        extra requests.
    location: a city instead of region, e.g. "Dortmund"; radius in km around it.
    posted_within: "24h", "3d", "1w" (converted to whole days; empty = any time).
        Lines first published before the window's start date are dropped.
    remote: only jobs flagged home-office possible (any state unless region is set).
    title_filter: keep only Werkstudent / working student / studentische Hilfskraft
        style titles (default True). False returns every hit.
    exclude: comma-separated words; titles containing any are dropped.
    pages: pages of 100 raw hits (max 10). The header says when more exist.
    """
    pages = max(1, min(pages, 10))
    days = _days(posted_within)
    cutoff = (datetime.now().astimezone() - timedelta(days=days)).date().isoformat() \
        if days is not None else ""
    want = set()
    for key in (x.strip().lower() for x in region.split(",") if x.strip()):
        if key not in REGIONS:
            raise ValueError(f"unknown region {key!r}; options: {', '.join(REGIONS)}")
        if REGIONS[key]:
            want.add(REGIONS[key])
    bad = [w.strip().lower() for w in exclude.split(",") if w.strip()]
    params = {"was": query, "size": PAGE_SIZE}
    if location.strip():
        params.update(wo=location.strip(), umkreis=radius)
    if days is not None:
        params["veroeffentlichtseit"] = days

    lines, seen, errors, raw, total = [], set(), [], 0, 0
    for page in range(1, pages + 1):
        try:
            data = _get("/pc/v6/jobs", {**params, "page": page})
        except SourceError as e:
            errors.append(f"ERROR {e.kind}: page {page}: {e}; try another source")
            break
        items = data.get("ergebnisliste") or []
        total = data.get("maxErgebnisse") or 0
        raw += len(items)
        for j in items:
            ref = j.get("referenznummer") or j.get("refnr")
            title = _clean(j.get("stellenangebotsTitel") or j.get("titel") or "")
            if not ref or ref in seen:
                continue
            if want and not want.intersection(_regions(j)):
                continue
            if title_filter and not STUDENT_TITLE.search(title):
                continue
            if bad and any(w in title.lower() for w in bad):
                continue
            pub = j.get("datumErsteVeroeffentlichung") or \
                (j.get("veroeffentlichungszeitraum") or {}).get("von") or ""
            if cutoff and pub and pub < cutoff:
                continue
            if remote and not j.get("homeofficemoeglich"):
                continue
            seen.add(ref)
            parts = [ref, title, _clean(j.get("firma") or j.get("arbeitgeber") or "?"),
                     _place(j), pub]
            if j.get("homeofficemoeglich"):
                parts.append("homeoffice")
            lines.append(" | ".join(parts))
        if len(items) < PAGE_SIZE or raw >= total:
            break
    head = f"{len(lines)} jobs shown (from {raw} of {total} raw hits"
    head += "; non-Werkstudent titles dropped" if title_filter else ""
    head += ")" if raw >= total or errors else f"; MORE EXIST: rerun with pages={pages + 3})"
    return "\n".join([head] + lines + errors)


@mcp.tool()
def get_job(refnr: str, max_chars: int = 8000) -> str:
    """Get one Arbeitsagentur job's full text (by refnr from search_jobs, or a jobdetail URL).

    Returns a short header (title, company, place, hours, contract, published, URLs)
    and the description. Postings hosted elsewhere carry an external URL and may have
    no description here. max_chars truncates the total output.
    """
    ref = refnr.strip().rstrip("/").split("/")[-1]
    enc = base64.b64encode(ref.encode()).decode()
    try:
        d = _get(f"/pc/v4/jobdetails/{enc}")
    except SourceError as e:
        tail = "" if e.kind == "not_found" else "; try another source"
        return f"ERROR {e.kind}: job {ref}: {e}{tail}"

    hours = []
    if d.get("arbeitszeitVollzeit"):
        hours.append("Vollzeit")
    if any(d.get(k) for k in ("arbeitszeitTeilzeitVormittag", "arbeitszeitTeilzeitNachmittag",
                              "arbeitszeitTeilzeitAbend", "arbeitszeitTeilzeitFlexibel")):
        hours.append("Teilzeit")
    contract = d.get("vertragsdauer", "")
    if d.get("befristungInMonaten"):
        contract += f" {d['befristungInMonaten']} Monate"
    facts = [_place(d), "/".join(hours), contract.strip().lower(),
             "homeoffice" if d.get("homeofficemoeglich") else "",
             f"published {d.get('datumErsteVeroeffentlichung', '')}"]
    head = [f"{_clean(d.get('stellenangebotsTitel', ''))} — {_clean(d.get('firma', '?'))}",
            " | ".join(x for x in facts if x),
            f"URL: {WEB}{ref}"]
    if d.get("externeUrl"):
        head.append(f"External: {d['externeUrl']}")

    text = (d.get("stellenangebotsBeschreibung") or "").replace(" ", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip() or "(no description here; open External URL)"
    out = "\n".join(head) + "\n\n" + text
    return out if len(out) <= max_chars else out[:max_chars] + "…[truncated]"


if __name__ == "__main__":
    mcp.run()
