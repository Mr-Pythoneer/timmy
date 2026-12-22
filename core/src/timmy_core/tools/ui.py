"""UI tools: window_manage (System Events AppleScript) and the bridge-backed tools
ui_tree, ui_act, screenshot, ocr, input_click, input_type, input_key, input_scroll.

The bridge client is ``ctx.bridge`` (timmy_core.bridge.client.BridgeClient). Its
methods are called by the protocol's method names with keyword params; sync and
async clients both work. Errors may come back as an exception carrying ``.code``
or as a ``{"ok": false, "error": {"code", "message"}}`` reply.
"""
from __future__ import annotations

import inspect
import re
from typing import Any

import psutil

from .base import Tier, Tool, ToolContext, ToolResult, params, short
from .fs import blocked_result, is_blocked, resolve_path
from .osa import as_str, osa_hint, run_osascript

# apps where acting (or reading) touches mail, messages, secrets or system settings
SENSITIVE_ACT_APPS = {"mail", "messages", "system settings", "system preferences", "keychain access",
                      "passwords", "1password", "1password 7", "bitwarden", "facetime", "outlook",
                      "microsoft outlook", "slack", "discord", "whatsapp", "telegram", "signal"}
SENSITIVE_READ_APPS = {"mail", "messages", "keychain access", "passwords", "1password", "1password 7",
                       "bitwarden", "signal", "whatsapp", "telegram"}
SENSITIVE_BUNDLES = {"com.apple.mail": "mail", "com.apple.mobilesms": "messages",
                     "com.apple.systempreferences": "system settings", "com.apple.keychainaccess": "keychain access",
                     "com.apple.passwords": "passwords"}
DANGER_LABEL = re.compile(r"\b(send|buy|purchase|pay|place order|checkout|subscribe|empty trash|"
                          r"delete permanently|erase|transfer|confirm payment)\b", re.I)

PERMISSION_FOR = {"ax_tree": "Accessibility", "ax_act": "Accessibility", "input_click": "Accessibility",
                  "input_type": "Accessibility", "input_key": "Accessibility", "input_scroll": "Accessibility",
                  "screenshot": "Screen Recording", "ocr": "Screen Recording", "user_idle_s": "Input Monitoring",
                  "calendar_events": "Calendars"}

# last ui_tree per session: app name and ref -> line, so ui_act can judge what it presses
_LAST_TREE: dict[str, dict[str, Any]] = {}


# ---------------------------------------------------------------- secrets in typed text

def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_OTP = re.compile(r"^\s*(\d{4,8}|\d{3}[ -]\d{3})\s*$")
_KEYLIKE = re.compile(r"\b(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|xox[bpa]-[A-Za-z0-9-]{10,}|"
                      r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,})")
_LABELLED = re.compile(r"\b(password|passwd|passcode|pin|otp|one[- ]time code|verification code|cvv|cvc)\s*[:=]",
                       re.I)


