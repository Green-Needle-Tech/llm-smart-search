# LLM Smart Search

Multi-engine web search for AI agents and RAG pipelines — **Firecrawl + Exa + Brave + arXiv in parallel, fused via Reciprocal Rank Fusion (RRF), scored, and ranked**.

One Python script. Zero pip dependencies (stdlib only, Python 3.8+). Built to run inside [Hermes Agent](https://hermes-agent.nousresearch.com) sessions, cron jobs, or any pipeline where a single search engine misses too much.

## Why

Any single search engine has blind spots — niche sources, deep-web pages, semantically-related-but-different phrasing, and (for most web engines) academic papers. This tool fans one query out to up to four engines simultaneously, then cross-confirms results: a URL returned by multiple engines is almost always the authoritative source.

```mermaid
flowchart LR
    Q[Query] --> G{"Research-ish?<br/>(research, paper, survey,<br/>arxiv, sota, benchmark…)"}
    G -- "yes / --arxiv" --> AX["arXiv<br/>(free Atom API, no key)"]
    G -- no --> P
    subgraph P ["ThreadPoolExecutor (retry ×2, key-guard)"]
        FC["Firecrawl v2<br/>(self-hosted or cloud)"]
        EX["Exa<br/>(mode: instant/fast/auto/deep*)"]
        BR["Brave<br/>(independent index, page_age dates)"]
        AX2["arXiv<br/>(optional 4th engine)"]
    end
    Q --> FC
    Q --> EX
    Q --> BR
    AX -.-> AX2
    FC --> DD["Dedupe<br/>URL normalization + docs-alias collapsing"]
    EX --> DD
    BR --> DD
    AX2 --> DD
    DD --> RRF["RRF Score<br/>Σ 1/(60+rank) × 100<br/>+ domain + recency"]
    RRF --> RK[Rank]
    RK --> OUT["Output (text / --json)"]
    RK -. "research query? (wiki trigger)" .-> WK[("L3 LLM Wiki<br/>queries/ archive")]
    WK -. "pointer retain (wiki-ref)" .-> HS[("L2 Hindsight<br/>semantic & temporal index")]
```

**v3.0.0 highlights** (aligned with latest Firecrawl / Exa / Brave API docs, 2026-09)

- **Firecrawl v2 API** — migrated to `POST /v2/search` (v1 deprecated in cloud docs). v2 groups results by source type (`data.web` / `data.news`); web + news results are merged, and v1 list-style payloads from older self-hosted instances still parse. Optional `FIRECRAWL_SOURCES` env (e.g. `web,news`) maps to the v2 `sources` param.
- **Exa search modes** — `type` is now a mode selector (`instant` / `fast` / `auto` / `deep-lite` / `deep` / `deep-reasoning`, default `auto`). Configurable via `EXA_SEARCH_TYPE`; optional `EXA_CATEGORY` (publication/news/company/…) and `EXA_USER_LOCATION` (2-letter ISO country).
- **Brave extra snippets** — `extra_snippets=true` pulls up to 5 additional excerpts per result, merged into the snippet for better dedup and scoring. Optional `BRAVE_FRESHNESS` (pd/pw/pm/py or custom date range), `BRAVE_COUNTRY`, `BRAVE_SEARCH_LANG`.
- **arXiv 2026 compliance** — descriptive User-Agent with contact URL (arXiv's 2026 API policy); HTTP 406 from arXiv's edge burst-quota is surfaced as a clear throttling message instead of a hard error (retrying inside the window prolongs it).
- **L2 Hindsight Pointer Retention** — research queries archived to the L3 LLM Wiki automatically retain an episode pointer in L2 Hindsight memory (`bank: main`, tags: `wiki-ref`, `research`, `web-search`).
- **RRF scoring** — Reciprocal Rank Fusion (k=60, Cormack et al. 2009), the same fusion method shipped by Elasticsearch, OpenSearch, and MongoDB for hybrid search.
- **Engine registry** — engines live in an `ENGINES` list; adding a new one is a one-liner.
- **Reliability** — clear "key not set" errors instead of raw `KeyError`; stderr warning when fewer than 2 engines return results; friendly usage error (exit code 2) on invalid `MAX_RESULTS`.

## Quick Start

```bash
# Basic usage (text output)
python3 scripts/search.py "query" [max_results]

# Machine-readable output for pipelines / cron jobs
python3 scripts/search.py "query" 10 --json

# Force / disable the arXiv engine
python3 scripts/search.py "kubernetes autoscaling" 5 --arxiv
python3 scripts/search.py "llm routing survey" 5 --no-arxiv
```

### arXiv engine (research papers)

Queries that look research-oriented — containing *research*, *paper*, *survey*, *arxiv*, *literature*, *state of the art*, *sota*, or *benchmark* — automatically add **arXiv** as a fourth engine. Free, no API key. Override with `--arxiv` / `--no-arxiv`, or set `ARXIV_ALWAYS=1` to always include it.

```bash
python3 scripts/search.py "retrieval augmented generation survey" 10   # arXiv auto-included
python3 scripts/search.py "best pizza in rome" 5                       # arXiv excluded
```

## Research Archiving & Memory Architecture (L3 LLM Wiki + L2 Hindsight)

Queries containing **"research"** or **"deep research"** (case-insensitive, word-boundary matched) are automatically archived to a [Karpathy-style LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) (L3) and indexed via pointer in **Hindsight Memory** (L2) — normal searches are never archived.

- **L3 LLM Wiki Location:** `WIKI_PATH` env var (default `~/wiki`)
- **What's written to L3:** a page under `queries/` with YAML frontmatter (title, dates, type, tags, source URLs) and all ranked results with scores/engine agreement; plus an `index.md` entry and a `log.md` append
- **L2 Hindsight Pointer:** an episode memory is retained via Hindsight API (`HINDSIGHT_API_URL`, default `http://localhost:8888`, `bank: main`, tags: `wiki-ref`, `research`, `web-search`) storing the query, wiki relative path, and top source URLs. This allows semantic and temporal queries over historical research without bloating memory with full documents.
- **No clobbering:** repeat runs of the same query create `slug-2.md`, `slug-3.md`, …
- **Best-effort:** wiki write and Hindsight retain failures print a warning to stderr and never break search output
- **JSON mode:** adds an `archived_to_wiki` field (file path or `null`)
- **Overrides:** `--wiki` forces archiving, `--no-wiki` disables it; `HINDSIGHT_AUTO_RETAIN=0` disables Hindsight pointer retention.

```bash
# Archived (contains "research")
python3 scripts/search.py "deep research on LLM routing strategies" 10

# NOT archived (normal query)
python3 scripts/search.py "best pizza in rome" 5

# Force / disable
python3 scripts/search.py "LLM routing" 5 --wiki
python3 scripts/search.py "research notes query" 5 --no-wiki
```

### API keys

Set these in your environment or `~/.hermes/.env` (the script's built-in env loader reads it automatically, with a `/root/.hermes/.env` fallback for sandboxed shells):

| Variable | Notes |
|---|---|
| `FIRECRAWL_API_KEY` | Firecrawl key |
| `FIRECRAWL_API_URL` | Optional — defaults to `https://api.firecrawl.dev`; point at a self-hosted instance if you have one |
| `FIRECRAWL_SOURCES` | Optional — comma-separated v2 source types (e.g. `web,news`); `limit` applies per source |
| `EXA_API_KEY` | api.exa.ai |
| `EXA_SEARCH_TYPE` | Optional — search mode: `instant` / `fast` / `auto` (default) / `deep-lite` / `deep` / `deep-reasoning` |
| `EXA_CATEGORY` | Optional — data category focus: `publication` / `news` / `company` / `people` / … |
| `EXA_USER_LOCATION` | Optional — 2-letter ISO country code (e.g. `US`) |
| `BRAVE_SEARCH_API_KEY` | api.search.brave.com (X-Subscription-Token) |
| `BRAVE_FRESHNESS` | Optional — `pd` (24h) / `pw` (7d) / `pm` (31d) / `py` (1y) or `YYYY-MM-DDtoYYYY-MM-DD` |
| `BRAVE_COUNTRY` / `BRAVE_SEARCH_LANG` | Optional — 2-letter country code / language code (default `us` / `en`) |
| `ARXIV_ALWAYS` | Optional — set to `1` to always include the arXiv engine (no key needed) |

Engines whose key is missing are skipped with a clear error message in `errors` instead of crashing.

## Scoring Model (Reciprocal Rank Fusion)

Results are fused with **RRF** (Cormack et al., 2009) — the same method shipped by Elasticsearch, OpenSearch, and MongoDB for hybrid search:

```
score = Σ_engines 1/(60 + rank) × 100   + small domain-quality & recency bonuses
```

| Signal | Weight | Notes |
|---|---|---|
| **RRF** | dominant | Tuning-free; uses each engine's full rank list |
| **Domain quality** | ±0.1–0.4 | Authoritative domains (arxiv, github, docs.\*) vs medium vs low-signal |
| **Recency** | +0.10 / +0.05 | < 90 days / < 1 year |
| **Snippet length** | tie-break | Longer snippet wins during merge |

**Score guide (RRF):** rank 1 in a single engine ≈ 1.6 · two engines agreeing ≈ 3+ · top of all engines ≈ 5+. Relative order matters, not the absolute number. (Pre-v2.2 scores of 30+/20–29/12–19 used hand-tuned engine-agreement weights.)

## Deduplication

URLs are normalized (`http` ≡ `https`, lowercase host with `www.` and default ports stripped, trailing slash and fragments removed, tracking query params stripped while identity params like `?v=` and `?id=` are preserved), plus **docs-alias & arXiv collapsing**:

- `/docs/18/…` ≡ `/docs/18/2/…` ≡ `/docs/current/…` ≡ `/docs/latest/…` → merged as one result
- `arxiv.org/abs/2301.12345v2` ≡ `arxiv.org/pdf/2301.12345.pdf` ≡ `arxiv.org/html/2301.12345v1` → merged for cross-engine confirmation
- Conservative: version segments only collapse after docs-style segments (`docs`, `api`, `reference`, `guide`, `wiki`, `learn`)
- Content-bearing versions stay separate: `/blog/pg-18-tuning` ≠ `/blog/pg-19-tuning`

## JSON Output Schema

```json
{
  "query": "machine learning",
  "engines": ["firecrawl", "exa", "brave"],
  "raw": 6,
  "deduped": 4,
  "errors": [],
  "archived_to_wiki": null,
  "results": [
    {
      "url": "https://en.wikipedia.org/wiki/Machine_learning",
      "title": "Machine learning - Wikipedia",
      "snippet": "...",
      "engine": "brave",
      "rank": 0,
      "date": "2026-08-17T05:38:37",
      "engines": ["brave", "exa", "firecrawl"],
      "engine_ranks": {
        "brave": 0,
        "exa": 0,
        "firecrawl": 1
      },
      "best_rank": 0,
      "score": 5.192
    }
  ]
}
```

`engine_ranks` records each engine's own ranking of the result — the input to RRF.

## Exit Codes

| Code | Meaning |
|---|---|
| 0 | Search completed (engines may still be listed in `errors`) or `--help` shown |
| 2 | Usage error — empty query, unknown flag, or `MAX_RESULTS` not an integer in 1–50 |

## Testing

Zero external dependencies — run the stdlib `unittest` suite directly:

```bash
python3 -m unittest discover -s tests -v
```

## Documentation

- [`docs/MULTI_ENGINE_SEARCH_v2.md`](docs/MULTI_ENGINE_SEARCH_v2.md) — full skill documentation (architecture, scoring, dedup rules, A/B test results)
- [`docs/MULTI_ENGINE_SEARCH_v2_INSTALL.md`](docs/MULTI_ENGINE_SEARCH_v2_INSTALL.md) — single-file installable package (docs + complete source)
- [Release v3.0.0](https://github.com/Green-Needle-Tech/llm-smart-search/releases/tag/v3.0.0) — Firecrawl v2 / Exa modes / Brave extra snippets changelog

## Install as a Hermes Agent skill

1. `mkdir -p ~/.hermes/skills/research/llm-smart-search/scripts`
2. Copy `scripts/search.py` into it
3. Add the 3 API keys to `~/.hermes/.env` (arXiv needs none)
4. Verify: `python3 scripts/search.py "test query" 5`

## Changelog

- **v3.1.0** — Code audit & optimization: importable `main()` architecture + stdlib unit test suite; fixed `_with_retry()` so non-transient errors (missing API keys, 4xx, arXiv 406) fail immediately and `Retry-After` is respected; fixed `IndexError` in multi-segment docs URL collapsing; improved URL normalization (`http`/`https`, `www.`, arXiv `/abs/`/`/pdf/`/`/html/` aliases, identity query params); O(1) suffix domain-quality lookup; UTC-consistent ISO & relative-age recency parsing; ElementTree XML parsing for arXiv; HTML cleanup for Brave; `EXA_SEARCH_TYPE` validation; deterministic tie-breaking; atomic wiki archive writes & Markdown escaping; non-crashing `load_env()` preserving process env overrides.
- **v3.0.0** (2026-09-27) — Firecrawl v2 API migration (`/v2/search`, source-type grouping, `FIRECRAWL_SOURCES`); Exa search-mode selector (`EXA_SEARCH_TYPE`, `EXA_CATEGORY`, `EXA_USER_LOCATION`); Brave extra snippets + `BRAVE_FRESHNESS`/`BRAVE_COUNTRY`/`BRAVE_SEARCH_LANG`; arXiv 2026 UA compliance + 406 throttling surfaced clearly.
- **v2.4.0** (2026-08-27) — L2 Hindsight pointer retention for L3 LLM Wiki research query archives (stores `wiki-ref` episode in Hindsight memory for semantic/temporal discovery).
- **v2.3.0** (2026-08-27) — Brave Search replaces Tavily as engine #3 (independent index, X-Subscription-Token auth, page_age dates); synthesized-answer feature removed from JSON output.
- **v2.2.0** — arXiv engine (4th, auto-enabled for research queries), RRF scoring, engine key-guard.
- **v2.1.0** — LLM Wiki auto-archiving for research queries.
- **v2.0.0** — retries per engine, domain-quality scoring, --json mode.

## License

MIT
