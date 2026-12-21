"""web_search parsing against DuckDuckGo-style markup written for this test (no real network),
plus the tool end to end against a local copy served on 127.0.0.1."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from browser_testsite import CHROMIUM_OK, Site, make_cfg, page

from timmy_core.browser.search import format_results, looks_blocked, parse_results, unwrap
from timmy_core.tools.base import ToolContext
from timmy_core.tools.browser import WebSearch

DDG_HTML = """<!DOCTYPE html><html><head><title>snail speed at DuckDuckGo</title></head><body>
<div class="serp__results"><div id="links" class="results">
 <div class="result results_links results_links_deep result--ad">
  <div class="links_main links_deep result__body">
   <h2 class="result__title"><a rel="nofollow" class="result__a"
      href="https://duckduckgo.com/y.js?ad_domain=ads.example&amp;u3=x">Buy racing snails</a></h2>
   <a class="result__snippet" href="https://duckduckgo.com/y.js?x=1">Sponsored snails, fast delivery.</a>
  </div>
 </div>
 <div class="result results_links results_links_deep web-result ">
  <div class="links_main links_deep result__body">
   <h2 class="result__title"><a rel="nofollow" class="result__a"
      href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FSnail&amp;rut=abc">Snail - <b>Wikipedia</b></a></h2>
   <div class="result__extras"><div class="result__extras__url">
     <a class="result__url" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FSnail">en.wikipedia.org/wiki/Snail</a>
   </div></div>
   <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fen.wikipedia.org%2Fwiki%2FSnail">A <b>snail</b> is
     a shelled gastropod.<br>Most move about 1 mm per second.</a>
   <div class="clear"></div>
  </div>
 </div>
 <div class="result results_links results_links_deep web-result ">
  <div class="links_main links_deep result__body">
   <h2 class="result__title"><a rel="nofollow" class="result__a" href="https://example.org/snails?a=1&amp;b=2">How fast
     are <b>snails</b>?</a></h2>
   <a class="result__snippet" href="https://example.org/snails">Garden snails reach 0.03 mph &amp; rest a lot.</a>
  </div>
 </div>
 <div class="result results_links results_links_deep web-result ">
  <div class="links_main links_deep result__body">
   <h2 class="result__title"><a rel="nofollow" class="result__a" href="https://example.org/snails?a=1&amp;b=2">Duplicate</a></h2>
  </div>
 </div>
 <div class="nav-link"><form action="/html/" method="post"><input type="submit" class="btn" value="Next"></form></div>
</div></div></body></html>"""

DDG_LITE = """<html><body><table border="0">
<tr><td valign="top">1.&nbsp;</td><td><a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2F&amp;rut=x"
 class='result-link'>Example Domain</a></td></tr>
<tr><td>&nbsp;</td><td class='result-snippet'>This domain is for use in <b>examples</b>.</td></tr>
<tr><td>&nbsp;</td><td><span class='link-text'>example.com</span></td></tr>
<tr><td valign="top">2.&nbsp;</td><td><a rel="nofollow" href="https://www.iana.org/help/example-domains"
 class='result-link'>Example Domains - IANA</a></td></tr>
<tr><td>&nbsp;</td><td class='result-snippet'>Reserved domains for documentation.</td></tr>
</table></body></html>"""

ANOMALY = """<html><body><div class="anomaly-modal__title">Unfortunately, bots use DuckDuckGo too.</div>
<form id="challenge-form"></form></body></html>"""


def test_parse_html_results():
    res = parse_results(DDG_HTML)
    assert [r["url"] for r in res] == ["https://en.wikipedia.org/wiki/Snail", "https://example.org/snails?a=1&b=2"]
    assert res[0]["title"] == "Snail - Wikipedia"
    assert res[0]["snippet"] == "A snail is a shelled gastropod.Most move about 1 mm per second."
    assert res[1]["snippet"] == "Garden snails reach 0.03 mph & rest a lot."
    assert all("Sponsored" not in r["snippet"] for r in res)      # the ad is skipped
    assert len(parse_results(DDG_HTML, max_results=1)) == 1


def test_parse_lite_results():
    res = parse_results(DDG_LITE)
    assert [(r["title"], r["url"]) for r in res] == [("Example Domain", "https://example.com/"),
                                                     ("Example Domains - IANA", "https://www.iana.org/help/example-domains")]
    assert res[0]["snippet"] == "This domain is for use in examples."


def test_unwrap_and_blocked_and_format():
    assert unwrap("//duckduckgo.com/l/?uddg=https%3A%2F%2Fa.example%2Fx%3Fy%3D1&rut=z") == "https://a.example/x?y=1"
    assert unwrap("https://b.example/") == "https://b.example/"
    assert looks_blocked(ANOMALY) and not looks_blocked(DDG_HTML)
    out = format_results("snail speed", parse_results(DDG_HTML))
    assert out.startswith('Top 2 results for "snail speed":')
    assert "1. Snail - Wikipedia\n   https://en.wikipedia.org/wiki/Snail\n   A snail" in out
    assert format_results("x", []) == 'No results for "x".'


@pytest.mark.skipif(not CHROMIUM_OK, reason="Timmy's Chromium isn't installed")
async def test_web_search_tool_against_local_copy(tmp_path: Path):
    page("/ddg-html/", DDG_HTML)
    page("/ddg-block/", ANOMALY)
    site = Site()
    cfg = make_cfg(tmp_path, search_min_interval_s=0.5)
    ctx = ToolContext(cfg=cfg, policy=None, audit=None, workspace=tmp_path / "ws",
                      extras={"browser_profile": tmp_path / "profile",
                              "search_endpoint": site.url("/ddg-html/?q={q}")})
    tool = WebSearch()
    try:
        t0 = time.monotonic()
        r = await tool.run({"query": "snail speed"}, ctx)
        assert r.ok and r.untrusted and r.source.startswith(site.base)
        assert [x["url"] for x in r.data["results"]][0] == "https://en.wikipedia.org/wiki/Snail"
        assert "Snail - Wikipedia" in r.output
        s = ctx.extras["browser"]
        assert len(s.context.pages) == 1                         # the search tab was closed
        r2 = await tool.run({"query": "snail speed 2"}, ctx)
        assert r2.ok and time.monotonic() - t0 >= 0.5           # one query per interval
        ctx.extras["search_endpoint"] = site.url("/ddg-block/?q={q}")
        r3 = await tool.run({"query": "blocked"}, ctx)
        assert not r3.ok and r3.data["needs_user"]["kind"] in ("bot_wall", "captcha")
        assert r3.output.startswith("Paused: ")
    finally:
        await ctx.extras["browser"].close()
        site.stop()
