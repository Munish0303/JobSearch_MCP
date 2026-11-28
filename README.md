# job-search-mcp

Three small [MCP](https://modelcontextprotocol.io) servers for searching German job boards from Claude Code, Claude Desktop or any other MCP client:

| Server | Source | Login needed | Tools |
|---|---|---|---|
| `stepstone` | [StepStone.de](https://www.stepstone.de) | no | `search_jobs`, `list_filters`, `get_job` |
| `linkedin-jobs` | LinkedIn public job pages | no | `search_jobs`, `get_job` |
| `arbeitsagentur` | [Bundesagentur für Arbeit Jobbörse](https://www.arbeitsagentur.de/jobsuche/) | no | `search_jobs`, `get_job` |

They return compact plain text, not raw HTML or JSON, so a search costs the model a few hundred tokens instead of thousands (see [Token savings](#token-savings-vs-browsing-with-claude-cowork)). Search results come back as one line per job:

```
id | title | company | location | posted date
```

You then call `get_job` only for the ones worth reading.

All three servers use the same region keys (`nrw`, `hessen`, `bayern`, `bw`, `berlin`, …), so one search can run on every board without changes.

## Token savings vs. browsing with Claude Cowork

Without these servers, an agent like Claude Cowork searches job boards by driving a browser: it opens the results page, reads the page text, takes screenshots, and opens each job. All of that goes into the context window. The MCP servers read the same pages and return only the fields you need.

Measured on 2026-11-28 with "Werkstudent Data Science" in NRW (tokens counted with `tiktoken` cl100k as a stand-in for Claude's tokenizer):

| Task | MCP tool output | Browser: visible page text | Browser: raw HTML |
|---|---:|---:|---:|
| StepStone search (25 jobs) | **963** | 8,548 | 458,606 |
| StepStone job detail | **678** | 2,116 | 252,309 |
| LinkedIn search, per job | **~43** (425 for 10) | ~81 (4,869 for 60) | ~1,380 |
| Arbeitsagentur search | **529** (11 relevant of 74 hits) | n/a (JavaScript app) | 35,350 as raw API JSON |
| Arbeitsagentur job detail | **783** | n/a | 1,245 as raw API JSON |

"Visible page text" is roughly what a browser tool's get-page-text call returns, and it's the lower bound for browsing. Screenshots come on top: a 1280×800 screenshot costs about 1,400 tokens.

**A typical session** (search StepStone, then read 5 jobs):

| Approach | Tokens |
|---|---:|
| MCP (`search_jobs` + 5 × `get_job`) | **~4,350** |
| Browser, page text only | ~19,100 (**4.4× more**) |
| Browser, page text + one screenshot per page | ~27,500 (**6.3× more**) |

Two more savings don't show up in the table:

- **Filtering happens before the model sees anything.** `exclude`, `posted_within`, `only_new` and the Arbeitsagentur Werkstudent title filter drop jobs inside the server, so 74 raw hits become 11 lines.
- **Fewer turns.** One `search_jobs` call with `region="nrw,hessen"` replaces several page loads, scrolls and clicks, and each extra turn re-sends the whole conversation.

The numbers change with the day's listings. To measure them yourself, run `python benchmarks/token_benchmark.py . results.json` (needs `pip install tiktoken lxml`).

## Install

Requires Python 3.10+.

```bash
git clone https://github.com/Munish0303/JobSearch_MCP.git
cd JobSearch_MCP
pip install -r requirements.txt
```

## Register with Claude Code

Use absolute paths. On Windows, use the full path to `python.exe` if `python` isn't on PATH.

```bash
claude mcp add stepstone      --scope user -- python /path/to/JobSearch_MCP/servers/stepstone/server.py
claude mcp add linkedin-jobs  --scope user -- python /path/to/JobSearch_MCP/servers/linkedin/server.py
claude mcp add arbeitsagentur --scope user -- python /path/to/JobSearch_MCP/servers/arbeitsagentur/server.py
```

## Register with Claude Desktop (or another client)

Add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "stepstone":      { "command": "python", "args": ["/path/to/JobSearch_MCP/servers/stepstone/server.py"] },
    "linkedin-jobs":  { "command": "python", "args": ["/path/to/JobSearch_MCP/servers/linkedin/server.py"] },
    "arbeitsagentur": { "command": "python", "args": ["/path/to/JobSearch_MCP/servers/arbeitsagentur/server.py"] }
  }
}
```

## Example prompts

- "Find Werkstudent Data Science jobs in NRW posted in the last 3 days on StepStone, LinkedIn and Arbeitsagentur, remove duplicates, and show me the best 10."
- "What filters does StepStone offer for 'python developer' in Hamburg?"
- "Read LinkedIn job 4012345678 and tell me if it needs German."

## Tools

### stepstone

- **`search_jobs`**: `query`, `location` + `radius`, or `region` (state, comma = OR); `contract` (werkstudent, praktikum, festanstellung, befristet, thesis, trainee, ausbildung, zeitarbeit, freelance); `work_policy` (remote, hybrid, onsite); `work_type` (teilzeit, vollzeit); `facets` such as `"discipline=IT; skill=Python|SQL"`; `quick_apply`; `sort` (date, relevance); `posted_within` (`6h`, `3d`, `1w`); `exclude` (title words to drop); `pages` (25 jobs each, max 5); `only_new` (hides jobs returned by earlier `only_new` searches, stored in `seen_jobs.json` next to the server); `snippets`.
- **`list_filters`**: shows the filter values StepStone offers for a search, with job counts.
- **`get_job`**: `job_id` (or URL), `sections` (intro, tasks, profile, benefits), `max_chars`.

### linkedin-jobs

- **`search_jobs`**: `query`, `region` (one search per state) or `location`; `work_type` (onsite, remote, hybrid); `job_type` (full_time, part_time, contract, temporary, internship; default `part_time,internship`, pass `""` for any); `posted_within`; `sort`; `exclude`; `pages` (10 jobs each per state, max 10).
- **`get_job`**: `job_id` (or `/jobs/view/` URL), `max_chars`. Returns only the "About the job" text.

Requests are spaced at least 4 s apart, with one 25 s back-off retry, so a 5-state, 3-page search takes about a minute. If LinkedIn rate-limits, the tool returns a line starting with `ERROR rate_limited` instead of failing.

### arbeitsagentur

- **`search_jobs`**: `query`, `region` (filtered after one nationwide query, so several states cost nothing extra) or `location` + `radius`; `posted_within`; `remote` (home office possible); `title_filter` (default **True**: keeps only Werkstudent / working student / studentische Hilfskraft titles; set False for all jobs); `exclude`; `pages` (100 hits each, max 10).
- **`get_job`**: `refnr` (or jobdetail URL), `max_chars`.

## Caveats

- **These are scrapers of unofficial endpoints.** StepStone's page JSON, LinkedIn's guest job endpoints and the Arbeitsagentur Jobsuche API are all undocumented and change without notice. When one breaks, the error usually names what changed; the server docstrings note what each one depends on.
- Be gentle. They're built for personal job searching, not bulk collection. Check each site's terms of use before relying on them.
- StepStone: the server sends `Accept-Encoding: gzip, deflate` on purpose, because some `httpx` + brotli setups fail to decode its responses.
- LinkedIn: the server deliberately sends no browser User-Agent; a Chrome UA gets a JavaScript challenge page instead of results.
- Arbeitsagentur: search uses API v6 and detail uses v4, because each of the other versions returned 403 when last checked.

## License

MIT
