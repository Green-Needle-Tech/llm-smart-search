#!/usr/bin/env python3
"""Multi-engine web search: Firecrawl + Exa + Brave + arXiv in parallel. v3.1.0

Usage:
  python3 search.py "query" [max_results] [--json] [--wiki|--no-wiki] [--arxiv|--no-arxiv]

Research archiving & Memory Architecture:
  Queries containing "research" or "deep research" (case-insensitive) are
  automatically archived to the LLM Wiki (Karpathy-style, L3) under WIKI_PATH
  (default ~/wiki) in wiki/queries/ — with source header, wiki/index.md entry,
  and wiki/log.md append. Additionally, a relevant pointer is retained in
  Hindsight (L2) tagged 'wiki-ref' for fast semantic and temporal retrieval.
  Normal searches are NOT archived. Override with
  --no-wiki (never archive) or --wiki (always archive).

v3.1.0 improvements over v3.0:
  - Importable architecture: wrapped CLI execution in main() so functions can
    be imported and unit-tested without triggering env loading or live calls.
  - Retry correctness: _with_retry() only retries transient network/429/5xx
    errors (never missing API keys, 4xx auth errors, or arXiv HTTP 406
    throttling), and respects Retry-After headers.
  - Dedup & URL normalization: fixed IndexError when collapsing multi-segment
    docs versions (/docs/18/2/), normalized http/https/www/default ports,
    collapsed arXiv /abs/ and /pdf/ version aliases, preserved identity query
    params (?v=, ?id=), deduplicated per-engine lists, and retained min rank
    per engine.
  - Scoring & parsing: O(1) domain-quality suffix lookup, UTC-consistent ISO
    and relative-age recency parsing ("2 days ago", "3 months ago"),
    deterministic tie-breaking, ElementTree XML parsing for arXiv, HTML
    cleanup for Brave snippets, and EXA_SEARCH_TYPE validation.
  - Env & CLI: load_env() no longer crashes if ~/.hermes/.env is absent (when
    keys are already in os.environ) and preserves caller env overrides;
    CLI supports --help, rejects unknown flags, and prints usage errors to stderr.
  - Archiving: atomic exclusive file creation (no clobber race), accurate
    active engine list in archive header, sanitized Markdown cells/blockquotes,
    and case-insensitive HINDSIGHT_AUTO_RETAIN opt-out.

v3.0.0 improvements over v2.4 (aligned with latest API docs, 2026-09):
  - Firecrawl: migrated to /v2/search (v1 deprecated in cloud docs). v2 groups
    results by source type (data.web / data.news / data.images); v1 list-style
    payloads still parsed as fallback for older self-hosted instances. Optional
    FIRECRAWL_SOURCES env (e.g. "web,news") maps to the v2 `sources` param.
  - Exa: `type` is now a search-mode selector (instant/fast/auto/deep-lite/
    deep/deep-reasoning; default auto). Configurable via EXA_SEARCH_TYPE env.
    Optional EXA_CATEGORY (publication/news/company/...) and EXA_USER_LOCATION
    (2-letter ISO country) env vars.
  - Brave: extra_snippets=true (up to 5 additional excerpts per result, merged
    into the snippet for better dedup/scoring). Optional BRAVE_FRESHNESS env
    (pd/pw/pm/py or custom date range) and BRAVE_COUNTRY/BRAVE_SEARCH_LANG.
v2.4.0 improvements over v2.3:
  - L2 Hindsight pointer retention: when research queries are archived to L3 LLM Wiki,
    a pointer episode is automatically retained in Hindsight memory (bank: main,
    tags: wiki-ref, research, web-search) containing the query, wiki relative path,
    key domains, and top sources.
  - Configurable via HINDSIGHT_API_URL, HINDSIGHT_BANK_ID, HINDSIGHT_API_KEY, and
    HINDSIGHT_AUTO_RETAIN env vars. Best-effort and non-blocking.
v2.2.0 improvements over v2.1:
  - arXiv engine (4th): research papers via export.arxiv.org API, auto-enabled for
    research-y queries or --arxiv; keyword queries of <=4 words also get arXiv
  - RRF (Reciprocal Rank Fusion) scoring: score = sum(1/(60+rank)) per engine,
    then domain-quality and recency adjustments. Replaces hand-tuned weights.
  - Engine key-guard: engines without API keys are skipped with a clear error
    message instead of dying with KeyError
  - Engine registry: ENGINES dict makes adding engines a 10-line change

v2.0.0 improvements over v1:
  - Exa: uses neural/keyword auto mode + returns published dates
  - Firecrawl: passes lang filter, tolerates both list and {web:[]} payloads
  - Better scoring: engine agreement + domain quality + recency bonus + position decay
  - Domain-quality scoring (authoritative domains score higher)
  - --json output mode for downstream pipelines
  - Robust retries per engine (one transient failure no longer kills an engine)

Env loader is BUILT IN — reads ~/.hermes/.env automatically when present.
"""
from __future__ import annotations

import datetime
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

__version__ = "3.1.0"

USER_AGENT = f"llm-smart-search/{__version__} (github.com/Green-Needle-Tech/llm-smart-search)"
USAGE = "usage: search.py QUERY [MAX_RESULTS] [--json] [--no-wiki] [--wiki] [--arxiv] [--no-arxiv]"

