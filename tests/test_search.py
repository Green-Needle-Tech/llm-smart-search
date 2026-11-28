"""Unit tests for scripts/search.py (stdlib unittest, zero dependencies)."""
from __future__ import annotations

import datetime
import gzip
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

# Allow importing scripts/search.py directly
SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import search  # noqa: E402


class FakeHTTPResponse:
    """Minimal context-manager mock for urllib.request.urlopen responses."""

    def __init__(self, body: bytes, headers: Dict[str, str] | None = None) -> None:
        self._body = body
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def make_http_error(
    code: int,
    reason: str = "Error",
    body: bytes = b"",
    headers: Dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://example.com/api",
        code=code,
        msg=reason,
        hdrs=headers or {},  # type: ignore[arg-type]
        fp=io.BytesIO(body),
    )


class TestEnvLoader(unittest.TestCase):
    def test_parse_env_line_variants(self) -> None:
        self.assertIsNone(search._parse_env_line(""))
        self.assertIsNone(search._parse_env_line("   # comment"))
        self.assertIsNone(search._parse_env_line("NO_EQUALS"))
        self.assertEqual(search._parse_env_line("FOO=bar"), ("FOO", "bar"))
        self.assertEqual(search._parse_env_line("export FOO=bar # trailing"), ("FOO", "bar"))
        self.assertEqual(search._parse_env_line("FOO=bar\t# tab comment"), ("FOO", "bar"))
        self.assertEqual(search._parse_env_line('FOO="bar # not comment" # outside'), ("FOO", "bar # not comment"))
        self.assertEqual(search._parse_env_line("FOO='single quoted'"), ("FOO", "single quoted"))
        self.assertEqual(search._parse_env_line("URL=https://a.com/#frag"), ("URL", "https://a.com/#frag"))

    def test_load_env_missing_file_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"HOME": tmp}, clear=False):
                os.environ.pop("HERMES_ENV_FILE", None)
                with mock.patch("os.path.isfile", return_value=False):
                    self.assertIsNone(search.load_env())

    def test_load_env_preserves_existing_env_and_supports_export_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                'export EXA_API_KEY="from-file"\nBRAVE_COUNTRY=gb\n',
                encoding="utf-8",
            )
            with mock.patch.dict(
                os.environ,
                {"HERMES_ENV_FILE": str(env_file), "EXA_API_KEY": "from-caller"},
                clear=True,
            ):
                loaded = search.load_env()
                self.assertEqual(loaded, str(env_file))
                # Caller override wins over file
                self.assertEqual(os.environ["EXA_API_KEY"], "from-caller")
                self.assertEqual(os.environ["BRAVE_COUNTRY"], "gb")


