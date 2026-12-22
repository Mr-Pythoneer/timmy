"""Pure-function tests for the browser module: snapshot rendering, chunking, challenge
classification and the URL guard. No browser, no network."""
from __future__ import annotations

from pathlib import Path

import pytest

from browser_testsite import make_cfg

from timmy_core.browser.challenge import classify
from timmy_core.browser.session import is_local_host, url_problem
from timmy_core.browser.snapshot import chunk_text, paginate, part_footer, render
from timmy_core.safety.policy import Policy

TREE = [{"role": "generic", "ref": "e1", "children": [
    {"role": "heading", "name": "Checkout", "level": 1, "ref": "e2"},
    {"role": "paragraph", "ref": "e3", "children": ["Read the ", {"role": "link", "name": "terms", "ref": "e4",
                                                                   "url": "/terms", "cursor": "pointer"}, "."]},
    {"role": "form", "name": "Payment", "ref": "e5", "children": [
        {"role": "generic", "ref": "e6", "children": ["Email", {"role": "textbox", "name": "Email", "ref": "e7",
                                                                "text": "a@b.c"}]},
        {"role": "textbox", "name": "Password", "ref": "e8"},
        {"role": "combobox", "name": "Country", "ref": "e9", "children": [
            {"role": "option", "name": "France"}, {"role": "option", "name": "Japan", "selected": True}]},
        {"role": "checkbox", "name": "Remember me", "checked": False, "ref": "e10"},
        {"role": "button", "name": "Place order", "ref": "e11"},
    ]},
    {"role": "table", "ref": "e12", "children": [
        {"role": "row", "ref": "e13", "children": [{"role": "columnheader", "name": "Name", "ref": "e14",
                                                    "cursor": "pointer"},
                                                   {"role": "columnheader", "name": "Price", "ref": "e15"}]},
        {"role": "row", "ref": "e16", "children": [{"role": "cell", "name": "Snail", "ref": "e17"},
                                                   {"role": "cell", "name": "$3", "ref": "e18"}]}]},
    {"role": "img", "name": "chart of sales", "ref": "e19"},
]}]


def test_render_compact_lines_and_refs():
    r = render(TREE, secrets={"e8": "password"})
    text = "\n".join(r.lines)
    assert "# Checkout" in text
    assert 'Read the [e4 link "terms" → /terms] .' in text or 'Read the [e4 link "terms" → /terms]' in text
    assert 'e7 textbox "Email" [value=a@b.c]' in text
    assert "Email\n" not in text                               # label text folded into the control
    assert "e8 textbox \"Password\" [password: Timmy won't type here]" in text
    assert 'e9 combobox "Country" [value=Japan] [options: France, Japan]' in text
    assert 'e10 checkbox "Remember me" [unchecked]' in text
    assert 'e11 button "Place order"' in text
    assert '[e14 columnheader "Name"]' in text                  # clickable header keeps its ref
    assert "Snail | $3" in text
    assert 'img "chart of sales"' in text
    assert r.refs["e11"].describe() == 'button "Place order" in form "Payment"'
    assert r.refs["e8"].secret == "password"
    assert r.interactive_count == 7                             # e4 e7 e8 e9 e10 e11 e14 (not e15)
    assert "e15" in r.refs and not r.refs["e15"].interactive


def test_paginate_and_footer():
    lines = [f"line {i} " + "x" * 50 for i in range(100)]
    parts = paginate(lines, 1000)
    assert len(parts) > 1
    assert all(sum(len(l) + 1 for l in p) <= 1000 for p in parts)
    assert sum(len(p) for p in parts) == 100
    assert part_footer(1, 3, "browser_snapshot") == "[part 1/3, ask for part=2: browser_snapshot(part=2)]"
    assert part_footer(1, 1, "x") == ""


def test_chunk_text_respects_cap():
    text = "\n\n".join(("word " * 80).strip() for _ in range(20))
    chunks = chunk_text(text, 1000)
    assert len(chunks) > 1 and all(len(c) <= 1000 for c in chunks)
    assert "".join(chunks).replace("\n", "").replace(" ", "") == text.replace("\n", "").replace(" ", "")
    one_line = "a" * 5000
    assert all(len(c) <= 1000 for c in chunk_text(one_line, 1000))


def test_classify_signals():
    assert classify(headers={"CF-Mitigated": "challenge"})["kind"] == "bot_wall"
    assert classify(frames=[{"src": "https://newassets.hcaptcha.com/x", "visible": True}])["kind"] == "captcha"
    assert classify(text="Please verify you are human")["kind"] == "captcha"
    assert classify(password_inputs=1)["kind"] == "login"
    assert classify(text="hello") is None
    # invisible reCAPTCHA v3 on a long ordinary page is not a challenge
    article = "Long article text. " * 400
    assert classify(scripts=["https://www.google.com/recaptcha/api.js"], text=article) is None
    # a phrase deep inside a long article is not a challenge either
    assert classify(text=article + " are you a robot? asked the essay") is None
    # but a provider script on a short interstitial is
    assert classify(scripts=["https://www.google.com/recaptcha/api.js"], text="One moment")["kind"] == "captcha"