# --- Precompiled regexes ---
_RESEARCH_QUERY_RE = re.compile(r"\b(deep\s+)?research(es|ing)?\b", re.I)
_RESEARCHY_RE = re.compile(
    r"\b(research(es|ing)?|deep research|paper|papers|survey|arxiv|"
    r"literature|state[- ]of[- ]the[- ]art|sota|benchmark)\b",
    re.I,
)
_INLINE_COMMENT_RE = re.compile(r"\s+#")
_QUOTED_VALUE_RE = re.compile(r'^([\'"])(.*)\1(?:\s+#.*)?$')
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9\s-]")
_SLUG_DASH_RE = re.compile(r"[\s_-]+")
_VERSION_RE = re.compile(
    r"^(v?\d+([._-]\d+)*|current|latest|stable|master|main|next|old|new)$", re.I
)
_ARXIV_PATH_RE = re.compile(
    r"^/(?:abs|pdf|html)/(\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z-]+)?/\d{7})(?:v\d+)?(?:\.pdf)?/?$",
    re.I,
)
_ISO_FRAC_RE = re.compile(r"(\.\d+)")
_ISO_YEAR_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_RELATIVE_AGE_RE = re.compile(
    r"^\s*(?:about\s+)?(\d+|a|an)\s+(second|minute|hour|day|week|month|year)s?\s+ago\s*$",
    re.I,
)
_QUERIES_SECTION_RE = re.compile(r"^## queries[ \t]*$", re.M)
_NEXT_SECTION_RE = re.compile(r"\n## ")

# --- Constants ---
_SEARCH_KEY_PREFIXES = ("EXA_API_KEY=", "BRAVE_SEARCH_API_KEY=", "FIRECRAWL_API_KEY=")
_RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
_MAX_RETRY_AFTER = 10.0
_DEFAULT_TIMEOUT = 30.0
_HINDSIGHT_DEFAULT_TIMEOUT = 5.0

# Version-like path segments treated as aliases when they follow a docs-style segment
_DOCS_SEGMENTS = frozenset({
    "docs", "doc", "documentation", "api", "reference",
    "guide", "handbook", "manual", "wiki", "learn",
})
# Identity-bearing query parameters preserved during URL normalization
_IDENTITY_QUERY_PARAMS = frozenset({
    "v", "id", "item", "article", "p", "page", "q", "doc", "tab",
})
_RELATIVE_UNIT_DAYS = {
    "second": 1.0 / 86400.0,
    "minute": 1.0 / 1440.0,
    "hour": 1.0 / 24.0,
    "day": 1.0,
    "week": 7.0,
    "month": 30.0,
    "year": 365.0,
}

# --- Domain quality tiers (higher = more authoritative) ---
HIGH_QUALITY_DOMAINS = {
    "arxiv.org", "nature.com", "science.org", "ieee.org", "acm.org", "nih.gov",
    "who.int", "un.org", "gov.uk", "europa.eu", "worldbank.org", "imf.org",
    "oecd.org", "nytimes.com", "reuters.com", "bloomberg.com", "ft.com",
    "wsj.com", "economist.com", "theverge.com", "arstechnica.com", "github.com",
    "stackoverflow.com", "docs.python.org", "developer.mozilla.org",
    "microsoft.com", "google.com", "amazon.com", "aws.amazon.com",
    "openai.com", "anthropic.com", "huggingface.co", "pytorch.org",
}
MEDIUM_QUALITY_DOMAINS = {
    "medium.com", "substack.com", "wikipedia.org", "bbc.com", "cnn.com",
    "techcrunch.com", "wired.com", "zdnet.com", "infoworld.com",
    "venturebeat.com", "engadget.com", "tomshardware.com", "pcgamer.com",
}
LOW_QUALITY_DOMAINS = {
    "pinterest.com", "quora.com", "answers.yahoo.com", "facebook.com",
    "instagram.com", "tiktok.com",
}

# Precomputed O(1) lookup table (HIGH > MEDIUM > LOW if any overlap ever occurs)
_DOMAIN_SCORES: Dict[str, int] = {}
for _d in LOW_QUALITY_DOMAINS:
    _DOMAIN_SCORES[_d] = -3
for _d in MEDIUM_QUALITY_DOMAINS:
    _DOMAIN_SCORES[_d] = 2
for _d in HIGH_QUALITY_DOMAINS:
    _DOMAIN_SCORES[_d] = 4

# Exa supported search modes
EXA_SEARCH_TYPES = frozenset({"instant", "fast", "auto", "deep-lite", "deep", "deep-reasoning"})

# Reciprocal Rank Fusion parameter (Cormack et al. 2009)
RRF_K = 60


# --- Built-in env loader (robust: quotes, 'export ' prefix, inline comments) ---
def _parse_env_line(raw_line: str) -> Optional[Tuple[str, str]]:
    """Parse a single .env line into (key, value), or None if blank/comment."""
    line = raw_line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    if line.startswith("export "):
        line = line[7:].lstrip()
    k, v = line.split("=", 1)
    key = k.strip()
    if not key:
        return None
    val = v.strip()
    m = _QUOTED_VALUE_RE.match(val)
    val = m.group(2) if m else _INLINE_COMMENT_RE.split(val, maxsplit=1)[0].strip()
    return key, val


def load_env(override: bool = False) -> Optional[str]:
    """Load key=value pairs from ~/.hermes/.env (or fallback) into os.environ.

    Existing environment variables take precedence unless override=True.
    Returns the loaded file path, or None if no .env file was found (keys may
    already be provided via process environment).
    """
    candidates: List[str] = []
    explicit = os.environ.get("HERMES_ENV_FILE", "").strip()
    if explicit:
        candidates.append(os.path.expanduser(explicit))
    candidates.extend([
        os.path.expanduser("~/.hermes/.env"),
        "/root/.hermes/.env",  # fallback: sandboxed shells may override HOME
    ])
    existing = [p for p in candidates if os.path.isfile(p)]
    if not existing:
        return None

    # Prefer a file that actually defines search-engine keys (a sandboxed HOME
    # may hold a stub .env with only model keys).
    def has_search_keys(path: str) -> bool:
        try:
            with open(path, encoding="utf-8") as f:
                for raw in f:
                    stripped = raw.lstrip()
                    if stripped.startswith("export "):
                        stripped = stripped[7:].lstrip()
                    if stripped.startswith(_SEARCH_KEY_PREFIXES):
                        return True
        except OSError:
            return False
        return False

    env_path = next((p for p in existing if has_search_keys(p)), existing[0])
    try:
        with open(env_path, encoding="utf-8") as f:
            for raw_line in f:
                parsed = _parse_env_line(raw_line)
                if parsed is None:
                    continue
                key, val = parsed
                if override or key not in os.environ:
                    os.environ[key] = val
    except OSError:
        return None
    return env_path