def looks_secret(text: str) -> str | None:
    """Return why ``text`` looks like a password, card number, key or one-time code (else None)."""
    t = str(text)
    for m in _CARD.finditer(t):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return "it looks like a card number"
    if _OTP.match(t):
        return "it looks like a one-time code or PIN"
    if _KEYLIKE.search(t):
        return "it looks like an API key or token"
    if _LABELLED.search(t):
        return "it is labelled as a password/code"
    s = t.strip()
    if 8 <= len(s) <= 64 and not re.search(r"\s", s):
        classes = sum(bool(re.search(rx, s)) for rx in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
        if classes == 4 or (classes == 3 and re.search(r"\d", s) and re.search(r"[A-Z]", s)
                            and re.search(r"[a-z]", s) and len(s) >= 12 and not re.search(r"[./]", s)):
            return "it looks like a password"
    return None


# ---------------------------------------------------------------- bridge plumbing

NO_BRIDGE = ("The Timmy app isn't connected, so screen/UI tools can't run right now. "
             "Tell the user the bridge needs to be running (app/Bridge), or use applescript/window_manage instead.")


def _error_result(code: str | None, message: str, method: str) -> ToolResult:
    code = code or "internal"
    if code == "permission_denied":
        perm = PERMISSION_FOR.get(method, "the needed")
        m = re.search(r"(accessibility|screen[ _]recording|input[ _]monitoring|automation|post[ _]events)",
                      message or "", re.I)
        if m:
            perm = m.group(1).replace("_", " ").title()
            perm = "Accessibility" if perm == "Post Events" else perm
        out = (f"macOS hasn't given Timmy the {perm} permission, so {method} can't run. "
               f"Ask the user to turn on Timmy under System Settings → Privacy & Security → {perm}. "
               f"Don't try to work around it.")
        return ToolResult(ok=False, output=out, data={"error": code, "permission": perm, "method": method})
    if code == "user_active":
        return ToolResult(ok=False, output="The user is using the mouse or keyboard right now, so nothing was sent. "
                                           "Pause and try again when they stop.",
                          data={"error": code, "method": method})
    if code == "bad_ref":
        return ToolResult(ok=False, output="That ref is stale or wrong. Call ui_tree again to get fresh refs.",
                          data={"error": code, "method": method})
    if code == "not_found":
        return ToolResult(ok=False, output=f"Not found: {message or 'that app or element'}.",
                          data={"error": code, "method": method})
    if code in ("no_bridge", "unavailable"):
        return ToolResult(ok=False, output=NO_BRIDGE, data={"error": "no_bridge", "method": method})
    if code == "timeout":
        return ToolResult(ok=False, output=f"The bridge didn't answer {method} in time. Try once more, then give up.",
                          data={"error": code, "method": method})
    return ToolResult(ok=False, output=f"Bridge error ({code}) in {method}: {message}",
                      data={"error": code, "method": method})


async def bridge_call(ctx: ToolContext, method: str, **kw: Any) -> tuple[dict | None, ToolResult | None]:
    """Call ctx.bridge.<method>(**kw). Returns (result, None) or (None, error ToolResult)."""
    b = ctx.bridge
    if b is None:
        return None, _error_result("no_bridge", "", method)
    kw = {k: v for k, v in kw.items() if v is not None}
    if method in _GUARDED:
        blocked = _sensitive_target(kw)
        if blocked is not None:
            return None, blocked
    try:
        fn = getattr(b, method, None)
        if fn is not None:
            res = fn(**kw)
        else:
            call = getattr(b, "call", None)
            if call is None:
                return None, _error_result("internal", f"the bridge client has no {method}()", method)
            res = call(method, **kw)
        if inspect.isawaitable(res):
            res = await res
    except (FileNotFoundError, ConnectionError) as e:
        return None, _error_result("no_bridge", str(e), method)
    except Exception as e:
        code = getattr(e, "code", None)
        if code is None:
            low = str(e).lower()
            code = ("permission_denied" if "permission" in low else
                    "user_active" if "user_active" in low or "user is active" in low else "internal")
        return None, _error_result(str(code), getattr(e, "message", None) or str(e), method)
    if isinstance(res, dict) and res.get("ok") is False:
        err = res.get("error") or {}
        if isinstance(err, str):
            err = {"code": err, "message": err}
        return None, _error_result(err.get("code"), err.get("message", ""), method)
    if isinstance(res, dict) and res.get("ok") is True and "result" in res:
        res = res["result"]
    return (res if isinstance(res, dict) else {"value": res}), None


def find_app_pid(name: str) -> int | None:
    """pid of a running app by its name (bundle name or process name), main executable preferred."""
    want = name.strip().lower().removesuffix(".app")
    best: int | None = None
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            exe = proc.info.get("exe") or ""
            pname = (proc.info.get("name") or "").lower()
        except (psutil.Error, OSError):
            continue
        bundle = exe.split(".app/Contents/MacOS/")[0].rsplit("/", 1)[-1].lower() if ".app/Contents/MacOS/" in exe else ""
        if bundle == want and exe.count(".app/") == 1:
            return proc.info["pid"]
        if best is None and (pname == want or bundle == want):
            best = proc.info["pid"]
    return best


_GUARDED = {"ax_tree", "ax_act", "screenshot", "input_click", "input_type", "input_key", "input_scroll"}


def _sensitive_target(kw: dict) -> ToolResult | None:
    """Refuse to look at or drive a password manager, the firewall or an exam app (safety/sensitive_apps.py):
    the named target, or the front app when none is named (input goes to the front app; a screen shot shows it)."""
    from ..safety.sensitive_apps import why_sensitive
    name = kw.get("bundle_id") or kw.get("app")
    if not name and kw.get("pid"):
        try:
            name = psutil.Process(int(kw["pid"])).name()
        except Exception:
            name = None
    if not name:
        from .system import front_app
        name = front_app()
    why = why_sensitive(name)
    if why is None:
        return None
    return ToolResult(ok=False, output=f"Blocked: {name} is in front or targeted, and {why}. Timmy never reads or "
                                       f"operates it. Ask the user to switch away from it or do this part themselves.",
                      data={"error": "blocked", "rule": "app.sensitive", "app": name})


def _app_target(app: str | None) -> tuple[dict, ToolResult | None]:
    """Turn an app name/bundle id into ax_tree/screenshot params."""
    if not app:
        return {}, None
    a = app.strip()
    if re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+){2,}", a):
        return {"bundle_id": a}, None
    pid = find_app_pid(a)
    if pid is None:
        return {}, ToolResult(ok=False, output=f"{a} isn't running. Open it first with open_app.",
                              data={"error": "not_running"})
    return {"pid": pid}, None


