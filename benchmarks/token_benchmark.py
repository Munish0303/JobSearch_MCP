"""Token benchmark: MCP tool output vs. what a browser agent reads for the same task.

Usage (from the repo root):
    pip install tiktoken lxml
    python benchmarks/token_benchmark.py . results.json

Counts use tiktoken's cl100k_base as a stand-in for Claude's tokenizer, so treat the
absolute numbers as approximate; the ratios are the point. Results depend on live
listings and change from day to day.
"""
import base64, importlib.util, json, re, sys, time
import httpx, tiktoken
from bs4 import BeautifulSoup

ROOT = sys.argv[1]
enc = tiktoken.get_encoding("cl100k_base")
tok = lambda s: len(enc.encode(s))

def load(name):
    spec = importlib.util.spec_from_file_location(name, f"{ROOT}/servers/{name}/server.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m

def visible(html):
    soup = BeautifulSoup(html, "lxml")
    for t in soup(["script", "style", "noscript", "svg", "template"]):
        t.decompose()
    return re.sub(r"\n\s*\n+", "\n", soup.get_text("\n")).strip()

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
      "Accept-Language": "de-DE,de;q=0.9", "Accept-Encoding": "gzip, deflate"}
web = httpx.Client(headers=UA, timeout=30, follow_redirects=True)
rows = []

def row(board, task, mcp_out, html=None, alt=None, alt_label=None):
    r = {"board": board, "task": task, "mcp": tok(mcp_out)}
    if html is not None:
        r["raw_html"] = tok(html); r["page_text"] = tok(visible(html))
    if alt is not None:
        r[alt_label] = tok(alt)
    rows.append(r); print(json.dumps(r), flush=True)

# ---- StepStone
ss = load("stepstone")
out = ss.search_jobs(query="werkstudent data science", region="nrw")
row("stepstone", "search (25 jobs)", out,
    web.get("https://www.stepstone.de" + ss._path("werkstudent data science", ""), params=[("fre", i) for i in ss._lookup("nrw", ss.REGIONS, "region")]).text)
jid = re.search(r"^\s*(\d{6,})\s*\|", out, re.M).group(1)
out = ss.get_job(jid)
row("stepstone", "get_job", out, web.get(f"https://www.stepstone.de/stellenangebote--x--{jid}-inline.html").text)

# ---- LinkedIn
li = load("linkedin")
out = li.search_jobs(query="Werkstudent Data Science", region="nrw", pages=1)
time.sleep(5)
html = httpx.get("https://www.linkedin.com/jobs/search", params={"keywords": "Werkstudent Data Science", "location": "Nordrhein-Westfalen, Germany", "f_JT": "P,I"},
                 headers={"Accept-Language": "de-DE"}, follow_redirects=True, timeout=30).text
row("linkedin", f"search ({len([l for l in out.splitlines() if '|' in l])} jobs; page shows {html.count('base-search-card__title')})", out, html)
lid = re.search(r"^\s*(\d{8,})\s*\|", out, re.M).group(1)
time.sleep(5)
# The public /jobs/view/ page sends logged-out visitors to a sign-in wall, so there is
# no fair browser baseline for a LinkedIn job page; only the MCP side is recorded.
row("linkedin", "get_job", li.get_job(lid))

# ---- Arbeitsagentur (website is a JS app: compare against the raw API JSON instead)
aa = load("arbeitsagentur")
out = aa.search_jobs(query="Werkstudent Data Science", region="nrw", pages=1)
raw = aa._get("/pc/v6/jobs", {"was": "Werkstudent Data Science", "size": 100, "page": 1})
row("arbeitsagentur", "search (100 hits)", out, alt=json.dumps(raw, ensure_ascii=False), alt_label="raw_json")
refnr = re.search(r"^\s*(\S+-S)\s*\|", out, re.M) or re.search(r"^\s*([\w-]{10,})\s*\|", out, re.M)
refnr = refnr.group(1)
out = aa.get_job(refnr)
raw = aa._get(f"/pc/v4/jobdetails/{base64.b64encode(refnr.encode()).decode()}")
row("arbeitsagentur", "get_job", out, alt=json.dumps(raw, ensure_ascii=False), alt_label="raw_json")

json.dump(rows, open(sys.argv[2], "w"), indent=1)