class TestCLIParseArgs(unittest.TestCase):
    def test_basic_and_intermixed_flags(self) -> None:
        opts = search.parse_args(["llm routing", "15", "--json", "--arxiv"])
        self.assertEqual(opts["query"], "llm routing")
        self.assertEqual(opts["max_results"], 15)
        self.assertTrue(opts["json_out"])
        self.assertEqual(opts["arxiv_flag"], "on")
        self.assertFalse(opts["archive_to_wiki"])

        opts2 = search.parse_args(["--json", "deep research on rag", "--no-wiki", "5"])
        self.assertEqual(opts2["query"], "deep research on rag")
        self.assertEqual(opts2["max_results"], 5)
        self.assertTrue(opts2["json_out"])
        self.assertFalse(opts2["archive_to_wiki"])

    def test_last_flag_wins_and_double_dash(self) -> None:
        opts = search.parse_args(["--no-wiki", "--wiki", "--", "--weird-query", "3"])
        self.assertTrue(opts["archive_to_wiki"])
        self.assertEqual(opts["query"], "--weird-query")
        self.assertEqual(opts["max_results"], 3)

    def test_usage_errors_exit_2(self) -> None:
        for bad_argv in [
            [],
            ["   "],
            ["query", "0"],
            ["query", "51"],
            ["query", "-5"],
            ["query", "abc"],
            ["query", "--unknown"],
            ["query", "-x"],
            ["unquoted", "multi", "word"],
        ]:
            stderr = io.StringIO()
            with mock.patch("sys.stderr", stderr):
                with self.assertRaises(SystemExit) as ctx:
                    search.parse_args(bad_argv)
            self.assertEqual(ctx.exception.code, 2, f"Expected exit 2 for {bad_argv}")
            self.assertTrue(stderr.getvalue().strip(), f"Expected stderr output for {bad_argv}")

    def test_help_exits_0(self) -> None:
        stdout = io.StringIO()
        with mock.patch("sys.stdout", stdout):
            with self.assertRaises(SystemExit) as ctx:
                search.parse_args(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("usage:", stdout.getvalue())


class TestRetryLogic(unittest.TestCase):
    def test_retries_transient_http_and_honors_retry_after(self) -> None:
        calls = 0

        def flaky() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise make_http_error(429, "Too Many Requests", headers={"Retry-After": "3"})
            if calls == 2:
                raise urllib.error.URLError("temporary dns failure")
            return "ok"

        with mock.patch("time.sleep") as mock_sleep:
            self.assertEqual(search._with_retry(flaky, retries=2, backoff=1.5), "ok")
        self.assertEqual(calls, 3)
        self.assertEqual(mock_sleep.call_args_list, [mock.call(3.0), mock.call(3.0)])

    def test_does_not_retry_non_transient_errors(self) -> None:
        for err in [
            make_http_error(401, "Unauthorized"),
            make_http_error(400, "Bad Request"),
            make_http_error(406, "Not Acceptable"),
            RuntimeError("EXA_API_KEY not set"),
            ValueError("bad json"),
        ]:
            calls = 0

            def fail(e: Exception = err) -> None:
                nonlocal calls
                calls += 1
                raise e

            with mock.patch("time.sleep") as mock_sleep:
                with self.assertRaises(type(err)):
                    search._with_retry(fail, retries=2, backoff=1.5)
            self.assertEqual(calls, 1, f"Should not retry {err!r}")
            mock_sleep.assert_not_called()

    def test_retry_after_capped(self) -> None:
        err = make_http_error(429, "Too Many Requests", headers={"Retry-After": "120"})
        self.assertEqual(search._retry_delay(err, 0, 1.5), search._MAX_RETRY_AFTER)

    def test_format_error_extracts_json_detail_and_ignores_html(self) -> None:
        err_json = make_http_error(401, "Unauthorized", b'{"error": {"message": "Invalid key"}}')
        self.assertIn("Invalid key", search._format_error(err_json))
        err_html = make_http_error(502, "Bad Gateway", b"<html><body>502</body></html>")
        formatted = search._format_error(err_html)
        self.assertEqual(formatted, "HTTP 502 Bad Gateway")


class TestEngines(unittest.TestCase):
    def test_firecrawl_cloud_missing_key_fails_fast(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("urllib.request.urlopen") as mock_open:
                with self.assertRaises(RuntimeError) as ctx:
                    search.search_firecrawl("test", 5)
            self.assertIn("FIRECRAWL_API_KEY", str(ctx.exception))
            mock_open.assert_not_called()

    def test_firecrawl_v2_web_and_news_and_v1_fallback(self) -> None:
        v2_body = json.dumps({
            "data": {
                "web": [{"url": "https://a.com", "title": "A", "description": "Web desc"}],
                "news": [{"url": "https://b.com", "title": "B", "snippet": "News desc", "date": "3 months ago"}],
            }
        }).encode()
        with mock.patch.dict(
            os.environ,
            {"FIRECRAWL_API_URL": "http://localhost:3002", "FIRECRAWL_SOURCES": "web,news"},
            clear=True,
        ):
            with mock.patch("urllib.request.urlopen", return_value=FakeHTTPResponse(v2_body)):
                res = search.search_firecrawl("test", 5)
        self.assertEqual(len(res), 2)
        self.assertEqual(res[0]["rank"], 0)
        self.assertEqual(res[1]["rank"], 0)
        self.assertEqual(res[1]["date"], "3 months ago")

        v1_body = json.dumps({
            "data": [{"url": "https://legacy.com", "title": "Legacy", "description": "Old"}]
        }).encode()
        with mock.patch.dict(os.environ, {"FIRECRAWL_API_KEY": "fc-test"}, clear=True):
            with mock.patch("urllib.request.urlopen", return_value=FakeHTTPResponse(v1_body)):
                res_v1 = search.search_firecrawl("test", 5)
        self.assertEqual(len(res_v1), 1)
        self.assertEqual(res_v1[0]["url"], "https://legacy.com")

    def test_exa_validates_search_type_and_joins_highlights(self) -> None:
        body = json.dumps({
            "results": [{
                "url": "https://exa.example/doc",
                "title": "Exa Doc",
                "highlights": ["First highlight.", "Second highlight."],
                "publishedDate": "2026-09-01T00:00:00Z",
            }]
        }).encode()
        captured_payload: Dict[str, Any] = {}

        def fake_urlopen(req: Any, timeout: float = 30.0) -> FakeHTTPResponse:
            captured_payload.update(json.loads(req.data.decode()))
            return FakeHTTPResponse(body)

        stderr = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {"EXA_API_KEY": "exa-key", "EXA_SEARCH_TYPE": "bogus-mode", "EXA_CATEGORY": "news"},
            clear=True,
        ):
            with mock.patch("sys.stderr", stderr), mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = search.search_exa("test", 5)
        self.assertEqual(captured_payload["type"], "auto")
        self.assertEqual(captured_payload["category"], "news")
        self.assertIn("invalid EXA_SEARCH_TYPE", stderr.getvalue())
        self.assertEqual(res[0]["snippet"], "First highlight. ... Second highlight.")

    def test_brave_gzip_html_cleanup_and_none_age(self) -> None:
        payload = json.dumps({
            "web": {
                "results": [{
                    "url": "https://brave.example/page",
                    "title": "Hello &amp; <b>World</b>",
                    "description": "",
                    "extra_snippets": ["<strong>First</strong> excerpt", "Second &#x27;excerpt&#x27;"],
                    "page_age": None,
                    "age": None,
                }]
            }
        }).encode()
        gz = gzip.compress(payload)
        with mock.patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "br-key"}, clear=True):
            with mock.patch(
                "urllib.request.urlopen",
                return_value=FakeHTTPResponse(gz, headers={"Content-Encoding": "gzip"}),
            ):
                res = search.search_brave("test", 5)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["title"], "Hello & World")
        self.assertEqual(res[0]["snippet"], "First excerpt | Second 'excerpt'")
        self.assertEqual(res[0]["date"], "")

    def test_arxiv_atom_xml_and_406_no_retry(self) -> None:
        atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>http://arxiv.org/abs/2501.01234v2</id>
            <published>2026-09-10T12:00:00Z</published>
            <title>Fast &amp; Accurate
              LLM   Routing</title>
            <summary>We propose   a &lt;novel&gt;
              routing method.</summary>
          </entry>
        </feed>"""
        with mock.patch("urllib.request.urlopen", return_value=FakeHTTPResponse(atom_xml)):
            res = search.search_arxiv("llm routing", 5)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["url"], "https://arxiv.org/abs/2501.01234v2")
        self.assertEqual(res[0]["title"], "Fast & Accurate LLM Routing")
        self.assertEqual(res[0]["snippet"], "We propose a <novel> routing method.")
        self.assertEqual(res[0]["date"], "2026-09-10")

        # HTTP 406 must NOT retry (calls == 1, no sleep)
        with mock.patch("urllib.request.urlopen", side_effect=make_http_error(406, "Not Acceptable")) as mock_open:
            with mock.patch("time.sleep") as mock_sleep:
                with self.assertRaises(RuntimeError) as ctx:
                    search.search_arxiv("llm routing", 5)
        self.assertIn("HTTP 406", str(ctx.exception))
        self.assertEqual(mock_open.call_count, 1)
        mock_sleep.assert_not_called()


class TestURLNormalizationAndDedup(unittest.TestCase):
    def test_docs_alias_collapsing_including_multi_segment(self) -> None:
        u1 = search.norm_url("https://www.postgresql.org/docs/18/performance-tips/")
        u2 = search.norm_url("http://postgresql.org:80/docs/current/performance-tips?utm_source=exa#top")
        u3 = search.norm_url("https://postgresql.org/docs/18/2/performance-tips")
        self.assertEqual(u1, u2)
        self.assertEqual(u1, u3)
        self.assertEqual(u1, "https://postgresql.org/docs/~v~/performance-tips")

        # Content-bearing paths remain distinct
        self.assertNotEqual(
            search.norm_url("https://example.com/blog/pg-18-tuning"),
            search.norm_url("https://example.com/blog/pg-19-tuning"),
        )

    def test_arxiv_url_collapsing(self) -> None:
        canonical = "https://arxiv.org/abs/2301.12345"
        for variant in [
            "http://arxiv.org/abs/2301.12345v2",
            "https://arxiv.org/abs/2301.12345",
            "https://arxiv.org/pdf/2301.12345v1.pdf",
            "https://arxiv.org/html/2301.12345v3/",
            "https://export.arxiv.org/abs/2301.12345v1",
        ]:
            self.assertEqual(search.norm_url(variant), canonical)
        self.assertEqual(
            search.norm_url("https://arxiv.org/abs/hep-th/9901001v3"),
            "https://arxiv.org/abs/hep-th/9901001",
        )

    def test_identity_query_params_preserved_and_case_sensitive(self) -> None:
        yt1 = search.norm_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=abc123")
        yt2 = search.norm_url("https://youtube.com/watch?v=dQw4w9WgXcQ&t=42s")
        yt3 = search.norm_url("https://youtube.com/watch?v=dqw4w9wgxcq")
        self.assertEqual(yt1, yt2)
        self.assertNotEqual(yt1, yt3)
        self.assertNotEqual(
            search.norm_url("https://news.ycombinator.com/item?id=111"),
            search.norm_url("https://news.ycombinator.com/item?id=222"),
        )

    def test_invalid_urls_return_empty(self) -> None:
        for bad in ["", "not-a-url", "javascript:alert(1)", "ftp://files.example/a", "https://example.com:bad/"]:
            self.assertEqual(search.norm_url(bad), "")

    def test_dedupe_keeps_min_rank_unique_engines_and_upgrades_metadata(self) -> None:
        raw = [
            {
                "url": "http://example.com/docs/18/guide",
                "title": "http://example.com/docs/18/guide",
                "snippet": "short",
                "engine": "firecrawl",
                "rank": 0,
                "date": "2 days ago",
            },
            {
                # Duplicate from same engine with worse rank must NOT overwrite rank 0
                "url": "https://example.com/docs/current/guide",
                "title": "Real Guide Title",
                "snippet": "a much longer snippet for tie breaking",
                "engine": "firecrawl",
                "rank": 7,
                "date": "",
            },
            {
                "url": "https://www.example.com/docs/latest/guide",
                "title": "Real Guide Title",
                "snippet": "medium",
                "engine": "exa",
                "rank": 2,
                "date": "2026-09-20T00:00:00Z",
            },
        ]
        merged = search.dedupe_results(raw)
        self.assertEqual(len(merged), 1)
        item = next(iter(merged.values()))
        self.assertEqual(item["engines"], ["firecrawl", "exa"])
        self.assertEqual(item["engine_ranks"], {"firecrawl": 0, "exa": 2})
        self.assertEqual(item["best_rank"], 0)
        self.assertEqual(item["url"], "https://example.com/docs/current/guide")
        self.assertEqual(item["title"], "Real Guide Title")
        self.assertEqual(item["snippet"], "a much longer snippet for tie breaking")
        self.assertEqual(item["date"], "2026-09-20T00:00:00Z")


class TestDomainQualityAndScoring(unittest.TestCase):
    def test_domain_quality_lookup(self) -> None:
        self.assertEqual(search.domain_quality("https://arxiv.org/abs/2301.12345"), 4)
        self.assertEqual(search.domain_quality("https://docs.github.com:443/en/actions"), 4)
        self.assertEqual(search.domain_quality("https://www.wikipedia.org/wiki/RRF"), 2)
        self.assertEqual(search.domain_quality("https://www.quora.com/question"), -3)
        self.assertEqual(search.domain_quality("https://random-blog.example.org/post"), 0)
        self.assertEqual(search.domain_quality("not-a-url"), 0)

    def test_parse_age_days_iso_and_relative(self) -> None:
        now = datetime.datetime(2026, 10, 1, 0, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        self.assertAlmostEqual(search.parse_age_days("2026-09-21", now) or -1, 10.0, places=3)
        self.assertAlmostEqual(search.parse_age_days("2026-09-21T00:00:00.123456789Z", now) or -1, 10.0, places=2)
        self.assertAlmostEqual(search.parse_age_days("2026-09-21T00:00:00.5Z", now) or -1, 10.0, places=2)
        self.assertAlmostEqual(search.parse_age_days("2026-09", now) or -1, 30.0, places=3)
        self.assertEqual(search.parse_age_days("2027-01-01", now), 0.0)
        self.assertEqual(search.parse_age_days("3 days ago", now), 3.0)
        self.assertEqual(search.parse_age_days("a week ago", now), 7.0)
        self.assertEqual(search.parse_age_days("3 months ago", now), 90.0)
        self.assertEqual(search.parse_age_days("yesterday", now), 1.0)
        self.assertEqual(search.parse_age_days("just now", now), 0.0)
        self.assertIsNone(search.parse_age_days("unknown", now))

    def test_rrf_scoring_and_deterministic_ranking(self) -> None:
        now = datetime.datetime(2026, 10, 1, 0, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
        results = [
            {
                "url": "https://neutral.example/a",
                "title": "A",
                "snippet": "short",
                "engine": "exa",
                "rank": 0,
                "date": "",
            },
            {
                "url": "https://neutral.example/b",
                "title": "B",
                "snippet": "longer snippet wins tie",
                "engine": "brave",
                "rank": 0,
                "date": "",
            },
            {
                "url": "https://arxiv.org/abs/2609.00001",
                "title": "Paper",
                "snippet": "multi-engine paper",
                "engine": "arxiv",
                "rank": 0,
                "date": "2026-09-15",
            },
            {
                "url": "https://arxiv.org/pdf/2609.00001v1.pdf",
                "title": "Paper",
                "snippet": "multi-engine paper",
                "engine": "exa",
                "rank": 1,
                "date": "2026-09-15",
            },
        ]
        ranked = search.score_and_rank(search.dedupe_results(results), 10, now=now)
        self.assertEqual(len(ranked), 3)
        # Multi-engine arXiv paper ranks #1 with sorted engines
        self.assertEqual(ranked[0]["engines"], ["arxiv", "exa"])
        expected_paper_score = round((1 / 61 + 1 / 62) * 100 + 4 * 0.1 + 0.10, 3)
        self.assertEqual(ranked[0]["score"], expected_paper_score)
        # Tie between /b and /a broken deterministically by longer snippet
        self.assertEqual(ranked[1]["url"], "https://neutral.example/b")
        self.assertEqual(ranked[2]["url"], "https://neutral.example/a")


class TestWikiArchiveAndHindsight(unittest.TestCase):
    def test_archive_creates_files_no_clobber_and_escapes_markdown(self) -> None:
        sample_results: List[Dict[str, Any]] = [{
            "url": "https://arxiv.org/abs/2609.00001",
            "title": "Title [with] | pipes\nand newline",
            "snippet": "Line one\nLine two",
            "engines": ["arxiv", "exa"],
            "score": 3.75,
            "date": "3 months ago",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {"WIKI_PATH": tmp, "HINDSIGHT_AUTO_RETAIN": "FALSE"},
                clear=False,
            ):
                p1 = search.archive_to_wiki(
                    "deep research | llm [routing]",
                    sample_results,
                    active_engines=["firecrawl", "exa", "brave", "arxiv"],
                )
                p2 = search.archive_to_wiki(
                    "deep research | llm [routing]",
                    sample_results,
                    active_engines=["firecrawl", "exa", "brave", "arxiv"],
                )
            self.assertIsNotNone(p1)
            self.assertIsNotNone(p2)
            assert p1 is not None and p2 is not None
            self.assertNotEqual(p1, p2)
            self.assertTrue(p2.endswith("-2.md"))

            page_text = Path(p1).read_text(encoding="utf-8")
            self.assertIn("firecrawl + exa + brave + arxiv", page_text)
            self.assertIn("3 months ago", page_text)  # not truncated to "3 months a"
            self.assertIn("Title \\[with\\] \\| pipes and newline", page_text)
            self.assertIn("   > Line one Line two", page_text)

            idx_text = (Path(tmp) / "wiki" / "index.md").read_text(encoding="utf-8")
            self.assertIn("deep research \\| llm \\[routing\\]", idx_text)
            self.assertEqual(idx_text.count("[Archived] Auto-archived research"), 2)

            log_text = (Path(tmp) / "wiki" / "log.md").read_text(encoding="utf-8")
            self.assertEqual(log_text.count("query | Archived:"), 2)

    def test_index_md_inserts_into_exact_queries_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wiki_dir = Path(tmp) / "wiki"
            wiki_dir.mkdir(parents=True)
            idx = wiki_dir / "index.md"
            idx.write_text(
                "# Index\n\n## queries_old\n\n- old\n\n## queries\n\n"
                "| Article | Summary | Updated |\n|---------|---------|---------|\n"
                "| [prev](queries/prev.md) | [Archived] | 2026-09-01 |\n\n"
                "## topics\n\n- topic1\n",
                encoding="utf-8",
            )
            results = [{
                "url": "https://example.com",
                "title": "Ex",
                "snippet": "S",
                "engines": ["exa"],
                "score": 1.6,
                "date": "2026-09-27",
            }]
            with mock.patch.dict(os.environ, {"WIKI_PATH": tmp, "HINDSIGHT_AUTO_RETAIN": "0"}):
                search.archive_to_wiki("research test", results)
            updated = idx.read_text(encoding="utf-8")
            # New entry must appear between prev.md and ## topics, NOT inside ## queries_old
            pos_old = updated.index("## queries_old")
            pos_prev = updated.index("queries/prev.md")
            pos_new = updated.index("queries/research-test.md")
            pos_topics = updated.index("## topics")
            self.assertTrue(pos_old < pos_prev < pos_new < pos_topics)

    def test_retain_to_hindsight_sends_payload_and_encodes_bank(self) -> None:
        captured: Dict[str, Any] = {}

        def fake_post(url: str, payload: Dict[str, Any], headers: Any = None, timeout: Any = None) -> Dict[str, Any]:
            captured["url"] = url
            captured["payload"] = payload
            captured["headers"] = headers
            return {"ok": True}

        results = [{"url": "https://arxiv.org/abs/2609.00001"}]
        with mock.patch.dict(
            os.environ,
            {
                "HINDSIGHT_AUTO_RETAIN": "1",
                "HINDSIGHT_API_URL": "http://hindsight.local:8888/",
                "HINDSIGHT_BANK_ID": "my bank",
                "HINDSIGHT_API_KEY": "secret",
            },
            clear=True,
        ):
            with mock.patch.object(search, "_post", side_effect=fake_post):
                ok = search.retain_to_hindsight("deep research", "wiki/queries/deep-research.md", results, "2026-09-27")
        self.assertTrue(ok)
        self.assertEqual(captured["url"], "http://hindsight.local:8888/v1/default/banks/my%20bank/memories")
        self.assertEqual(captured["headers"], {"Authorization": "Bearer secret"})
        self.assertEqual(captured["payload"]["items"][0]["tags"], ["wiki-ref", "research", "web-search"])


class TestMainEndToEnd(unittest.TestCase):
    def test_main_json_output_schema(self) -> None:
        fake_engines = [
            ("firecrawl", lambda: [{
                "url": "https://docs.python.org/3/library/json.html",
                "title": "json — JSON encoder and decoder",
                "snippet": "Python json module docs",
                "engine": "firecrawl",
                "rank": 0,
                "date": "2026-09-01",
            }]),
            ("exa", lambda: [{
                "url": "https://docs.python.org/3/library/json.html",
                "title": "json — JSON encoder and decoder",
                "snippet": "Python json module docs extended",
                "engine": "exa",
                "rank": 0,
                "date": "2026-09-01",
            }]),
            ("brave", lambda: (_ for _ in ()).throw(RuntimeError("BRAVE_SEARCH_API_KEY not set"))),
        ]
        stdout = io.StringIO()
        with mock.patch.object(search, "load_env", return_value=None):
            with mock.patch.object(search, "build_engines", return_value=fake_engines):
                with mock.patch("sys.stdout", stdout):
                    rc = search.main(["python json", "5", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(stdout.getvalue())
        self.assertEqual(data["query"], "python json")
        self.assertEqual(data["engines"], ["firecrawl", "exa", "brave"])
        self.assertEqual(data["raw"], 2)
        self.assertEqual(data["deduped"], 1)
        self.assertEqual(len(data["errors"]), 1)
        self.assertIn("brave:", data["errors"][0])
        self.assertIsNone(data["archived_to_wiki"])
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["engines"], ["exa", "firecrawl"])


if __name__ == "__main__":
    unittest.main()