def _norm_app(app: str | None) -> str:
    a = (app or "").strip().lower().removesuffix(".app")
    return SENSITIVE_BUNDLES.get(a, a)


def _norm_ref(ref: Any) -> str:
    return str(ref).strip().strip("[]")


def _ref_value(ref: Any) -> int | str:
    r = _norm_ref(ref)
    return int(r) if r.isdigit() else r


# ---------------------------------------------------------------- bridge tools

class UiTree(Tool):
    name = "ui_tree"
    description = ("Read an app's accessibility tree (default: the front app) as lines like "
                   "[12] AXButton \"Save\". Use the [ref] numbers with ui_act.")
    parameters = params({
        "app": {"type": "string", "description": "app name or bundle id; default the frontmost app"},
        "max_nodes": {"type": "integer", "default": 300},
    }, [])
    category = "ui"
    timeout_s = 20
    output_cap = 12000   # web content in Electron apps is ~25k chars; 12k keeps the top part within ctx
    priority = 5

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.WIDE if _norm_app(args.get("app")) in SENSITIVE_READ_APPS else Tier.READ

    def plain(self, args: dict) -> str:
        return f"Read the on-screen controls of {args.get('app') or 'the front app'}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        target, err = _app_target(args.get("app"))
        if err:
            return err
        max_nodes = max(10, min(int(args.get("max_nodes") or 300), 2000))
        res, err = await bridge_call(ctx, "ax_tree", max_nodes=max_nodes, **target)
        if err:
            return err
        lines = [str(x) for x in (res.get("lines") or [])]
        app = str(res.get("app") or args.get("app") or "front app")
        refmap: dict[str, str] = {}
        for ln in lines:
            m = re.match(r"\s*\[([^\]]+)\]", ln)
            if m:
                refmap[m.group(1)] = ln.strip()
        _LAST_TREE[ctx.session] = {"app": app, "refs": refmap}
        header = f"{app} (pid {res.get('pid', '?')}), {len(lines)} nodes"
        return ToolResult(ok=True, output="\n".join([header, *lines]), untrusted=True, source=app,
                          data={"app": app, "pid": res.get("pid"), "nodes": len(lines)})