# --- Query classification & text helpers ---
def is_research_query(q: str) -> bool:
    return bool(_RESEARCH_QUERY_RE.search(q))


def _looks_researchy(q: str) -> bool:
    """Research-flavored query: research/deep research, paper, survey, arxiv,
    'state of the art', benchmarks, etc."""
    return bool(_RESEARCHY_RE.search(q))


def _clean_text(text: Optional[str], strip_html: bool = False) -> str:
    """Normalize whitespace and optionally strip HTML tags/entities."""
    if not text:
        return ""
    s = str(text)
    if strip_html:
        s = _HTML_TAG_RE.sub("", s)
        s = html.unescape(s)
    return " ".join(s.split())


def _get_timeout(env_var: str, default: float) -> float:
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


# --- Domain quality ---
def domain_quality(url: str) -> int:
    """Return domain authority score (+4 high, +2 medium, -3 low, 0 neutral)."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return 0
    if not host:
        return 0
    if host.startswith("www."):
        host = host[4:]
    # Walk domain suffixes from most-specific to root (O(labels) hash lookups)
    candidate = host
    while candidate:
        score = _DOMAIN_SCORES.get(candidate)
        if score is not None:
            return score
        dot = candidate.find(".")
        if dot == -1:
            break
        candidate = candidate[dot + 1:]
    return 0


# --- HTTP & retry helpers ---
def _http_request(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
) -> bytes:
    """Perform an HTTP request with gzip support and return raw response bytes."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("User-Agent", USER_AGENT)
    req.add_header("Accept-Encoding", "gzip")
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    effective_timeout = timeout if timeout is not None else _get_timeout("SEARCH_TIMEOUT", _DEFAULT_TIMEOUT)
    with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
        raw = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower()
        if encoding == "gzip":
            raw = gzip.decompress(raw)
        return raw


def _post(
    url: str,
    payload: Dict[str, Any],
    headers: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
) -> Any:
    raw = _http_request(url, method="POST", payload=payload, headers=headers, timeout=timeout)
    return json.loads(raw)


def _retry_delay(err: Exception, attempt: int, backoff: float) -> float:
    """Compute retry sleep duration, honoring numeric Retry-After when present."""
    if isinstance(err, urllib.error.HTTPError) and err.headers:
        retry_after = err.headers.get("Retry-After")
        if retry_after:
            try:
                secs = float(retry_after.strip())
                if secs > 0:
                    return min(secs, _MAX_RETRY_AFTER)
            except ValueError:
                pass
    return backoff * (attempt + 1)


def _with_retry(fn: Callable[[], Any], retries: int = 2, backoff: float = 1.5) -> Any:
    """Retry a search fn on transient failures only (408/429/5xx/network/timeouts).

    Non-transient errors (missing API keys, 4xx auth/validation errors, arXiv
    HTTP 406 throttling, parse errors) fail immediately without sleeping.
    """
    for attempt in range(retries + 1):
        try:
            return fn()
        except urllib.error.HTTPError as e:
            if e.code in _RETRYABLE_HTTP_CODES and attempt < retries:
                time.sleep(_retry_delay(e, attempt, backoff))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            if attempt < retries:
                time.sleep(_retry_delay(e, attempt, backoff))
                continue
            raise
    raise RuntimeError("retry loop exhausted unexpectedly")  # pragma: no cover


def _format_error(exc: Exception) -> str:
    """Format an engine exception concisely, including short HTTP error detail."""
    if isinstance(exc, urllib.error.HTTPError):
        detail = ""
        try:
            body = exc.read(300).decode("utf-8", "replace").strip()
            if body:
                # Extract JSON error message if available
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict):
                        msg = parsed.get("error") or parsed.get("message") or parsed.get("detail")
                        if isinstance(msg, dict):
                            msg = msg.get("message") or str(msg)
                        if msg:
                            detail = _clean_text(str(msg))[:160]
                except (ValueError, TypeError):
                    if not body.lstrip().startswith("<"):
                        detail = _clean_text(body)[:160]
        except Exception:
            pass
        base = f"HTTP {exc.code} {exc.reason}".strip()
        return f"{base} ({detail})" if detail else base
    return str(exc)


def _raise_arxiv_406(e: Exception) -> None:
    """arXiv's edge returns 406 (empty body, no Retry-After) as an IP-level
    burst quota — affects ALL clients on the host for minutes at a time
    (known issue since 2026-09; see blazickjp/arxiv-mcp-server#277). Retrying
    inside the window keeps it open, so we surface a clear message instead."""
    raise RuntimeError(
        "arXiv throttling (HTTP 406): IP-level burst quota at arXiv's edge; "
        "retry in a few minutes — results from other engines are unaffected"
    ) from e


