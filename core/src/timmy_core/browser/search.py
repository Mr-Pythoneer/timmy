"""web_search: DuckDuckGo's html (or lite) results page, loaded in Timmy's own browser (D-11).

Parsing is plain stdlib ``html.parser`` over the page HTML, so it can be tested
against saved markup without any network. Ads (``result--ad``) are skipped, and
DuckDuckGo's redirect links (``//duckduckgo.com/l/?uddg=…``) are unwrapped.
"""
from __future__ import annotations

import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, quote_plus, urljoin, urlsplit

HTML_ENDPOINT = "https://html.duckduckgo.com/html/?q={q}"
LITE_ENDPOINT = "https://lite.duckduckgo.com/lite/?q={q}"

# DuckDuckGo's own "are you a bot" page
ANOMALY_MARKERS = ("anomaly-modal", "bots use duckduckgo too", "challenge-form", "unusual traffic")


def unwrap(href: str) -> str:
    """Turn DDG redirect links into the real target URL."""
    if not href:
        return ""
    h = href.strip()
    if h.startswith("//"):
        h = "https:" + h
    try:
        parts = urlsplit(h)
    except ValueError:
        return h
    if parts.hostname and parts.hostname.endswith("duckduckgo.com") and parts.path.startswith("/l/"):
        q = parse_qs(parts.query)
        if q.get("uddg"):
            return q["uddg"][0]
    if not parts.scheme:
        return urljoin("https://duckduckgo.com/", h)
    return h


_VOID = {"br", "img", "hr", "wbr", "input", "meta", "link", "source", "area", "col", "embed"}


class _DDGParser(HTMLParser):
    """Handles both html.duckduckgo.com (div.result) and lite.duckduckgo.com (table rows)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict] = []
        self._cur: dict | None = None
        self._grab: str | None = None          # "title" | "snippet" | "url"
        self._grab_depth = 0
        self._result_depth: int | None = None  # div depth of the current html-result
        self._depth = 0
        self._ad = False

    @staticmethod
    def _classes(attrs) -> set[str]:
        for k, v in attrs:
            if k == "class" and v:
                return set(v.split())
        return set()

    def _start_result(self) -> None:
        self._cur = {"title": "", "url": "", "snippet": ""}
        self.results.append(self._cur)

    def handle_starttag(self, tag, attrs):
        cls = self._classes(attrs)
        a = dict(attrs)
        if tag == "div":
            self._depth += 1
            if "result" in cls and ({"results_links", "results_links_deep", "web-result"} & cls or "result--ad" in cls):
                self._ad = "result--ad" in cls
                self._result_depth = self._depth
                if not self._ad:
                    self._start_result()
                else:
                    self._cur = None
        if self._grab:
            if tag not in _VOID:
                self._grab_depth += 1
            return
        if tag == "a" and ("result__a" in cls or "result-link" in cls):
            if "result-link" in cls:          # lite: every title link starts a result
                self._start_result()
            if self._cur is not None and not self._ad:
                self._cur["url"] = unwrap(a.get("href", ""))
                self._grab, self._grab_depth = "title", 0
        elif ("result__snippet" in cls or "result-snippet" in cls) and self._cur is not None and not self._ad:
            if not self._cur["snippet"]:
                self._grab, self._grab_depth = "snippet", 0
                if tag == "a" and not self._cur["url"]:
                    self._cur["url"] = unwrap(a.get("href", ""))

    def handle_endtag(self, tag):
        if self._grab and tag not in _VOID:
            if self._grab_depth == 0:
                self._grab = None
            else:
                self._grab_depth -= 1
        if tag == "div":
            if self._result_depth is not None and self._depth == self._result_depth:
                self._result_depth = None
                self._ad = False
            self._depth -= 1

    def handle_data(self, data):
        if self._grab and self._cur is not None:
            self._cur[self._grab] += data


def parse_results(html: str, max_results: int = 8) -> list[dict]:
    """Return up to ``max_results`` organic results as {title, url, snippet}."""
    p = _DDGParser()
    p.feed(html or "")
    p.close()
    out: list[dict] = []
    seen: set[str] = set()
    for r in p.results:
        title = " ".join(r["title"].split())
        url = r["url"].strip()
        snippet = " ".join(r["snippet"].split())
        if not title or not url or url in seen:
            continue
        if urlsplit(url).scheme not in ("http", "https"):
            continue
        seen.add(url)
        out.append({"title": title, "url": url, "snippet": snippet})
        if len(out) >= max_results:
            break
    return out


def looks_blocked(html: str) -> bool:
    low = (html or "").lower()
    return any(m in low for m in ANOMALY_MARKERS)


def format_results(query: str, results: list[dict]) -> str:
    if not results:
        return f'No results for "{query}".'
    lines = [f'Top {len(results)} results for "{query}":']
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r['title']}\n   {r['url']}\n   {r['snippet']}".rstrip())
    return "\n".join(lines)


def search_url(query: str, *, lite: bool = False) -> str:
    return (LITE_ENDPOINT if lite else HTML_ENDPOINT).format(q=quote_plus(query))


async def search(session: Any, query: str, *, max_results: int = 8, endpoint: str | None = None) -> dict:
    """Run a query in a background tab of the session's browser and parse the results.

    ``endpoint`` (a format string with ``{q}``) is for tests and evals; it must be
    reachable under the session's domain policy.
    """
    url = (endpoint or HTML_ENDPOINT).format(q=quote_plus(query))
    t0 = time.monotonic()
    html, status, final = await session.fetch_page_html(url)
    if looks_blocked(html):
        return {"query": query, "url": final, "results": [], "blocked": True, "status": status,
                "elapsed_s": round(time.monotonic() - t0, 2)}
    results = parse_results(html, max_results)
    return {"query": query, "url": final, "results": results, "blocked": False, "status": status,
            "elapsed_s": round(time.monotonic() - t0, 2)}


__all__ = ["parse_results", "unwrap", "format_results", "search", "search_url", "looks_blocked",
           "HTML_ENDPOINT", "LITE_ENDPOINT"]