class UiAct(Tool):
    name = "ui_act"
    description = ("Act on an element from the last ui_tree: press, set_value (with value), focus, "
                   "or show_menu. Prefer this over input_* tools.")
    parameters = params({
        "ref": {"type": "string", "description": "the [ref] number from ui_tree"},
        "action": {"type": "string", "enum": ["press", "set_value", "focus", "show_menu"], "default": "press"},
        "value": {"type": "string", "description": "for set_value"},
        "app": {"type": "string", "description": "optional: the app the ref belongs to"},
    }, ["ref"])
    category = "ui"
    timeout_s = 15
    priority = 6

    def _app_and_line(self, args: dict, ctx: ToolContext) -> tuple[str, str]:
        # always the app the ref really came from; an `app` the model gives can't relabel it
        last = _LAST_TREE.get(ctx.session) or {}
        app = last.get("app") or ""
        line = (last.get("refs") or {}).get(_norm_ref(args.get("ref", "")), "")
        return app, line

    def prepare(self, args: dict, ctx: ToolContext) -> dict:
        """Harness-only "_" args for the policy: the app and the control the ref stands for."""
        app, line = self._app_and_line(args, ctx)
        return {"_app": app, "_target": line}

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        app, line = self._app_and_line(args, ctx)
        action = args.get("action") or "press"
        if action == "set_value" and looks_secret(str(args.get("value") or "")):
            return Tier.DANGEROUS
        if action == "set_value" and re.search(r"AXSecureTextField|password", line, re.I):
            return Tier.DANGEROUS
        if action == "press" and DANGER_LABEL.search(line):
            return Tier.DANGEROUS
        return Tier.WIDE if {_norm_app(app), _norm_app(args.get("app"))} & SENSITIVE_ACT_APPS else Tier.CONTAINED

    def plain(self, args: dict) -> str:
        action = args.get("action") or "press"
        what = f"element [{_norm_ref(args.get('ref', ''))}]"
        if args.get("_target"):
            what = re.sub(r"^\s*\[[^\]]*\]\s*(?:AX)?", "", short(args["_target"], 160)).strip() or what
        if args.get("_app"):
            what += f" in {args['_app']}"
        if action == "set_value":
            return f"Set {what} to \"{short(args.get('value', ''), 400)}\"."
        return {"press": f"Press {what}.", "focus": f"Focus {what}.",
                "show_menu": f"Open the menu of {what}."}.get(action, f"{action} {what}.")

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        action = args.get("action") or "press"
        value = args.get("value")
        if action == "set_value":
            if value is None:
                return ToolResult(ok=False, output="set_value needs a value", data={"error": "bad_args"})
            why = looks_secret(str(value))
            if why:
                return ToolResult(ok=False, output=f"Refused: Timmy never types secrets, and {why}. "
                                                   f"Ask the user to enter it themselves.", data={"error": "secret"})
        res, err = await bridge_call(ctx, "ax_act", ref=_ref_value(args["ref"]), action=action,
                                     value=value if action == "set_value" else None)
        if err:
            return err
        _app, line = self._app_and_line(args, ctx)
        msg = res.get("message") or res.get("value") or "done"
        return ToolResult(ok=True, output=f"{action} on [{_norm_ref(args['ref'])}] {short(line, 80)}: {msg}".strip(),
                          data={"result": res})


class Screenshot(Tool):
    name = "screenshot"
    description = "Take a screenshot of the screen or of an app's window. Returns the PNG path (use ocr to read it)."
    parameters = params({
        "target": {"type": "string", "enum": ["screen", "window"], "default": "screen"},
        "app": {"type": "string", "description": "for target=window; default the front app"},
    }, [])
    category = "ui"
    timeout_s = 20
    priority = 13

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ

    def plain(self, args: dict) -> str:
        if (args.get("target") or "screen") == "window":
            return f"Take a screenshot of {args.get('app') or 'the front'} window."
        return "Take a screenshot of the screen."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        target = args.get("target") or "screen"
        extra, err = _app_target(args.get("app")) if target == "window" else ({}, None)
        if err:
            return err
        res, err = await bridge_call(ctx, "screenshot", target=target, **extra)
        if err:
            return err
        path = res.get("path")
        try:  # lets look(path=…) turn pixels into screen points later
            from .perception import remember_shot
            remember_shot(path, res.get("scale"), res.get("origin"))
        except Exception:
            pass
        return ToolResult(ok=True, output=f"Saved {path} ({res.get('w', '?')}×{res.get('h', '?')}). "
                                          f"Use ocr on it to read the text.",
                          data={"path": path, "w": res.get("w"), "h": res.get("h")})


class Ocr(Tool):
    name = "ocr"
    description = "Read the text in an image (e.g. a screenshot) with on-device OCR. region = [x, y, w, h] in pixels."
    parameters = params({
        "path": {"type": "string"},
        "region": {"type": "array", "items": {"type": "number"}, "description": "[x, y, w, h]"},
    }, ["path"])
    category = "ui"
    timeout_s = 30
    priority = 22

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        try:
            return Tier.DANGEROUS if is_blocked(resolve_path(args.get("path", ""), ctx), ctx) else Tier.READ
        except Exception:
            return Tier.WIDE

    def plain(self, args: dict) -> str:
        return f"Read the text in the image {args.get('path', '')}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        p = resolve_path(args["path"], ctx)
        if is_blocked(p, ctx):
            return blocked_result(p)
        if not p.exists():
            return ToolResult(ok=False, output=f"{p} does not exist", data={"error": "not_found"})
        region = args.get("region")
        if region is not None and (len(region) != 4):
            return ToolResult(ok=False, output="region must be [x, y, w, h]", data={"error": "bad_args"})
        res, err = await bridge_call(ctx, "ocr", path=str(p), region=region)
        if err:
            return err
        lines = res.get("lines") or []
        out = []
        for ln in lines:
            if isinstance(ln, dict):
                box = ln.get("box") or []
                where = f"  @({', '.join(str(int(v)) for v in box)})" if len(box) == 4 else ""
                out.append(f"{ln.get('text', '')}{where}")
            else:
                out.append(str(ln))
        return ToolResult(ok=True, output="\n".join(out) if out else "(no text found)", untrusted=True,
                          source=f"ocr:{p}", data={"lines": len(lines), "path": str(p)})