# --- Engine 1: Firecrawl v2 (self-hosted or cloud) ---
def search_firecrawl(q: str, limit: int) -> List[Dict[str, Any]]:
    """POST /v2/search — results grouped by source type under data.web/news/images.

    v1 list-style payloads (older self-hosted) are still handled as fallback.
    FIRECRAWL_SOURCES env (comma-separated, e.g. "web,news") maps to the v2
    `sources` param; limit applies per source type.
    """
    fc_url = os.environ.get("FIRECRAWL_API_URL", "https://api.firecrawl.dev").rstrip("/")
    fc_key = os.environ.get("FIRECRAWL_API_KEY", "").strip()
    fc_host = (urllib.parse.urlparse(fc_url).hostname or "").lower()
    if not fc_key and fc_host == "api.firecrawl.dev":
        raise RuntimeError(
            "FIRECRAWL_API_KEY not set (add it to ~/.hermes/.env, or set FIRECRAWL_API_URL for self-hosted)"
        )

    headers = {"Authorization": f"Bearer {fc_key}"} if fc_key else {}
    payload: Dict[str, Any] = {"query": q, "limit": limit}
    sources = [s.strip() for s in os.environ.get("FIRECRAWL_SOURCES", "").split(",") if s.strip()]
    if sources:
        payload["sources"] = sources

    def run() -> List[Dict[str, Any]]:
        resp = _post(f"{fc_url}/v2/search", payload, headers)
        data = resp.get("data", []) if isinstance(resp, dict) else []
        source_lists: List[List[Any]] = []
        if isinstance(data, dict):
            web = data.get("web")
            if isinstance(web, list) and web:
                source_lists.append(web)
            news = data.get("news")
            if isinstance(news, list) and news:
                source_lists.append(news)
        elif isinstance(data, list):  # v1 fallback
            source_lists.append(data)

        results: List[Dict[str, Any]] = []
        for items in source_lists:
            for i, r in enumerate(items):
                if not isinstance(r, dict):
                    continue
                url = (r.get("url") or "").strip()
                if not url:
                    continue
                desc = _clean_text(r.get("description") or r.get("snippet") or "")
                # news results carry "date" ("3 months ago"); web carry no date
                date = str(r.get("date") or r.get("publishedDate") or "").strip()
                title = _clean_text(r.get("title") or "") or url
                results.append({
                    "url": url,
                    "title": title,
                    "snippet": desc[:300],
                    "engine": "firecrawl",
                    "rank": i,
                    "date": date,
                })
        return results

    return _with_retry(run)


