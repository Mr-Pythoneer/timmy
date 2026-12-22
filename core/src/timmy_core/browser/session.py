"""BrowserSession: Timmy's own Chromium (Playwright), one per agent session.

Contract: docs/phase3-contracts.md, "BrowserSession".

- Lazy: nothing launches until the first call; it closes itself after
  ``browser.idle_close_s`` (default 300) without use.
- Own persistent profile (``<home>/browser`` unless ``profile_dir`` is given).
  Never the user's Chrome/Safari/Zen profiles.
- No stealth: no automation-hiding flags, no user-agent changes. Playwright's
  own launch arguments are used as they are.
- Headed with the window parked (launched at -32000,-32000, then minimised,
  because macOS clamps off-screen windows back onto a display), so a takeover
  can show it; or
  headless (``browser.headless: true``, tests and evals), where takeover is
  simulated and reported through ``on_event``.
- Site permissions: none granted, dialogs dismissed (and reported), downloads
  the page starts are refused (``accept_downloads=False``); ``download()``
  fetches a URL itself, into ``<workspace>/downloads``, and is only called after
  the policy and the user said yes.
- Pages can't reach this machine or the local network (unless a host is in
  ``safety.domains.allow``), nor deny-listed domains. This backs up the policy's
  ``web.*`` rules, which only see the URL the model asked for. Two layers:
  - the route guard (``_route``) aborts a request by its first URL, and is the
    only check on ``file://``. Playwright does NOT call it for redirected requests,
    WebSockets, shared workers, WebTransport or WebRTC.
  - every connection leaves through the session's own filtering proxy
    (``netproxy.py``), which applies the same host rule to each one, whatever
    caused it, and to the addresses the name resolves to. ``NETWORK_ARGS`` closes
    the ways around a proxy.
- Rate limits: ``browser.max_actions_per_min`` (40) and
  ``browser.max_nav_per_site_per_min`` (10).

Refs come from ``page.aria_snapshot_json(mode="ai")`` and resolve with
``page.get_by_ref`` (both exist in the installed playwright 1.66.1). They are
valid until the next snapshot or navigation; anything else is a ``StaleRef``.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from ..safety.policy import (_WEB_SCHEMES, _domain_entry, _entry_matches, _host_norm, _local_reason, _parse_web_url,
                             _Url)
from . import challenge as _challenge
from . import extract as _extract
from .netproxy import FilterProxy, Refused
from .snapshot import Rendered, RefInfo, chunk_text, paginate, part_footer, render, text_refs

DEFAULT_BROWSERS_PATH = "~/.timmy/ms-playwright"
PARK_POS = (-32000, -32000)
WINDOW_SIZE = (1280, 900)
SHOW_BOUNDS = {"left": 80, "top": 60, "width": 1280, "height": 900}

# What a proxy setting alone leaves open (measured on Chromium 161, tests/test_browser_network.py):
# - WebRTC sends its own UDP to any address a page names. The full browser reads the first flag, the
#   headless shell only the second.
# - Chromium's own name lookups. With the rule it resolves nothing but the proxy, and since the rule also
#   covers IP addresses, a connection that skipped the proxy would fail instead of getting out.
NETWORK_ARGS = ("--webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1")

REF_RE = re.compile(r"^(?:\[?ref=)?(f\d+e\d+|e\d+)\]?$")

# what makes an <input> a secret field (password, one-time code, card number)
TOGGLES = {"switch", "checkbox", "menuitemcheckbox"}
TOGGLE_JS = """e => {
  const a = e.getAttribute("aria-checked");
  if (a) return {true: "on", false: "off"}[a] || null;
  return typeof e.checked === "boolean" && e.type !== "radio" ? (e.checked ? "on" : "off") : null;
}"""

SECRET_FIELD_JS = r"""(e) => {
  if (!e || !e.getAttribute) return null;
  const t = (e.getAttribute('type') || '').toLowerCase();
  const ac = (e.getAttribute('autocomplete') || '').toLowerCase();
  const n = ((e.getAttribute('name') || '') + ' ' + (e.id || '')).toLowerCase();
  if (t === 'password' || ac.includes('password')) return 'password';
  if (ac.includes('one-time-code') || /(^|[^a-z])(otp|totp|2fa|one.?time.?code|verification.?code)([^a-z]|$)/.test(n)) return 'one-time code';
  if (/\bcc-(number|csc|exp)/.test(ac) || /(card.?num|cc.?num|cvv|cvc|security.?code)/.test(n)) return 'card';
  return null;
}"""
COUNT_SECRET_JS = "() => { const f = " + SECRET_FIELD_JS + "; let n = 0; " \
                  "for (const e of document.querySelectorAll('input')) if (f(e)) n++; return n; }"

KEY_ALIASES = {"enter": "Enter", "return": "Enter", "esc": "Escape", "escape": "Escape", "tab": "Tab",
               "space": "Space", "backspace": "Backspace", "delete": "Delete", "up": "ArrowUp",
               "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight", "home": "Home", "end": "End",
               "pageup": "PageUp", "pagedown": "PageDown", "cmd": "Meta", "command": "Meta", "ctrl": "Control",
               "control": "Control", "alt": "Alt", "option": "Alt", "shift": "Shift", "meta": "Meta"}


# ---------------------------------------------------------------- errors

class BrowserError(Exception):
    code = "browser_error"


class StaleRef(BrowserError):
    code = "stale_ref"


class Blocked(BrowserError):
    code = "blocked"


class RateLimited(BrowserError):
    code = "rate_limited"

    def __init__(self, msg: str, retry_after: float):
        super().__init__(msg)
        self.retry_after = retry_after


class TakeoverActive(BrowserError):
    code = "takeover_active"


class SecretField(BrowserError):
    code = "secret_field"


class BrowserUnavailable(BrowserError):
    code = "unavailable"


# ---------------------------------------------------------------- config helpers

def _data(cfg: Any) -> dict:
    return getattr(cfg, "data", None) or (cfg if isinstance(cfg, dict) else {}) or {}


def browser_cfg(cfg: Any) -> dict:
    return _data(cfg).get("browser") or {}


def domains_cfg(cfg: Any) -> dict:
    return (_data(cfg).get("safety") or {}).get("domains") or {}


def _home(cfg: Any) -> Path:
    try:
        return Path(cfg.home)
    except Exception:
        return Path("~/.timmy").expanduser()


def _expand(p: Any) -> Path:
    return Path(os.path.expandvars(str(p))).expanduser()


# ---------------------------------------------------------------- URL guard

def is_local_host(host: str) -> bool:
    h = _host_norm((host or "").strip("[]"))
    return bool(h) and _local_reason(h) is not None


def host_verdict(u: _Url, cfg: Any) -> tuple[str | None, bool]:
    """(why Timmy's browser must not connect to this host or None, may its name resolve to a local address).

    The same rule, in the same order, as ``Policy.web_url_finding``, plus ``browser.strict_allowlist``."""
    d = domains_cfg(cfg)

    def listed(key: str, *, subdomains: bool) -> bool:
        return any(_entry_matches(e, u, subdomains=subdomains) for e in map(_domain_entry, d.get(key) or []) if e)

    if listed("deny", subdomains=True):
        return f"{u.host} is on the deny list", False
    if listed("allow", subdomains=False):
        return None, True
    if browser_cfg(cfg).get("strict_allowlist"):
        return f"{u.host} is not on the allow list (strict mode)", False
    if not d.get("block_local_network", True):
        return None, True
    return _local_reason(u.host), False


def url_problem(url: str, cfg: Any, *, workspace: Path | None = None) -> str | None:
    """Why Timmy's browser must not load ``url`` (None when it may)."""
    try:
        sp = urlsplit(url)
    except ValueError:
        return "the URL can't be parsed"
    scheme = (sp.scheme or "").lower()
    if scheme in ("about", "data", "blob"):
        return None
    if scheme == "file":
        if workspace is None or sp.netloc not in ("", "localhost"):
            return "file:// pages are blocked"
        try:
            p = Path(unquote(sp.path)).resolve()
            ws = Path(workspace).resolve()
        except Exception:
            return "file:// pages are blocked"
        if p == ws or ws in p.parents:
            return None
        return "file:// pages outside the workspace are blocked"
    u = _parse_web_url(re.sub(r"^(\s*)ws(s?):", r"\1http\2:", url, flags=re.I))      # ws(s): follows the http(s) rules
    if isinstance(u, str):
        return u
    if u.scheme not in _WEB_SCHEMES:
        return f"{u.scheme}: URLs are blocked"
    return host_verdict(u, cfg)[0]


# ---------------------------------------------------------------- rate limiting

class _Window:
    def __init__(self, limit: int, per_s: float = 60.0):
        self.limit, self.per_s = max(1, int(limit)), per_s
        self.hits: deque[float] = deque()

    def wait(self, now: float) -> float:
        while self.hits and now - self.hits[0] >= self.per_s:
            self.hits.popleft()
        if len(self.hits) < self.limit:
            return 0.0
        return self.per_s - (now - self.hits[0])

    def add(self, now: float) -> None:
        self.hits.append(now)


# ---------------------------------------------------------------- the session

class BrowserSession:
    def __init__(self, cfg: Any, *, profile_dir: Path | None = None, headless: bool | None = None,
                 on_frame: Callable[[bytes, dict], None] | None = None,
                 on_event: Callable[[str, dict], None] | None = None,
                 workspace: Path | None = None, shots_dir: Path | None = None):
        self.cfg = cfg
        b = browser_cfg(cfg)
        self.bcfg = b
        self.profile_dir = Path(profile_dir) if profile_dir else _home(cfg) / "browser"
        self.headless = bool(b.get("headless", False)) if headless is None else bool(headless)
        self.on_frame = on_frame
        self.on_event = on_event
        self.workspace = Path(workspace) if workspace else None
        self._shots_dir = Path(shots_dir) if shots_dir else None
        self.idle_close_s = float(b.get("idle_close_s", 300))
        self.nav_timeout_ms = float(b.get("nav_timeout_s", 20)) * 1000
        self.action_timeout_ms = float(b.get("action_timeout_s", 8)) * 1000
        self.max_wait_s = float(b.get("rate_limit_max_wait_s", 8))
        self.search_interval_s = float(b.get("search_min_interval_s", 5))
        self.max_download_bytes = int(float(b.get("max_download_mb", 200)) * 1024 * 1024)
        self.every_nth_frame = int(b.get("screencast_every_nth_frame", 2))
        self._actions = _Window(int(b.get("max_actions_per_min", 40)))
        self._per_site: dict[str, _Window] = {}
        self._nav_limit = int(b.get("max_nav_per_site_per_min", 10))

        self._pw: Any = None
        self._context: Any = None
        self._active: Any = None
        self._lock = asyncio.Lock()
        self._idle_task: asyncio.Task | None = None
        self._last_used = time.monotonic()
        self._last_search = 0.0

        self._refs: dict[str, RefInfo] = {}
        self._refs_page: Any = None
        self._snap: dict | None = None       # cached snapshot (lines, url, title, ts)
        self._read_cache: dict | None = None
        self._notes: list[str] = []
        self._cdp: dict[int, Any] = {}
        self._screencast_page: Any = None
        self._ack: tuple[str, str] | None = None  # (url, kind) the user already handled
        self._quiet_new_page = False
        self.takeover_active = False
        self.takeover_reason = ""
        self.takeover_by = ""                       # "agent" (a login/CAPTCHA wall) or "user" (the panel's Take over)
        self._handed_back: asyncio.Event | None = None
        self.user_takeover_timeout_s = float(b.get("takeover_timeout_s", 600))
        self._last_page_event = 0.0
        self.launch_s: float | None = None
        self.frames_sent = 0
        self.blocked_requests: list[tuple[str, str]] = []
        self._proxy: FilterProxy | None = None
        self._nav_failure: tuple[str, Exception] | None = None   # last page load the proxy didn't connect

    # ------------------------------------------------------------ plumbing
    @property
    def is_open(self) -> bool:
        return self._context is not None

    @property
    def context(self) -> Any:
        return self._context

    @property
    def page(self) -> Any:
        return self._active

    def _emit(self, kind: str, data: dict) -> None:
        if self.on_event:
            try:
                self.on_event(kind, data)
            except Exception:
                pass

    def _note(self, text: str) -> None:
        if text not in self._notes:
            self._notes.append(text)

    def pop_notes(self) -> list[str]:
        out, self._notes = self._notes, []
        return out

    def touch(self) -> None:
        self._last_used = time.monotonic()

    @property
    def shots_dir(self) -> Path:
        if self._shots_dir is not None:
            d = self._shots_dir
        else:
            try:
                d = Path(self.cfg.run_dir) / "shots"
            except Exception:
                d = _home(self.cfg) / "run" / "shots"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def url_problem(self, url: str) -> str | None:
        return url_problem(url, self.cfg, workspace=self.workspace)

    # ------------------------------------------------------------ lifecycle
    async def ensure(self) -> None:
        self.touch()
        if self._context is not None:
            return
        async with self._lock:
            if self._context is not None:
                return
            t0 = time.monotonic()
            os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH",
                                  str(_expand(self.bcfg.get("browsers_path", DEFAULT_BROWSERS_PATH))))
            try:
                from playwright.async_api import async_playwright
            except ImportError as e:  # pragma: no cover - dependency is declared
                raise BrowserUnavailable("playwright isn't installed in Timmy's environment") from e
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.profile_dir, 0o700)
            except OSError:
                pass
            args: list[str] = list(NETWORK_ARGS)
            kw: dict[str, Any] = {}
            if self.headless:
                kw["viewport"] = {"width": WINDOW_SIZE[0], "height": WINDOW_SIZE[1]}
            else:
                args += [f"--window-position={PARK_POS[0]},{PARK_POS[1]}",
                         f"--window-size={WINDOW_SIZE[0]},{WINDOW_SIZE[1]}"]
                kw["no_viewport"] = True
            proxy = FilterProxy(self._proxy_check, on_refused=self._on_refused)
            await proxy.start()
            pw = None
            try:
                pw = await async_playwright().start()
                ctx = await pw.chromium.launch_persistent_context(
                    str(self.profile_dir), headless=self.headless, args=args, accept_downloads=False,
                    permissions=[], service_workers="block", timeout=30000,
                    proxy={"server": proxy.server, "username": proxy.username, "password": proxy.password}, **kw)
            except BaseException as e:
                proxy.stop()
                if pw is not None:
                    await pw.stop()
                if not isinstance(e, Exception):
                    raise
                msg = str(e)
                if "Executable doesn't exist" in msg or "playwright install" in msg:
                    raise BrowserUnavailable(
                        "Timmy's Chromium isn't installed where PLAYWRIGHT_BROWSERS_PATH points "
                        f"({os.environ.get('PLAYWRIGHT_BROWSERS_PATH')}). Nothing was downloaded.") from e
                raise BrowserUnavailable(f"the browser didn't start: {msg.splitlines()[0][:200]}") from e
            self._pw, self._context, self._proxy = pw, ctx, proxy
            ctx.set_default_timeout(self.action_timeout_ms)
            ctx.set_default_navigation_timeout(self.nav_timeout_ms)
            await ctx.route("**/*", self._route)
            ctx.on("page", self._on_new_page)
            ctx.on("close", lambda *_: self._on_context_closed())
            ctx.on("requestfailed", self._on_request_failed)
            for p in ctx.pages:
                self._wire(p)
            self._active = ctx.pages[0] if ctx.pages else await ctx.new_page()
            if not self.headless:
                try:
                    await self._park_window()
                except Exception as e:
                    self._emit("error", {"where": "park_window", "error": repr(e)})
            if self.on_frame:
                await self._start_screencast(self._active)
            self.launch_s = round(time.monotonic() - t0, 3)
            self.touch()
            self._idle_task = asyncio.get_running_loop().create_task(self._idle_loop())
            self._emit("browser_launched", {"headless": self.headless, "profile": str(self.profile_dir),
                                            "launch_s": self.launch_s})

    def _stop_proxy(self) -> None:
        proxy, self._proxy = self._proxy, None
        if proxy is not None:
            proxy.stop()

    def _on_context_closed(self) -> None:
        self._stop_proxy()
        self._context = None
        self._active = None
        self._refs = {}
        self._snap = None

    async def close(self) -> None:
        async with self._lock:
            task, self._idle_task = self._idle_task, None
            if task and task is not asyncio.current_task():
                task.cancel()
            ctx, pw = self._context, self._pw
            self._context, self._pw, self._active = None, None, None
            self._refs, self._snap, self._read_cache = {}, None, None
            self._cdp.clear()
            self._screencast_page = None
            self.takeover_active = False
            if self._handed_back is not None:
                self._handed_back.set()
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:
                    pass
            self._stop_proxy()
            if pw is not None:
                try:
                    await pw.stop()
                except Exception:
                    pass
            if ctx is not None:
                self._emit("browser_closed", {})

    async def _idle_loop(self) -> None:
        try:
            while self._context is not None:
                left = self.idle_close_s - (time.monotonic() - self._last_used)
                if left <= 0:
                    if self.takeover_active:
                        await asyncio.sleep(min(self.idle_close_s, 30))
                        continue
                    self._emit("browser_idle_close", {"idle_s": self.idle_close_s})
                    self._idle_task = None
                    await self.close()
                    return
                await asyncio.sleep(min(left + 0.05, 30))
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------ events from Chromium
    def _wire(self, page: Any) -> None:
        page.on("dialog", self._on_dialog)
        page.on("download", self._on_download)
        page.on("framenavigated", lambda fr, p=page: self._on_nav(p, fr))
        page.on("close", lambda *_ , p=page: self._on_page_closed(p))

    def _on_new_page(self, page: Any) -> None:
        self._wire(page)
        if self._quiet_new_page:
            return
        # a popup or target=_blank opened from the page the agent is using: follow it
        self._active = page
        self._invalidate()
        self._note(f"A new tab opened ({page.url or 'loading'}); it is now the active tab.")
        self._emit("tab_opened", {"url": page.url})
        if self.on_frame:
            asyncio.get_running_loop().create_task(self._start_screencast(page))

    def _on_page_closed(self, page: Any) -> None:
        self._cdp.pop(id(page), None)
        if self._screencast_page is page:
            self._screencast_page = None
        if self._active is page and self._context is not None:
            pages = [p for p in self._context.pages if p is not page]
            self._active = pages[-1] if pages else None
            self._invalidate()
            if self._active is not None and self.on_frame:
                asyncio.get_running_loop().create_task(self._start_screencast(self._active))

    def _on_nav(self, page: Any, frame: Any) -> None:
        try:
            main = frame == page.main_frame
        except Exception:
            main = False
        if main and page is self._refs_page:
            self._invalidate()
        if main and page is self._active and time.monotonic() - self._last_page_event >= 0.5:
            self._last_page_event = time.monotonic()
            self._emit("page", {"url": page.url})          # the panel's address bar (≤ 2/s)

    async def _on_dialog(self, dialog: Any) -> None:
        kind, msg = dialog.type, (dialog.message or "")[:200]
        try:
            await dialog.dismiss()
        except Exception:
            pass
        self._note(f'The page showed a dialog ({kind}): "{msg}". Timmy dismissed it.')
        self._emit("dialog", {"type": kind, "message": msg})

    def _on_download(self, download: Any) -> None:
        url, name = download.url, download.suggested_filename
        self._note(f'The page tried to download "{name}" ({url}); Timmy refused it. '
                   f"Use browser_download if the user wants that file.")
        self._emit("download_refused", {"url": url, "filename": name})

    async def _route(self, route: Any) -> None:
        req = route.request
        problem = self.url_problem(req.url)
        if problem:
            self.blocked_requests.append((req.url, problem))
            if req.resource_type == "document":
                self._note(f"Blocked loading {req.url[:120]}: {problem}.")
            self._emit("request_blocked", {"url": req.url, "reason": problem, "type": req.resource_type})
            try:
                await route.abort("blockedbyclient")
            except Exception:
                pass
            return
        try:
            await route.continue_()
        except Exception:
            pass

    def _proxy_check(self, scheme: str, host: str, port: int) -> tuple[str | None, bool]:
        return host_verdict(_Url(scheme, _host_norm(host), port, ""), self.cfg)

    def _on_refused(self, url: str, reason: str) -> None:
        self.blocked_requests.append((url, reason))
        self._emit("request_blocked", {"url": url, "reason": reason, "type": "connection"})

    def _proxy_failure(self, url: str) -> Exception | None:
        """Why the proxy didn't connect to ``url``'s host the last time, if it didn't."""
        try:
            sp = urlsplit(url)
            key = (sp.hostname or "", sp.port or (443 if sp.scheme == "https" else 80))
        except ValueError:
            return None
        return self._proxy.failures.get(key) if self._proxy is not None else None

    def _on_request_failed(self, req: Any) -> None:
        """A page (or frame) load that died in the proxy: say why, Chromium only says "empty response"."""
        why = self._proxy_failure(req.url) if req.is_navigation_request() else None
        if why is None:
            return
        try:
            main = req.frame.parent_frame is None
        except Exception:                        # a new tab's first load has no frame yet
            main = True
        if main:
            where = f"it leads to {req.url[:120]}, and " if req.redirected_from is not None else ""
            self._nav_failure = (where, why)
        if isinstance(why, Refused):
            self._note(f"Blocked loading {req.url[:120]}: {why}.")

    # ------------------------------------------------------------ guards
    def _invalidate(self) -> None:
        self._refs = {}
        self._refs_page = None
        self._snap = None
        self._read_cache = None

    def _not_during_takeover(self) -> None:
        if self.takeover_active:
            raise TakeoverActive("The user has the browser right now (takeover). Wait for them to hand it back.")

    async def _wait_takeover(self) -> None:
        """During a takeover the user took from the panel, the agent's next browser action waits for the
        hand-back (Phase 7 contract §2), then carries on with fresh refs. Too long → TakeoverActive."""
        if not self.takeover_active:
            return
        ev = self._handed_back
        if self.takeover_by != "user" or ev is None:
            self._not_during_takeover()
            return
        try:
            await asyncio.wait_for(ev.wait(), self.user_takeover_timeout_s)
        except asyncio.TimeoutError:
            raise TakeoverActive("The user took over the browser and hasn't handed it back.") from None
        self._note("The user had the browser for a while and handed it back; the page may have changed. "
                   "Take a fresh snapshot before acting.")

    async def _gate(self, host: str | None = None) -> None:
        """Rate limits: wait a little, or refuse when the wait would be long."""
        self.touch()
        now = time.monotonic()
        wait = self._actions.wait(now)
        site = None
        if host:
            site = self._per_site.setdefault(host, _Window(self._nav_limit))
            wait = max(wait, site.wait(now))
        if wait > self.max_wait_s:
            what = f"loads of {host}" if site is not None and site.wait(now) == wait else "browser actions"
            raise RateLimited(f"Rate limit: too many {what} in the last minute. Try again in {wait:.0f} s.", wait)
        if wait > 0:
            await asyncio.sleep(wait)
        now = time.monotonic()
        self._actions.add(now)
        if site is not None:
            site.add(now)

    async def _page(self) -> Any:
        await self.ensure()
        if self._active is None or self._active.is_closed():
            pages = [p for p in self._context.pages if not p.is_closed()]
            self._active = pages[-1] if pages else await self._context.new_page()
        return self._active

    @staticmethod
    def norm_ref(ref: Any) -> str:
        r = str(ref or "").strip()
        m = REF_RE.match(r)
        return m.group(1) if m else r

    def ref_info(self, ref: Any) -> RefInfo | None:
        """What the last snapshot said about a ref (no browser call; usable from sync code)."""
        return self._refs.get(self.norm_ref(ref))

    async def _loc(self, ref: Any) -> tuple[Any, RefInfo]:
        r = self.norm_ref(ref)
        info = self._refs.get(r)
        page = self._active
        if info is None or self._refs_page is None or page is not self._refs_page or page.is_closed():
            raise StaleRef(f"Ref {r} is stale or unknown (the page changed since the last snapshot). "
                           f"Call browser_snapshot again for fresh refs.")
        loc = page.get_by_ref(r)
        try:
            n = await loc.count()
        except Exception:
            n = 0
        if n == 0:
            self._refs.pop(r, None)
            raise StaleRef(f"Ref {r} no longer exists on the page. Call browser_snapshot again for fresh refs.")
        return loc, info

    async def _settle(self, page: Any, url_before: str | None = None, *, quick: bool = False) -> None:
        await asyncio.sleep(0.05 if quick else 0.25)
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=self.nav_timeout_ms if
                                           (url_before and page.url != url_before) else 3000)
        except Exception:
            pass
        try:
            await page.wait_for_load_state("load", timeout=1500)
        except Exception:
            pass

    async def _check(self, page: Any, response: Any = None) -> dict | None:
        ch = await _challenge.detect(page, response)
        if ch is None:
            return None
        if self._ack and self._ack == (page.url, ch["kind"]) and ch["kind"] == "login":
            return None
        host = urlsplit(page.url).hostname or ""
        ch = {**ch, "url": page.url, "host": host}
        self._emit("needs_user", {"reason": f"{ch['kind']} on {host}", **ch})
        return ch

    async def _title(self, page: Any) -> str:
        try:
            return (await page.title())[:200]
        except Exception:
            return ""

    # ------------------------------------------------------------ navigation
    async def _goto(self, page: Any, url: str) -> Any:
        self._nav_failure = None
        error_page = asyncio.Event()

        def on_nav(frame: Any) -> None:
            if frame.url.startswith("chrome-error:"):
                error_page.set()
        page.on("framenavigated", on_nav)
        try:
            return await page.goto(url, wait_until="domcontentloaded", timeout=self.nav_timeout_ms)
        except Exception:
            if self._nav_failure is not None:
                # Chromium's error page arrives a moment later and would cancel the next load
                try:
                    await asyncio.wait_for(error_page.wait(), 1)
                except asyncio.TimeoutError:
                    pass
            raise
        finally:
            page.remove_listener("framenavigated", on_nav)

    async def open(self, url: str) -> dict:
        await self._wait_takeover()
        u = str(url).strip()
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", u):
            u = "https://" + u
        problem = self.url_problem(u)
        if problem:
            raise Blocked(f"Not opening {u}: {problem}.")
        await self._gate(urlsplit(u).hostname or "")
        page = await self._page()
        self._invalidate()
        try:
            resp = await self._goto(page, u)
        except Exception as e:
            msg = str(e).splitlines()[0][:200]
            if self._nav_failure is not None:
                where, why = self._nav_failure
                if isinstance(why, Refused):
                    raise Blocked(f"Not opening {u}: {where}{why}.") from e
                raise BrowserError(f"Couldn't open {u}: {where}{why}.") from e
            if "ERR_BLOCKED_BY_CLIENT" in msg:
                raise Blocked(f"Not opening {u}: {self.url_problem(u) or 'blocked by the domain policy'}.") from e
            raise BrowserError(f"Couldn't open {u}: {msg}") from e
        try:
            await page.wait_for_load_state("load", timeout=3000)
        except Exception:
            pass
        self._ack = None
        ch = await self._check(page, resp)
        return {"url": page.url, "title": await self._title(page), "status": resp.status if resp else None,
                "challenge": ch}

    async def back(self) -> dict:
        await self._wait_takeover()
        page = await self._page()
        await self._gate(None)
        self._invalidate()
        before = page.url
        resp = await page.go_back(wait_until="domcontentloaded", timeout=self.nav_timeout_ms)
        went = resp is not None or page.url != before
        ch = await self._check(page, resp) if went else None
        return {"url": page.url, "title": await self._title(page), "went_back": went, "challenge": ch}

    # ------------------------------------------------------------ looking
    async def _secret_refs(self, page: Any, tree: Any) -> dict[str, str]:
        n = 0
        for fr in page.frames:
            try:
                n += int(await fr.evaluate(COUNT_SECRET_JS) or 0)
            except Exception:
                pass
        if not n:
            return {}
        refs = text_refs(tree)

        async def kind(r: str) -> tuple[str, str | None]:
            try:
                return r, await page.get_by_ref(r).evaluate(SECRET_FIELD_JS, timeout=1500)
            except Exception:
                return r, None
        found = await asyncio.gather(*(kind(r) for r in refs[:200]))
        return {r: k for r, k in found if k}

    async def snapshot(self, *, max_chars: int = 6000, part: int = 1) -> dict:
        await self._wait_takeover()
        page = await self._page()
        part = max(1, int(part or 1))
        snap = self._snap
        fresh = not (part > 1 and snap and snap["page"] is page and snap["url"] == page.url
                     and snap["max_chars"] == max_chars)
        if fresh:
            await self._gate(None)
            t0 = time.monotonic()
            tree = await page.aria_snapshot_json(mode="ai", timeout=15000)
            secrets = await self._secret_refs(page, tree)
            rend: Rendered = render(tree, secrets=secrets)
            title = await self._title(page)
            header = f"Page: {title} — {page.url}"
            parts = paginate(rend.lines, max(400, max_chars - len(header) - 80))
            self._refs, self._refs_page = rend.refs, page
            snap = {"page": page, "url": page.url, "title": title, "header": header, "parts": parts,
                    "refs_count": rend.interactive_count, "max_chars": max_chars,
                    "elapsed_s": round(time.monotonic() - t0, 3), "secrets": secrets}
            self._snap = snap
        else:
            self.touch()
        total = len(snap["parts"])
        part = min(part, total)
        body = "\n".join(snap["parts"][part - 1])
        lines = [snap["header"], body]
        if snap["refs_count"] < 3:
            lines.append("(the snapshot is nearly empty; call look(question) to see the page)")
        foot = part_footer(part, total, "browser_snapshot")
        if foot:
            lines.append(foot)
        return {"url": snap["url"], "title": snap["title"], "text": "\n".join(l for l in lines if l),
                "parts": total, "part": part, "refs_count": snap["refs_count"],
                "elapsed_s": snap["elapsed_s"], "secret_fields": len(snap["secrets"])}

    async def read(self, ref: Any = None, *, part: int = 1, max_chars: int = 6000) -> dict:
        await self._wait_takeover()
        page = await self._page()
        part = max(1, int(part or 1))
        key = (id(page), page.url, self.norm_ref(ref) if ref else None, max_chars)
        rc = self._read_cache
        if not (part > 1 and rc and rc["key"] == key):
            await self._gate(None)
            if ref:
                loc, _info = await self._loc(ref)
                text = (await loc.inner_text(timeout=self.action_timeout_ms)).strip()
                method = "element"
            else:
                text, method = await _extract.page_main_text(page)
            rc = {"key": key, "chunks": chunk_text(text, max_chars) if text else [""], "method": method,
                  "chars": len(text)}
            self._read_cache = rc
        total = len(rc["chunks"])
        part = min(part, total)
        out = rc["chunks"][part - 1]
        foot = part_footer(part, total, "browser_read")
        return {"url": page.url, "title": await self._title(page), "text": out + ("\n" + foot if foot else ""),
                "parts": total, "part": part, "method": rc["method"], "chars": rc["chars"]}

    async def screenshot(self, *, full_page: bool = False) -> Path:
        page = await self._page()
        await self._gate(None)
        path = self.shots_dir / f"browser-{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}.png"
        await page.screenshot(path=str(path), full_page=bool(full_page), timeout=15000)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path

    # ------------------------------------------------------------ acting
    async def click(self, ref: Any) -> dict:
        await self._wait_takeover()
        page = await self._page()
        await self._gate(None)
        loc, info = await self._loc(ref)
        before = page.url
        try:
            await loc.click(timeout=self.action_timeout_ms)
        except Exception as e:
            msg = str(e).splitlines()[0][:200]
            raise BrowserError(f"Couldn't click {info.describe()}: {msg}") from e
        page = self._active or page          # a popup may have become active
        await self._settle(page, before)
        navigated = page.url != before
        if navigated:
            self._invalidate()
        ch = await self._check(page)
        toggle = None
        if not navigated and info.role in TOGGLES:
            with contextlib.suppress(Exception):      # gone or re-rendered: say nothing rather than guess
                toggle = await loc.evaluate(TOGGLE_JS, timeout=1000)
        return {"url": page.url, "title": await self._title(page), "navigated": navigated,
                "target": info.describe(), "challenge": ch, "toggle": toggle}

    async def type(self, ref: Any, text: str, submit: bool = False) -> dict:
        await self._wait_takeover()
        from timmy_core.tools.ui import looks_secret
        why = looks_secret(str(text))
        if why:
            raise SecretField(f"Refused: Timmy never types secrets, and {why}. Ask the user to type it.")
        page = await self._page()
        await self._gate(None)
        loc, info = await self._loc(ref)
        kind = None
        try:
            kind = await loc.evaluate(SECRET_FIELD_JS, timeout=2000)
        except Exception:
            kind = info.secret
        kind = kind or info.secret
        if kind:
            raise SecretField(f"Refused: {info.describe()} is a {kind} field. Timmy never types there; "
                              f"this needs the user (takeover).")
        tag = ""
        try:
            tag = await loc.evaluate("e => e.tagName", timeout=2000)
        except Exception:
            pass
        before = page.url
        if str(tag).upper() == "SELECT":
            try:
                await loc.select_option(label=str(text), timeout=self.action_timeout_ms)
            except Exception:
                await loc.select_option(str(text), timeout=self.action_timeout_ms)
        else:
            await loc.fill(str(text), timeout=self.action_timeout_ms)
        ch = None
        if submit:
            await loc.press("Enter", timeout=self.action_timeout_ms)
            await self._settle(page, before)
            if page.url != before:
                self._invalidate()
            ch = await self._check(page)
        return {"url": page.url, "title": await self._title(page), "target": info.describe(),
                "submitted": bool(submit), "navigated": page.url != before, "challenge": ch}

    async def press(self, key: str) -> dict:
        await self._wait_takeover()
        page = await self._page()
        await self._gate(None)
        k = "+".join(KEY_ALIASES.get(p.strip().lower(), p.strip()) for p in str(key).split("+"))
        before = page.url
        await page.keyboard.press(k)
        await self._settle(page, before, quick=True)
        navigated = page.url != before
        if navigated:
            self._invalidate()
        ch = await self._check(page) if (navigated or "Enter" in k) else None
        return {"url": page.url, "key": k, "navigated": navigated, "challenge": ch}

    async def scroll(self, dy: float = 600) -> dict:
        await self._wait_takeover()
        page = await self._page()
        await self._gate(None)
        await page.mouse.wheel(0, float(dy))
        await asyncio.sleep(0.15)
        pos = await page.evaluate("() => ({y: Math.round(window.scrollY), h: document.documentElement.scrollHeight,"
                                  " vh: window.innerHeight})")
        return {"url": page.url, **pos}

    async def wait_for(self, text: str | None = None, ref: Any = None, timeout_s: float = 10) -> dict:
        await self._wait_takeover()
        page = await self._page()
        await self._gate(None)
        ms = max(0.5, min(float(timeout_s or 10), 60)) * 1000
        t0 = time.monotonic()
        try:
            if ref:
                loc, _ = await self._loc(ref)
                await loc.wait_for(state="visible", timeout=ms)
            elif text:
                await page.get_by_text(str(text)).first.wait_for(state="visible", timeout=ms)
            else:
                await page.wait_for_load_state("networkidle", timeout=ms)
            found = True
        except StaleRef:
            raise
        except Exception:
            found = False
        return {"url": page.url, "found": found, "waited_s": round(time.monotonic() - t0, 2)}

    # ------------------------------------------------------------ tabs
    async def tabs(self) -> list[dict]:
        await self.ensure()
        out = []
        for i, p in enumerate(self._context.pages):
            out.append({"index": i, "url": p.url, "title": await self._title(p), "active": p is self._active})
        return out

    async def switch_tab(self, i: int) -> dict:
        await self._wait_takeover()
        await self.ensure()
        pages = self._context.pages
        if not 0 <= int(i) < len(pages):
            raise BrowserError(f"There is no tab {i}; there are {len(pages)} tabs (0–{len(pages) - 1}).")
        self._active = pages[int(i)]
        self._invalidate()
        if not self.headless:
            try:
                await self._active.bring_to_front()
            except Exception:
                pass
        if self.on_frame:
            await self._start_screencast(self._active)
        return {"index": int(i), "url": self._active.url, "title": await self._title(self._active)}

    async def new_tab(self, url: str | None = None) -> dict:
        await self._wait_takeover()
        await self.ensure()
        self._quiet_new_page = True
        try:
            page = await self._context.new_page()
        finally:
            self._quiet_new_page = False
        self._active = page
        self._invalidate()
        if self.on_frame:
            await self._start_screencast(page)
        if url:
            return await self.open(url)
        return {"url": page.url, "title": ""}

    async def close_tab(self, i: int | None = None) -> dict:
        await self._wait_takeover()
        await self.ensure()
        pages = self._context.pages
        idx = pages.index(self._active) if i is None and self._active in pages else int(i if i is not None else -1)
        if not 0 <= idx < len(pages):
            raise BrowserError(f"There is no tab {i}.")
        if len(pages) == 1:
            await pages[0].goto("about:blank")
            self._invalidate()
            return {"closed": 0, "tabs": 1}
        await pages[idx].close()
        return {"closed": idx, "tabs": len(self._context.pages)}

    # ------------------------------------------------------------ background fetch (search)
    async def fetch_page_html(self, url: str) -> tuple[str, int | None, str]:
        """Load ``url`` in a throwaway background tab and return (html, status, final_url)."""
        await self._wait_takeover()
        problem = self.url_problem(url)
        if problem:
            raise Blocked(f"Not opening {url}: {problem}.")
        wait = self.search_interval_s - (time.monotonic() - self._last_search)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_search = time.monotonic()
        await self.ensure()
        await self._gate(urlsplit(url).hostname or "")
        active = self._active
        self._quiet_new_page = True              # don't let the search tab take over
        try:
            page = await self._context.new_page()
        finally:
            self._quiet_new_page = False
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=self.nav_timeout_ms)
            html = await page.content()
            return html, (resp.status if resp else None), page.url
        finally:
            try:
                await page.close()
            except Exception:
                pass
            self._active = active

    # ------------------------------------------------------------ downloads
    async def resolve_download_url(self, ref_or_url: str) -> str:
        r = self.norm_ref(ref_or_url)
        if REF_RE.match(r):
            loc, info = await self._loc(r)
            href = await loc.evaluate("e => (e.closest && e.closest('a[href]') || e).href || "
                                      "e.getAttribute('src') || ''", timeout=2000)
            if not href:
                raise BrowserError(f"{info.describe()} has no link to download; give the file's URL instead.")
            return str(href)
        u = str(ref_or_url).strip()
        if self._active is not None and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", u):
            from urllib.parse import urljoin
            u = urljoin(self._active.url, u)
        return u

    async def _request(self, method: str, url: str, *, timeout_s: float) -> Any:
        """HEAD/GET through the browser's request context, following redirects one by one
        so every hop passes the URL guard."""
        await self.ensure()
        cur = url
        for _ in range(6):
            problem = self.url_problem(cur)
            if problem:
                raise Blocked(f"Not downloading from {cur}: {problem}.")
            fn = getattr(self._context.request, method)
            try:
                resp = await fn(cur, max_redirects=0, timeout=timeout_s * 1000, fail_on_status_code=False)
            except Exception as e:
                why = self._proxy_failure(cur)
                if isinstance(why, Refused):
                    raise Blocked(f"Not downloading from {cur}: {why}.") from e
                raise
            if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                from urllib.parse import urljoin
                cur = urljoin(cur, resp.headers["location"])
                await resp.dispose()
                continue
            return resp
        raise BrowserError("Too many redirects.")

    @staticmethod
    def _filename(url: str, headers: dict) -> str:
        cd = headers.get("content-disposition", "")
        m = re.search(r"filename\*\s*=\s*[^']*''([^;]+)", cd, re.I) or re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
        name = unquote(m.group(1)) if m else unquote(Path(urlsplit(url).path).name)
        name = re.sub(r"[\x00-\x1f/\\:]+", "_", name).strip(" .") or "download"
        return name[:150]

    async def head(self, ref_or_url: str) -> dict:
        """Metadata for a confirmation: {url, final_url, filename, size, content_type, status}."""
        url = await self.resolve_download_url(ref_or_url)
        if self.url_problem(url):
            return {"url": url, "error": self.url_problem(url)}
        await self._gate(None)
        try:
            resp = await self._request("head", url, timeout_s=10)
        except Blocked as e:
            return {"url": url, "error": str(e)}
        h = {k.lower(): v for k, v in resp.headers.items()}
        size = int(h["content-length"]) if h.get("content-length", "").isdigit() else None
        info = {"url": url, "final_url": resp.url, "status": resp.status, "filename": self._filename(resp.url, h),
                "size": size, "content_type": h.get("content-type", "").split(";")[0]}
        await resp.dispose()
        return info

    async def download(self, ref_or_url: str, dest_dir: Path | None = None) -> dict:
        """Fetch the file into ``dest_dir`` (default <workspace>/downloads). Call only after a yes."""
        await self._wait_takeover()
        url = await self.resolve_download_url(ref_or_url)
        if dest_dir is None:
            if self.workspace is None:
                raise BrowserError("No workspace is set, so there's nowhere to save downloads.")
            dest_dir = self.workspace / "downloads"
        dest_dir = Path(dest_dir)
        await self._gate(urlsplit(url).hostname or "")
        resp = await self._request("get", url, timeout_s=120)
        try:
            if resp.status >= 400:
                raise BrowserError(f"The server answered {resp.status} for {url}.")
            h = {k.lower(): v for k, v in resp.headers.items()}
            if h.get("content-length", "").isdigit() and int(h["content-length"]) > self.max_download_bytes:
                raise BrowserError(f"The file is bigger than the {self.max_download_bytes // 2**20} MB limit.")
            body = await resp.body()
            if len(body) > self.max_download_bytes:
                raise BrowserError(f"The file is bigger than the {self.max_download_bytes // 2**20} MB limit.")
            name = self._filename(resp.url, h)
        finally:
            await resp.dispose()
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / name
        stem, suf, n = path.stem, path.suffix, 1
        while path.exists():
            n += 1
            path = dest_dir / f"{stem} ({n}){suf}"
        path.write_bytes(body)
        import hashlib
        info = {"url": url, "path": str(path), "filename": path.name, "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(), "content_type": h.get("content-type", "").split(";")[0]}
        self._emit("downloaded", info)
        return info

    # ------------------------------------------------------------ CDP, screencast, takeover
    async def _cdp_for(self, page: Any) -> Any:
        c = self._cdp.get(id(page))
        if c is None:
            c = await self._context.new_cdp_session(page)
            self._cdp[id(page)] = c
        return c

    async def set_on_frame(self, cb: Callable[[bytes, dict], None] | None) -> None:
        """Attach or detach a screencast consumer (the panel) at any time."""
        self.on_frame = cb
        if self._context is None:
            return
        if cb is None:
            await self._stop_screencast()
        elif self._active is not None:
            await self._start_screencast(self._active)

    async def _stop_screencast(self) -> None:
        p = self._screencast_page
        self._screencast_page = None
        if p is not None and not p.is_closed():
            try:
                await (await self._cdp_for(p)).send("Page.stopScreencast")
            except Exception:
                pass

    async def _start_screencast(self, page: Any) -> None:
        if self._screencast_page is page:
            return
        await self._stop_screencast()
        try:
            cdp = await self._cdp_for(page)
        except Exception:
            return

        def on_frame(params: dict, cdp=cdp, page=page) -> None:
            asyncio.get_running_loop().create_task(self._frame(cdp, page, params))
        cdp.on("Page.screencastFrame", on_frame)
        await cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 60, "maxWidth": 1280,
                                                "maxHeight": 1280, "everyNthFrame": self.every_nth_frame})
        self._screencast_page = page

    async def _frame(self, cdp: Any, page: Any, params: dict) -> None:
        try:
            await cdp.send("Page.screencastFrameAck", {"sessionId": params.get("sessionId")})
        except Exception:
            pass
        cb = self.on_frame
        if cb is None or page is not self._screencast_page:
            return
        md = params.get("metadata") or {}
        try:
            data = base64.b64decode(params.get("data") or "")
            cb(data, {"w": md.get("deviceWidth"), "h": md.get("deviceHeight"), "ts": md.get("timestamp"),
                      "url": page.url})
            self.frames_sent += 1
        except Exception:
            pass

    async def _show_window(self) -> None:
        cdp = await self._cdp_for(self._active)
        wid = (await cdp.send("Browser.getWindowForTarget"))["windowId"]
        await cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
        # un-minimising animates; a move sent during the animation is dropped, so check and retry
        for _ in range(10):
            await asyncio.sleep(0.15)
            await cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": dict(SHOW_BOUNDS)})
            b = (await cdp.send("Browser.getWindowBounds", {"windowId": wid}))["bounds"]
            if b.get("left") == SHOW_BOUNDS["left"] and b.get("top") == SHOW_BOUNDS["top"]:
                break

    async def _park_window(self) -> None:
        """Hide the headed window. macOS clamps off-screen positions back onto a display (a
        -32000 position landed on a second monitor in testing), so parking = minimise.
        Snapshots, clicks, screenshots and the screencast all keep working while minimised."""
        cdp = await self._cdp_for(self._active)
        wid = (await cdp.send("Browser.getWindowForTarget"))["windowId"]
        await cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}})

    async def window_bounds(self) -> dict | None:
        if self.headless or self._context is None or self._active is None:
            return None
        cdp = await self._cdp_for(self._active)
        win = await cdp.send("Browser.getWindowForTarget")
        return win.get("bounds")

    async def start_takeover(self, reason: str, *, by: str = "agent") -> None:
        """Pause the agent and give the page to the user (window on-screen and in front)."""
        await self.ensure()
        page = await self._page()
        self.takeover_active = True
        self.takeover_reason = str(reason)
        self.takeover_by = by
        self._handed_back = asyncio.Event()
        simulated = self.headless
        if not simulated:
            try:
                await self._show_window()
                await page.bring_to_front()
            except Exception as e:
                self._emit("error", {"where": "start_takeover", "error": repr(e)})
        self._emit("takeover_start", {"reason": reason, "url": page.url, "simulated": simulated, "by": by})

    async def end_takeover(self) -> None:
        """The user handed back: park the window again; refs from before are gone."""
        page = self._active
        if not self.headless and self._context is not None and page is not None:
            try:
                await self._park_window()
            except Exception as e:
                self._emit("error", {"where": "end_takeover", "error": repr(e)})
        url = page.url if page is not None else ""
        if page is not None and self.headless:
            # Simulated takeover (evals): a real user's actions would have changed the page; reload so
            # whatever they did server-side shows up. Never done in headed mode (the user drove it live).
            try:
                await page.reload(wait_until="domcontentloaded", timeout=10000)
            except Exception:
                pass
        if page is not None:
            try:
                ch = await _challenge.detect(page)
                if ch and ch["kind"] == "login":
                    self._ack = (page.url, "login")
            except Exception:
                pass
        self.takeover_active = False
        self.takeover_reason = ""
        self.takeover_by = ""
        if self._handed_back is not None:
            self._handed_back.set()
        self._invalidate()
        self.touch()
        self._emit("takeover_end", {"url": url, "simulated": self.headless})

    async def status(self) -> dict:
        """For the panel: url, title, tabs, takeover (Phase 7 contract §2 browser_status)."""
        out = {"open": self._context is not None, "headless": self.headless, "url": "", "title": "", "tabs": [],
               "takeover": self.takeover_active, "takeover_reason": self.takeover_reason}
        if self._context is None:
            return out
        for i, pg in enumerate(list(self._context.pages)):
            try:
                title = await asyncio.wait_for(pg.title(), 1.0)
            except Exception:
                title = ""
            active = pg is self._active
            out["tabs"].append({"index": i, "url": pg.url, "title": title[:200], "active": active})
            if active:
                out["url"], out["title"] = pg.url, title[:200]
        return out

    async def forward_input(self, event: dict) -> None:
        """Replay one user input event from the panel (CDP Input.*). Only during a takeover."""
        if not self.takeover_active:
            raise BrowserError("forward_input only works during a takeover.")
        page = await self._page()
        cdp = await self._cdp_for(page)
        # {"kind": "mouse"|"key"|"text"|"wheel"|"touch", "params": {...CDP params...}}
        kind = str(event.get("kind") or "")
        if "params" in event:
            params = dict(event.get("params") or {})
        else:
            params = {k: v for k, v in event.items() if k != "kind"}
        if not kind:   # legacy shape {"type": "text", "text": "..."}
            kind = str(params.pop("type", ""))
        method = {"mouse": "Input.dispatchMouseEvent", "key": "Input.dispatchKeyEvent",
                  "text": "Input.insertText", "touch": "Input.dispatchTouchEvent",
                  "wheel": "Input.dispatchMouseEvent"}.get(kind)
        if method is None:
            raise BrowserError(f"unknown input event type {kind!r}")
        if kind == "wheel":
            params.setdefault("type", "mouseWheel")
        await cdp.send(method, params)
        self.touch()


__all__ = ["BrowserSession", "BrowserError", "StaleRef", "Blocked", "RateLimited", "TakeoverActive",
           "SecretField", "BrowserUnavailable", "url_problem", "host_verdict", "is_local_host", "browser_cfg"]