def test_url_guard(tmp_path: Path):
    cfg = make_cfg(tmp_path, strict_allowlist=False)
    cfg.data["safety"]["domains"]["deny"] = ["evil.example", "*.tracker.test"]
    ws = tmp_path / "ws"
    ws.mkdir()
    assert url_problem("https://example.com/x", cfg) is None
    assert url_problem("http://127.0.0.1:8000/", cfg) is None                      # allow-listed
    assert "local-network" in url_problem("http://localhost:3000/", cfg)
    assert "local-network" in url_problem("http://192.168.1.1/", cfg)
    assert "local-network" in url_problem("http://169.254.169.254/latest", cfg)
    assert "local-network" in url_problem("http://printer.local/", cfg)
    assert "local-network" in url_problem("http://[::1]/", cfg)
    assert "local-network" in url_problem("http://167772161/", cfg)                # 10.0.0.1 as an integer
    assert url_problem("http://2130706433/", cfg) is None                          # the allow-listed 127.0.0.1
    assert "deny list" in url_problem("https://www.evil.example/", cfg)
    assert "deny list" in url_problem("https://a.tracker.test/", cfg)
    assert "blocked" in url_problem("javascript:alert(1)", cfg)
    assert url_problem("file:///etc/passwd", cfg, workspace=ws)
    assert url_problem((ws / "a.html").as_uri(), cfg, workspace=ws) is None
    assert url_problem("about:blank", cfg) is None
    strict = make_cfg(tmp_path)
    assert "allow list" in url_problem("https://example.com/", strict)
    assert is_local_host("10.1.2.3") and is_local_host("100.64.0.1") and not is_local_host("8.8.8.8")


def test_off_switch_shows_unchecked():
    """Playwright's ai snapshot omits "checked" for an off switch/checkbox; the model must still see the state
    (found by web eval n16: the agent toggled a switch off, couldn't tell, and toggled it back on)."""
    tree = {"role": "main", "children": [
        {"role": "switch", "name": "Email notifications", "checked": True, "ref": "e12"},
        {"role": "switch", "name": "Dark mode", "ref": "e16"},
        {"role": "checkbox", "name": "Remember me", "ref": "e17"},
    ]}
    text = "\n".join(render(tree).lines) if hasattr(render(tree), "lines") else str(render(tree))
    assert 'switch "Email notifications"' in text and "checked" in text
    line_dark = next(l for l in text.splitlines() if "Dark mode" in l)
    line_rem = next(l for l in text.splitlines() if "Remember me" in l)
    assert "unchecked" in line_dark and "unchecked" in line_rem


HOSTS = ["example.com", "127.0.0.1", "127.0.0.1.nip.io", "app.localtest.me", "router", "nas.local", "10.0.0.1",
         "192-168-1-1.example.com", "8.8.8.8", "2130706433", "0x7f.1", "127.1", "[::1]", "[fd00::1]",
         "[::ffff:10.0.0.1]", "[2606:4700::1111]", "169.254.169.254", "100.64.0.1", "1.2.3.4.5", "%31%30.0.0.1",
         "\uff11\uff10.0.0.1", "user@10.0.0.1", "example.com\\@10.0.0.1", "ok.example", "sub.ok.example",
         "a.wild.example", "evil.example", "www.evil.example", "localhost", "example.com.", "10.0.0.1."]


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("port", ["", ":8080"])
@pytest.mark.parametrize("block_local", [True, False])
def test_url_guard_agrees_with_the_policy(tmp_path: Path, scheme, port, block_local):
    """What the browser refuses and what the policy refuses are the same addresses."""
    cfg = make_cfg(tmp_path, strict_allowlist=False)
    cfg.data["safety"]["domains"] = {"allow": ["ok.example", "*.wild.example", "10.0.0.1:8080", "evil.example"],
                                     "deny": ["evil.example"], "block_local_network": block_local}
    policy = Policy(cfg, workspace=tmp_path)
    for h in HOSTS:
        url = f"{scheme}://{h}{port}/x"
        assert (url_problem(url, cfg) is not None) == policy.web_url_finding(url).blocked, url
        assert (url_problem(url.replace("http", "ws", 1), cfg) is None) == (url_problem(url, cfg) is None), url


def test_url_guard_blocks_names_that_point_home(tmp_path: Path):
    cfg = make_cfg(tmp_path, strict_allowlist=False)
    for h in ("127.0.0.1.nip.io", "localtest.me", "x.localtest.me", "router", "10-0-0-1.example.com"):
        assert url_problem(f"http://{h}/", cfg), h
        assert is_local_host(h), h
    assert url_problem("file://other-mac/x", cfg, workspace=tmp_path)