# --- Engine 2: Exa (search modes: instant/fast/auto/deep-lite/deep/deep-reasoning) ---
def search_exa(q: str, limit: int) -> List[Dict[str, Any]]:
    api_key = os.environ.get("EXA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("EXA_API_KEY not set (add it to ~/.hermes/.env)")

    search_type = os.environ.get("EXA_SEARCH_TYPE", "auto").strip().lower() or "auto"
    if search_type not in EXA_SEARCH_TYPES:
        print(
            f"warning: invalid EXA_SEARCH_TYPE={search_type!r} "
            f"(valid: {', '.join(sorted(EXA_SEARCH_TYPES))}); falling back to 'auto'",
            file=sys.stderr,
        )
        search_type = "auto"

    payload: Dict[str, Any] = {
        "query": q,
        "numResults": limit,
        "type": search_type,
        "contents": {"highlights": True},
    }
    category = os.environ.get("EXA_CATEGORY", "").strip()
    if category:
        payload["category"] = category
    user_location = os.environ.get("EXA_USER_LOCATION", "").strip()
    if user_location:
        payload["userLocation"] = user_location

    def run() -> List[Dict[str, Any]]:
        resp = _post("https://api.exa.ai/search", payload, {"x-api-key": api_key})
        raw_results = resp.get("results", []) if isinstance(resp, dict) else []
        results: List[Dict[str, Any]] = []
        for i, r in enumerate(raw_results):
            if not isinstance(r, dict):
                continue
            url = (r.get("url") or "").strip()
            if not url:
                continue
            highlights = [
                _clean_text(h) for h in (r.get("highlights") or [])
                if isinstance(h, str) and h.strip()
            ]
            snippet = " ... ".join(highlights) if highlights else _clean_text(r.get("text") or "")
            title = _clean_text(r.get("title") or "") or url
            results.append({
                "url": url,
                "title": title,
                "snippet": snippet[:300],
                "engine": "exa",
                "rank": i,
                "date": str(r.get("publishedDate") or "").strip(),
            })
        return results

    return _with_retry(run)


# --- Engine 3: Brave Search (web index, X-Subscription-Token auth) ---
def search_brave(q: str, limit: int) -> List[Dict[str, Any]]:
    api_key = os.environ.get("BRAVE_SEARCH_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("BRAVE_SEARCH_API_KEY not set (add it to ~/.hermes/.env)")

    params: Dict[str, Any] = {
        "q": q,
        "count": min(limit, 20),
        "country": os.environ.get("BRAVE_COUNTRY", "us").strip() or "us",
        "search_lang": os.environ.get("BRAVE_SEARCH_LANG", "en").strip() or "en",
        "safesearch": "moderate",
        "extra_snippets": "true",  # up to 5 extra excerpts per result
    }
    freshness = os.environ.get("BRAVE_FRESHNESS", "").strip()
    if freshness:  # pd/pw/pm/py or "YYYY-MM-DDtoYYYY-MM-DD"
        params["freshness"] = freshness

    url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode(params)
    headers = {
        "Accept": "application/json",
        "X-Subscription-Token": api_key,
    }

    def run() -> List[Dict[str, Any]]:
        raw = _http_request(url, headers=headers)
        data = json.loads(raw)
        web_results = ((data.get("web") or {}).get("results") or []) if isinstance(data, dict) else []
        results: List[Dict[str, Any]] = []
        for i, r in enumerate(web_results):
            if not isinstance(r, dict):
                continue
            item_url = (r.get("url") or "").strip()
            if not item_url:
                continue
            # page_age is ISO datetime; age is human-readable ("2 days ago") or date
            page_age = str(r.get("page_age") or "").strip()
            age = str(r.get("age") or "").strip()
            date = page_age or age
            # merge extra snippets into the main snippet for richer dedup/scoring
            parts: List[str] = []
            desc = _clean_text(r.get("description") or "", strip_html=True)
            if desc:
                parts.append(desc)
            for extra in (r.get("extra_snippets") or []):
                cleaned = _clean_text(extra, strip_html=True)
                if cleaned:
                    parts.append(cleaned)
            snippet = " | ".join(parts)
            title = _clean_text(r.get("title") or "", strip_html=True) or item_url
            results.append({
                "url": item_url,
                "title": title,
                "snippet": snippet[:300],
                "engine": "brave",
                "rank": i,
                "date": date,
            })
        return results

    return _with_retry(run)


# --- Engine 4: arXiv (research papers; no API key required) ---
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


def _atom_text(entry: ET.Element, tag: str) -> str:
    el = entry.find(f"atom:{tag}", _ATOM_NS)
    if el is None:
        el = entry.find(tag)
    return (el.text or "").strip() if el is not None else ""


def _parse_arxiv_atom(xml_text: str) -> List[Dict[str, Any]]:
    """Parse arXiv Atom XML feed into normalized search results."""
    root = ET.fromstring(xml_text)
    entries = root.findall("atom:entry", _ATOM_NS)
    if not entries:
        entries = root.findall("entry")  # fallback if namespace absent
    results: List[Dict[str, Any]] = []
    for i, entry in enumerate(entries):
        link = _atom_text(entry, "id")
        if "arxiv.org/abs/" in link:
            link = "https://arxiv.org/abs/" + link.split("/abs/", 1)[-1]
        if not link:
            continue
        title = _clean_text(_atom_text(entry, "title")) or link
        summary = _clean_text(_atom_text(entry, "summary"))
        published = _atom_text(entry, "published")[:10]
        results.append({
            "url": link,
            "title": title,
            "snippet": summary[:300],
            "engine": "arxiv",
            "rank": i,
            "date": published,
        })
    return results


def search_arxiv(q: str, limit: int) -> List[Dict[str, Any]]:
    """Search arXiv via the public Atom API. Free, no key.

    Only meaningful for research-style queries — enabled via --arxiv,
    automatically when the query looks research-oriented, or always when
    ARXIV_ALWAYS=1.
    """
    params = urllib.parse.urlencode({
        "search_query": f"all:{q}",
        "start": 0,
        "max_results": min(limit, 20),
        "sortBy": "relevance",
        "sortOrder": "descending",
    })
    url = f"https://export.arxiv.org/api/query?{params}"
    # arXiv requires a descriptive UA with contact info since 2026 —
    # generic/bot UAs get 406 Not Acceptable.
    headers = {"Accept": "application/atom+xml"}

    def run() -> List[Dict[str, Any]]:
        try:
            raw = _http_request(url, headers=headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 406:
                _raise_arxiv_406(exc)  # do NOT retry — retrying keeps the window open
            raise
        return _parse_arxiv_atom(raw.decode("utf-8", "replace"))

    return _with_retry(run)


# --- Engine registry & parallel execution ---
def build_engines(query: str, max_results: int, use_arxiv: bool) -> List[Tuple[str, Callable[[], List[Dict[str, Any]]]]]:
    engines: List[Tuple[str, Callable[[], List[Dict[str, Any]]]]] = [
        ("firecrawl", lambda: search_firecrawl(query, max_results)),
        ("exa", lambda: search_exa(query, max_results)),
        ("brave", lambda: search_brave(query, max_results)),
    ]
    if use_arxiv:
        engines.append(("arxiv", lambda: search_arxiv(query, max_results)))
    return engines


def run_engines(
    engines: Sequence[Tuple[str, Callable[[], List[Dict[str, Any]]]]]
) -> Tuple[List[Dict[str, Any]], List[str], List[str]]:
    """Run all configured engines concurrently.

    Returns (all_results, errors, succeeded_engines).
    """
    if not engines:
        return [], [], []
    all_results: List[Dict[str, Any]] = []
    errors_by_engine: Dict[str, str] = {}
    succeeded: List[str] = []
    with ThreadPoolExecutor(max_workers=len(engines)) as pool:
        futures = {pool.submit(fn): name for name, fn in engines}
        for fut in as_completed(futures):
            engine = futures[fut]
            try:
                all_results.extend(fut.result())
                succeeded.append(engine)
            except Exception as e:
                errors_by_engine[engine] = f"{engine}: {_format_error(e)}"
    errors = [errors_by_engine[name] for name, _ in engines if name in errors_by_engine]
    return all_results, errors, succeeded


# --- Dedupe by normalized URL ---
def norm_url(u: str) -> str:
    """Normalize a URL into a canonical deduplication key.

    Normalizes scheme (http == https), lowercase host, strips www. and default
    ports, collapses docs version aliases (/docs/18/... == /docs/current/...),
    collapses arXiv /abs/ and /pdf/ version suffixes, strips trailing slashes
    and fragments, and keeps only identity-bearing query parameters.
    """
    if not u or not isinstance(u, str):
        return ""
    try:
        p = urllib.parse.urlparse(u.strip())
        scheme = p.scheme.lower()
        if scheme not in ("http", "https") or not p.hostname:
            return ""
        host = p.hostname.lower()
        port = p.port
    except ValueError:
        return ""

    if host.startswith("www."):
        host = host[4:]
    if host == "export.arxiv.org":
        host = "arxiv.org"

    keep_port = port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    )
    netloc = f"{host}:{port}" if keep_port else host

    # Collapse arXiv /abs/, /pdf/, and /html/ (with optional version) to /abs/<id>
    if host == "arxiv.org":
        arxiv_match = _ARXIV_PATH_RE.match(p.path)
        if arxiv_match:
            paper_id = arxiv_match.group(1).lower()
            return f"https://arxiv.org/abs/{paper_id}"

    # Collapse docs version aliases in a single O(N) pass:
    # /docs/18/... == /docs/18/2/... == /docs/current/...
    segments = [s for s in p.path.split("/") if s]
    collapsed: List[str] = []
    i = 0
    while i < len(segments):
        seg = segments[i]
        if collapsed and collapsed[-1].lower() in _DOCS_SEGMENTS and _VERSION_RE.match(seg):
            collapsed.append("~v~")
            i += 1
            while i < len(segments) and _VERSION_RE.match(segments[i]):
                i += 1
            continue
        collapsed.append(seg)
        i += 1

    path = ("/" + "/".join(collapsed)).lower() if collapsed else ""

    # Preserve identity-bearing query params (preserving value case, e.g. YouTube ?v=)
    query = ""
    if p.query:
        kept = sorted(
            (k.lower(), v)
            for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=False)
            if k.lower() in _IDENTITY_QUERY_PARAMS
        )
        if kept:
            query = urllib.parse.urlencode(kept)

    return urllib.parse.urlunparse(("https", netloc, path, "", query, ""))


def _is_iso_date(date_str: str) -> bool:
    return len(date_str) >= 4 and date_str[:4].isdigit()


def _format_date(date_str: str) -> str:
    """Format ISO timestamps to YYYY-MM-DD while keeping relative dates intact."""
    s = date_str.strip()
    return s[:10] if _is_iso_date(s) else s


def dedupe_results(all_results: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Merge results with identical normalized URLs, keeping best rank per engine."""
    merged: Dict[str, Dict[str, Any]] = {}
    for r in all_results:
        url = r.get("url") or ""
        key = norm_url(url)
        if not key:
            continue
        engine = r["engine"]
        rank = r.get("rank", 9)
        if key not in merged:
            merged[key] = {
                **r,
                "engines": [engine],
                "engine_ranks": {engine: rank},
                "best_rank": rank,
            }
        else:
            existing = merged[key]
            if engine not in existing["engine_ranks"]:
                existing["engines"].append(engine)
                existing["engine_ranks"][engine] = rank
            else:
                existing["engine_ranks"][engine] = min(existing["engine_ranks"][engine], rank)
            prev_url = existing["url"]
            # Prefer https:// over http:// for the displayed canonical URL
            if prev_url.startswith("http://") and url.startswith("https://"):
                existing["url"] = url
            # Upgrade placeholder URL-as-title when another engine has a real title
            new_title = r.get("title") or ""
            if new_title and new_title != url and (
                not existing.get("title") or existing["title"] in (prev_url, existing["url"])
            ):
                existing["title"] = new_title
            # Longer snippet wins (tie-break)
            if len(r.get("snippet") or "") > len(existing.get("snippet") or ""):
                existing["snippet"] = r["snippet"]
            # Prefer ISO date over relative/missing date
            cur_date = existing.get("date") or ""
            new_date = r.get("date") or ""
            if new_date and (not cur_date or (not _is_iso_date(cur_date) and _is_iso_date(new_date))):
                existing["date"] = new_date
            existing["best_rank"] = min(existing["best_rank"], rank)
    return merged


# --- Scoring: Reciprocal Rank Fusion + domain quality + recency ---
def parse_age_days(date_str: str, now: float) -> Optional[float]:
    """Parse an ISO-8601 date/timestamp or relative age ('3 months ago') into age in days."""
    if not date_str:
        return None
    s = date_str.strip()
    if not s:
        return None

    # ISO-8601 date / datetime (UTC-normalized; Python 3.8+ safe)
    if _is_iso_date(s):
        iso = s.replace("Z", "+00:00")
        if _ISO_YEAR_MONTH_RE.match(iso):
            iso = f"{iso}-01"
        else:
            # Normalize fractional seconds to 6 digits for Python <3.11 fromisoformat
            iso = _ISO_FRAC_RE.sub(lambda m: "." + m.group(1)[1:7].ljust(6, "0"), iso)
        try:
            dt = datetime.datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return max(0.0, (now - dt.timestamp()) / 86400.0)
        except ValueError:
            pass

    lower = s.lower()
    if lower in ("today", "just now"):
        return 0.0
    if lower == "yesterday":
        return 1.0

    # Relative age ("2 days ago", "3 months ago", "a week ago")
    rel = _RELATIVE_AGE_RE.match(s)
    if rel:
        raw_num = rel.group(1).lower()
        qty = 1.0 if raw_num in ("a", "an") else float(raw_num)
        unit = rel.group(2).lower()
        return qty * _RELATIVE_UNIT_DAYS[unit]

    return None


def score_and_rank(
    merged: Dict[str, Dict[str, Any]],
    max_results: int,
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Score merged results using RRF + domain quality + recency and return top N."""
    ts_now = time.time() if now is None else now
    for r in merged.values():
        # Deterministic engine ordering for reproducible JSON & text output
        r["engines"] = sorted(set(r.get("engines", [])))
        engine_ranks = dict(sorted(r.get("engine_ranks", {}).items()))
        r["engine_ranks"] = engine_ranks
        # RRF (Cormack et al. 2009): score = sum over engines of 1/(k + 1 + rank), k=60.
        # Tuning-free, uses each engine's full rank list, and is the de-facto standard
        # for multi-source fusion (Elasticsearch, OpenSearch, MongoDB all ship it).
        score = sum(1.0 / (RRF_K + 1 + rk) for rk in engine_ranks.values())
        # Scale up to a readable range (~ x100)
        score *= 100.0
        # Domain quality bonus (relative, kept small vs RRF magnitude)
        score += domain_quality(r["url"]) * 0.1
        # Recency bonus
        age_days = parse_age_days(r.get("date") or "", ts_now)
        if age_days is not None:
            if age_days < 90:
                score += 0.10
            elif age_days < 365:
                score += 0.05
        r["score"] = round(score, 3)

    return sorted(
        merged.values(),
        key=lambda x: (-x["score"], x.get("best_rank", 9), -len(x.get("snippet") or ""), x.get("url", "")),
    )[:max_results]


# --- Research archiving: L3 LLM Wiki + L2 Hindsight pointer ---
def slugify(text: str, max_len: int = 60) -> str:
    s = _SLUG_STRIP_RE.sub("", text.lower()).strip()
    s = _SLUG_DASH_RE.sub("-", s)
    return s[:max_len].rstrip("-") or "research-query"


def _md_escape_inline(text: str) -> str:
    """Flatten newlines and escape brackets/pipes for safe Markdown links/tables."""
    return " ".join(text.split()).replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def retain_to_hindsight(
    query: str,
    wiki_rel_path: str,
    results: Sequence[Dict[str, Any]],
    today: str,
) -> bool:
    """Store an L2 pointer in Hindsight pointing to the L3 wiki page.

    Follows the 3-layer memory architecture: Hindsight (L2) holds the pointer
    (tagged wiki-ref) for semantic/temporal recall; full search results live in
    the LLM Wiki (L3). Best-effort — failure prints to stderr and never breaks search.
    """
    if os.environ.get("HINDSIGHT_AUTO_RETAIN", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    base_url = os.environ.get("HINDSIGHT_API_URL", "http://localhost:8888").rstrip("/")
    bank_id = os.environ.get("HINDSIGHT_BANK_ID", "main").strip() or "main"
    api_key = os.environ.get("HINDSIGHT_API_KEY", "").strip()

    # Top sources & domains
    sources = [r["url"] for r in results[:5] if r.get("url")]
    domains: List[str] = []
    seen_domains = set()
    for u in sources:
        netloc = urllib.parse.urlparse(u).netloc
        if netloc and netloc not in seen_domains:
            seen_domains.add(netloc)
            domains.append(netloc)

    content = (
        f"Research query '{query}' was searched via llm-smart-search on {today} and archived to wiki at {wiki_rel_path}. "
        f"Top domains: {', '.join(domains[:5])}. Key sources: {', '.join(sources[:3])}."
    )
    payload = {
        "items": [{
            "content": content,
            "context": f"llm-smart-search research query: {query[:100]}",
            "tags": ["wiki-ref", "research", "web-search"],
        }]
    }
    encoded_bank = urllib.parse.quote(bank_id, safe="")
    url = f"{base_url}/v1/default/banks/{encoded_bank}/memories"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    timeout = _get_timeout("HINDSIGHT_TIMEOUT", _HINDSIGHT_DEFAULT_TIMEOUT)
    try:
        _post(url, payload, headers=headers, timeout=timeout)
        return True
    except Exception as e:
        print(f"hindsight-retain: skipped ({e})", file=sys.stderr)
        return False


def archive_to_wiki(
    query: str,
    results: Sequence[Dict[str, Any]],
    answer: str = "",
    engine_errors: Optional[Sequence[str]] = None,
    active_engines: Optional[Sequence[str]] = None,
) -> Optional[str]:
    """File the research result as a wiki page under WIKI_PATH/wiki/queries/.

    Follows the Karpathy LLM Wiki conventions: source header, index.md entry,
    log.md append, plus an L2 pointer retained in Hindsight.
    Best-effort — archive failures never break the search.
    Returns the created file path, or None on failure/skip.
    """
    if not results:
        return None
    try:
        wiki = os.path.expanduser(os.environ.get("WIKI_PATH", "~/wiki"))
        qdir = os.path.join(wiki, "wiki", "queries")  # karpathy: wiki/<topic>/
        os.makedirs(qdir, exist_ok=True)
        today = datetime.date.today().isoformat()
        slug = slugify(query)

        sources = [r["url"] for r in results if r.get("url")]
        src_line = "; ".join(f"[{s}]({s})" for s in sources[:10])
        engines_label = " + ".join(active_engines) if active_engines else "firecrawl + exa + brave"
        clean_query = " ".join(query.split())
        lines = [
            f"# Research: {clean_query}",
            "",
            f"> Sources: {src_line}",
            f"> Archived: {today}",
            "",
            (
                f"*Auto-archived by llm-smart-search on {today} "
                f"({engines_label}, {len(results)} ranked results).*"
            ),
            "",
        ]
        if answer:
            lines += ["## Synthesized answer", "", answer, ""]
        lines += ["## Top results", ""]
        for i, r in enumerate(results, 1):
            safe_title = _md_escape_inline(r.get("title") or r["url"])
            date_suffix = f", {_format_date(r['date'])}" if r.get("date") else ""
            lines.append(
                f"{i}. **[{safe_title}]({r['url']})** — score {r['score']}, "
                f"engines: {', '.join(sorted(set(r['engines'])))}{date_suffix}"
            )
            snippet = _clean_text(r.get("snippet") or "")
            if snippet:
                lines.append(f"   > {snippet[:250]}")
        if engine_errors:
            lines += ["", f"*Engine errors: {'; '.join(engine_errors)}*"]
        page_content = "\n".join(lines) + "\n"

        # Atomic exclusive file creation — avoids clobbering concurrent runs
        n = 1
        while True:
            fname = f"{slug}.md" if n == 1 else f"{slug}-{n}.md"
            path = os.path.join(qdir, fname)
            try:
                with open(path, "x", encoding="utf-8") as f:
                    f.write(page_content)
                break
            except FileExistsError:
                n += 1

        # index.md entry (karpathy table format under ## queries)
        idx = os.path.join(wiki, "wiki", "index.md")
        entry_slug = os.path.splitext(os.path.basename(path))[0]
        safe_q = _md_escape_inline(clean_query[:80])
        entry = f"| [{safe_q}](queries/{entry_slug}.md) | [Archived] Auto-archived research | {today} |"
        if os.path.exists(idx):
            with open(idx, encoding="utf-8") as f:
                content = f.read()
            m = _QUERIES_SECTION_RE.search(content)
            if m:
                head = content[:m.end()]
                tail = content[m.end():]
                nxt = _NEXT_SECTION_RE.search(tail)
                insert_at = nxt.start() if nxt else len(tail)
                before = tail[:insert_at].rstrip("\n")
                after = tail[insert_at:]
                content = head + before + "\n" + entry + "\n" + after
            else:
                content = (
                    content.rstrip("\n")
                    + "\n\n## queries\n\nArchived research answers (point-in-time snapshots).\n\n"
                    + "| Article | Summary | Updated |\n|---------|---------|---------|\n"
                    + entry + "\n"
                )
            with open(idx, "w", encoding="utf-8") as f:
                f.write(content)
        else:
            with open(idx, "w", encoding="utf-8") as f:
                f.write(
                    "# Knowledge Base Index\n\n## queries\n\n"
                    "Archived research answers (point-in-time snapshots).\n\n"
                    "| Article | Summary | Updated |\n|---------|---------|---------|\n"
                    f"{entry}\n"
                )

        # log.md append (karpathy format)
        log = os.path.join(wiki, "wiki", "log.md")
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"\n## [{today}] query | Archived: {clean_query[:80]}\n")

        # Retain L2 pointer in Hindsight
        rel_wiki_path = f"wiki/queries/{os.path.basename(path)}"
        retain_to_hindsight(query, rel_wiki_path, results, today)

        return path
    except Exception as e:
        print(f"wiki-archive: skipped ({e})", file=sys.stderr)
        return None


# --- CLI argument parsing & output ---
def parse_args(argv: Sequence[str]) -> Dict[str, Any]:
    """Parse CLI arguments, allowing flags before, between, or after positionals."""
    json_out = False
    arxiv_flag = "auto"
    wiki_flag: Optional[bool] = None
    positional: List[str] = []
    after_double_dash = False

    for arg in argv:
        if after_double_dash:
            positional.append(arg)
            continue
        if arg == "--":
            after_double_dash = True
            continue
        if arg in ("-h", "--help"):
            print(USAGE)
            raise SystemExit(0)
        if arg == "--json":
            json_out = True
        elif arg == "--arxiv":
            arxiv_flag = "on"
        elif arg == "--no-arxiv":
            arxiv_flag = "off"
        elif arg == "--wiki":
            wiki_flag = True
        elif arg == "--no-wiki":
            wiki_flag = False
        elif arg.startswith("--") or (arg.startswith("-") and len(arg) > 1 and not arg[1:].isdigit()):
            print(f"error: unknown option {arg!r}\n{USAGE}", file=sys.stderr)
            raise SystemExit(2)
        else:
            positional.append(arg)

    if not positional or not positional[0].strip():
        print(USAGE, file=sys.stderr)
        raise SystemExit(2)
    if len(positional) > 2:
        print(
            f"error: unexpected argument {positional[2]!r} (quote multi-word queries)\n{USAGE}",
            file=sys.stderr,
        )
        raise SystemExit(2)

    query = positional[0].strip()
    max_results = 10
    if len(positional) == 2:
        try:
            max_results = int(positional[1])
            if not (1 <= max_results <= 50):
                raise ValueError
        except ValueError:
            print(
                f"error: MAX_RESULTS must be an integer between 1 and 50, got {positional[1]!r}\n{USAGE}",
                file=sys.stderr,
            )
            raise SystemExit(2) from None

    archive_to_wiki_flag = is_research_query(query) if wiki_flag is None else wiki_flag
    return {
        "query": query,
        "max_results": max_results,
        "json_out": json_out,
        "arxiv_flag": arxiv_flag,
        "archive_to_wiki": archive_to_wiki_flag,
    }


def format_text_output(
    query: str,
    active_engines: Sequence[str],
    raw_count: int,
    deduped_count: int,
    ranked: Sequence[Dict[str, Any]],
    errors: Sequence[str],
    archive_enabled: bool,
    wiki_path: Optional[str],
) -> str:
    lines = [
        f"Query: {query}",
        f"Engines: {', '.join(active_engines)}",
        f"Raw: {raw_count} | Deduped: {deduped_count} | Top: {len(ranked)}",
    ]
    if archive_enabled:
        lines.append(
            f"Wiki: {'archived -> ' + wiki_path if wiki_path else 'archive skipped (no results or error)'}"
        )
    if errors:
        lines.append(f"Errors: {', '.join(errors)}")
    lines.append("=" * 80)
    for i, r in enumerate(ranked, 1):
        lines.append(f"\n[{i}] {r['title']}")
        lines.append(f"    URL: {r['url']}")
        meta = [f"engines: {', '.join(sorted(set(r['engines'])))}", f"score: {r['score']}"]
        if r.get("date"):
            meta.append(f"date: {_format_date(r['date'])}")
        lines.append(f"    {' | '.join(meta)}")
        lines.append(f"    {(r.get('snippet') or '')[:200]}")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        opts = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 1

    load_env()

    query = opts["query"]
    max_results = opts["max_results"]
    arxiv_flag = opts["arxiv_flag"]
    use_arxiv = (
        arxiv_flag == "on"
        or (
            arxiv_flag == "auto"
            and (_looks_researchy(query) or os.environ.get("ARXIV_ALWAYS") == "1")
        )
    )

    engines = build_engines(query, max_results, use_arxiv)
    active_engines = [name for name, _ in engines]
    all_results, errors, succeeded = run_engines(engines)

    if len(succeeded) < 2 and len(active_engines) > 1:
        print(
            f"WARNING: fewer than 2 engines returned results — rankings below are "
            f"single-engine and may be unreliable. Errors: {'; '.join(errors)}",
            file=sys.stderr,
        )

    merged = dedupe_results(all_results)
    ranked = score_and_rank(merged, max_results)

    wiki_path = (
        archive_to_wiki(query, ranked, "", errors, active_engines=active_engines)
        if opts["archive_to_wiki"]
        else None
    )

    if opts["json_out"]:
        print(json.dumps({
            "query": query,
            "engines": active_engines,
            "raw": len(all_results),
            "deduped": len(merged),
            "errors": errors,
            "archived_to_wiki": wiki_path,
            "results": ranked,
        }, ensure_ascii=False, indent=2))
        return 0

    print(format_text_output(
        query=query,
        active_engines=active_engines,
        raw_count=len(all_results),
        deduped_count=len(merged),
        ranked=ranked,
        errors=errors,
        archive_enabled=opts["archive_to_wiki"],
        wiki_path=wiki_path,
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