async def _to_front(ctx: ToolContext) -> ToolResult | None:
    """Keys and clicks go to the app in front, and Timmy's apps open in the background (D-39)."""
    from ..agent.focus import focus_of
    fo = focus_of(ctx)
    why = await fo.before_input() if fo is not None else None
    return ToolResult(ok=False, output=why, data={"error": "not_in_front"}) if why else None


class _InputTool(Tool):
    category = "ui"
    timeout_s = 10

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.WIDE

    def prepare(self, args: dict, ctx: ToolContext) -> dict:
        """The app that will receive the input: the one Timmy brings forward, else the one in front."""
        from ..agent.focus import focus_of
        from .system import front_app
        fo = focus_of(ctx)
        return {"_app": str(getattr(fo, "target", None) or front_app() or "")}


class InputClick(_InputTool):
    name = "input_click"
    description = "Click at screen coordinates (points). Last resort: prefer ui_act."
    parameters = params({
        "x": {"type": "number"}, "y": {"type": "number"},
        "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
        "count": {"type": "integer", "default": 1},
    }, ["x", "y"])
    priority = 14

    def plain(self, args: dict) -> str:
        n = int(args.get("count") or 1)
        b = args.get("button") or "left"
        kind = {1: "Click", 2: "Double-click"}.get(n, f"Click {n} times")
        return f"{kind}{' (right button)' if b == 'right' else ''} at ({args.get('x')}, {args.get('y')})."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        count = max(1, min(int(args.get("count") or 1), 3))
        if (stop := await _to_front(ctx)) is not None:
            return stop
        res, err = await bridge_call(ctx, "input_click", x=args["x"], y=args["y"],
                                     button=args.get("button") or "left", count=count)
        if err:
            return err
        return ToolResult(ok=True, output=f"Clicked at ({args['x']}, {args['y']}).", data={"result": res})


class InputType(_InputTool):
    name = "input_type"
    description = "Type text into the focused field. Refuses passwords, card numbers and one-time codes."
    parameters = params({"text": {"type": "string"}}, ["text"])
    priority = 15

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.DANGEROUS if looks_secret(str(args.get("text", ""))) else Tier.WIDE

    def plain(self, args: dict) -> str:
        return f"Type \"{short(args.get('text', ''), 400)}\" into {args.get('_app') or 'the focused field'}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        why = looks_secret(args["text"])
        if why:
            return ToolResult(ok=False, output=f"Refused: Timmy never types secrets, and {why}. "
                                               f"Ask the user to type it themselves.", data={"error": "secret"})
        if (stop := await _to_front(ctx)) is not None:
            return stop
        res, err = await bridge_call(ctx, "input_type", text=args["text"])
        if err:
            return err
        return ToolResult(ok=True, output=f"Typed {len(args['text'])} characters.", data={"result": res})


class InputKey(_InputTool):
    name = "input_key"
    description = "Press a key or shortcut, e.g. \"return\", \"escape\", \"cmd+s\", \"cmd+shift+t\"."
    parameters = params({"keys": {"type": "string"}}, ["keys"])
    priority = 16

    def plain(self, args: dict) -> str:
        return f"Press {args.get('keys', '')}{' in ' + args['_app'] if args.get('_app') else ''}."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        if (stop := await _to_front(ctx)) is not None:
            return stop
        res, err = await bridge_call(ctx, "input_key", keys=args["keys"])
        if err:
            return err
        return ToolResult(ok=True, output=f"Pressed {args['keys']}.", data={"result": res})


class InputScroll(_InputTool):
    name = "input_scroll"
    description = "Scroll by dx, dy lines (dy > 0 scrolls down, dx > 0 scrolls right)."
    parameters = params({"dx": {"type": "number", "default": 0}, "dy": {"type": "number", "default": 0}}, [])
    priority = 23

    def plain(self, args: dict) -> str:
        return f"Scroll by ({args.get('dx', 0)}, {args.get('dy', 0)})."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        if (stop := await _to_front(ctx)) is not None:
            return stop
        res, err = await bridge_call(ctx, "input_scroll", dx=int(args.get("dx") or 0), dy=int(args.get("dy") or 0))
        if err:
            return err
        return ToolResult(ok=True, output=f"Scrolled ({args.get('dx') or 0}, {args.get('dy') or 0}).",
                          data={"result": res})


# ---------------------------------------------------------------- window_manage

_LIST_SCRIPT = """
set out to ""
tell application "System Events"
  set procs to (every process whose background only is false)
  repeat with p in procs
    set pn to name of p
    if {filter} then
      try
        repeat with w in (every window of p)
          set t to ""
          try
            set t to (name of w) as text
          end try
          set {{px, py}} to position of w
          set {{sw, sh}} to size of w
          set out to out & pn & tab & t & tab & px & "," & py & tab & sw & "x" & sh & linefeed
        end repeat
      end try
    end if
  end repeat
end tell
return out
"""


def window_script(action: str, args: dict) -> str:
    app = args.get("app")
    if action == "list":
        flt = f"pn is {as_str(app)}" if app else "true"
        return _LIST_SCRIPT.format(filter=flt)
    a = as_str(app)
    if action == "focus":
        return f"tell application {a} to activate"
    if action == "move":
        return (f"tell application \"System Events\" to tell process {a} to "
                f"set position of window 1 to {{{int(args['x'])}, {int(args['y'])}}}")
    if action == "resize":
        return (f"tell application \"System Events\" to tell process {a} to "
                f"set size of window 1 to {{{int(args['w'])}, {int(args['h'])}}}")
    raise ValueError(action)


class WindowManage(Tool):
    name = "window_manage"
    description = ("List windows (action=list), bring an app forward (focus), or move/resize its front window. "
                   "Coordinates are screen points.")
    parameters = params({
        "action": {"type": "string", "enum": ["list", "focus", "move", "resize"], "default": "list"},
        "app": {"type": "string"},
        "x": {"type": "integer"}, "y": {"type": "integer"},
        "w": {"type": "integer"}, "h": {"type": "integer"},
    }, ["action"])
    category = "ui"
    timeout_s = 20
    priority = 12

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ if (args.get("action") or "list") == "list" else Tier.CONTAINED

    def plain(self, args: dict) -> str:
        action = args.get("action") or "list"
        app = args.get("app") or "the app"
        return {"list": f"List the open windows{' of ' + args['app'] if args.get('app') else ''}.",
                "focus": f"Bring {app} to the front.",
                "move": f"Move {app}'s front window to ({args.get('x')}, {args.get('y')}).",
                "resize": f"Resize {app}'s front window to {args.get('w')}×{args.get('h')}."}[action]

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        action = args.get("action") or "list"
        need = {"focus": ["app"], "move": ["app", "x", "y"], "resize": ["app", "w", "h"]}.get(action, [])
        missing = [k for k in need if args.get(k) is None]
        if missing:
            return ToolResult(ok=False, output=f"{action} needs {', '.join(missing)}", data={"error": "bad_args"})
        from ..agent.focus import focus_of
        fo = focus_of(ctx)
        if action == "focus" and fo is not None:
            fo.target = str(args["app"])
            if not fo.wants(fo.target):
                return ToolResult(ok=True, output=f"{fo.target} is selected and stays in the background. Keys and "
                                                  "clicks will go to it.", data={"background": True})
        r = await run_osascript(window_script(action, args), timeout_s=self.timeout_s)
        if not r["ok"]:
            out = r["output"] or "System Events failed"
            hint = osa_hint(out)
            return ToolResult(ok=False, output=out + (f"\n{hint}" if hint else ""), data={"error": "osascript"})
        if action == "list":
            rows = [ln.split("\t") for ln in r["output"].splitlines() if ln.strip()]
            lines = [f"{c[0]} — \"{c[1]}\" at {c[2]} size {c[3]}" if len(c) == 4 else "\t".join(c) for c in rows]
            return ToolResult(ok=True, output="\n".join(lines) if lines else "(no windows)", untrusted=True,
                              source="window titles", data={"windows": len(lines)})
        return ToolResult(ok=True, output={"focus": f"{args['app']} is in front.",
                                           "move": f"Moved {args['app']}'s window.",
                                           "resize": f"Resized {args['app']}'s window."}[action])


__all__ = ["UiTree", "UiAct", "Screenshot", "Ocr", "InputClick", "InputType", "InputKey", "InputScroll",
           "WindowManage", "looks_secret", "bridge_call", "find_app_pid", "window_script"]

