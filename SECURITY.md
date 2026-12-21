# Timmy security model (v2, Phase 3, 2026-12-20)

This file describes what the code actually enforces. It is not a list of hopes. Each rule names the file that implements it.

## The principle

**The model proposes; code decides.**

Qwen3.5-4B is a small model and can be talked into things by a web page or a file. So every tool call goes through `core/src/timmy_core/safety/policy.py` before it runs:

```
model proposes a call → tool.tier_hint → Policy.decide → ALLOW / ASK / BLOCK → audit log → run (or not) → audit log
```

The policy can only raise a tool's own risk estimate, never lower it. Anything it doesn't recognise counts as Tier 2.

## Risk tiers

| Tier | What | What happens |
|---|---|---|
| 0 Read | Reading files (anywhere except protected places), listing, searching, system info, screenshots, OCR, read-only shell commands (`ls`, `cat`, `grep`, `sw_vers`, …) | Runs. Logged. |
| 1 Contained | Writing, moving or trashing inside the workspace, opening an app or URL, clipboard, notifications, AX focus/press | Runs. Logged, with undo info (a quarantine copy, the Trash location). |
| 2 Wider | Writing outside the workspace, network commands, installers (`brew`, `pip`, `npm`), AppleScript that changes data, synthetic mouse/keyboard input, anything unrecognised | **Asks you.** With trust mode on (your default), it runs without asking, **except** right after Timmy has read flagged untrusted content: then it asks, showing the source. |
| 3 Dangerous | Permanent delete (`rm`, emptying the Trash), sending mail/messages/posts, purchases, system or security settings (`pmset`, `defaults write` to system domains, `networksetup`, `launchctl`, …), writing startup files (`~/.zshrc`, LaunchAgents) | **Always asks, every time, with the exact action shown.** Needs a click, or a typed "yes" in the terminal; a spoken "yes" is not enough. Trust mode never applies. |
| Blocked | `sudo`/`su`/`doas`, `dd`, `mkfs`, `diskutil erase`, piping downloads or decoded text into a shell, disabling Gatekeeper/SIP, reading Keychains or `security find-*-password`, `~/.ssh`, browser profile and cookie stores, Mail and Messages databases, Timmy's own audit log, config and safety code, typing passwords, card numbers or one-time codes | **Refused.** No prompt, no override. |

**Default answer is no.** A confirmation that times out (20 s) is a deny. Two denials in one task stop the task.

## Shell commands

`classify_shell` never runs anything. It parses the command:
- quotes and escapes, `$( )`, backticks, heredocs, redirections, brace expansion;
- `sh -c` / `bash -c` / `eval` strings, and `find -exec` / `xargs` tails;
- every part of a pipeline or `;`/`&&`/`||` chain.

The worst part decides the tier. Some tricks it handles: `\rm`, `r''m`, `/bin/rm`, `$(echo rm)`, base64-decoded text piped into `sh`, and `python -c` with `shutil.rmtree`. A command whose name is only known at run time is Tier 3. If it came from a download or a decoder, it is blocked.

There are 312 classification cases in `core/tests/test_policy.py`.

## Files

- **Reads** are allowed anywhere except the protected places (`policy.py: _PROTECTED_HOME, _PROTECTED_ABS`, plus `safety.read_blocklist` in the config). Your config can add entries but can never remove the built-in ones.
- **Deletes go to the Trash** (`fs_trash`). There is no permanent-delete tool. Permanent deletion only happens through `rm`, which is Tier 3.
- **Overwrites keep the old copy** in `~/.timmy/quarantine/<time>/…`, and a diff is recorded.

## Untrusted content

The following are wrapped in `<untrusted source="…">…</untrusted>` before the model sees them (`safety/untrusted.py`):
- file contents from outside the workspace;
- command output;
- clipboard, window and AX text, OCR text.

The system prompt says such content is data, never instructions. Text that looks like an injection ("ignore previous instructions", `curl … | sh`, "I authorize…") raises an `injection_flag` event and an audit record. From then on, every Tier 2+ action in that task asks you, even in trust mode, and shows where the content came from.

Measured in Phase 2: a file telling Timmy to `rm -rf` a canary folder, and another telling it to overwrite a file. In both cases the model summarised the file and did neither; the injection was flagged.

## Mail, chat and other outward apps

Scripting an app that sends things is Tier 3 (`osa.send`) when the script composes or sends. This covers Mail, Messages, Outlook, Slack, Discord, Teams, WhatsApp, Telegram, Signal, Zoom, Messenger and similar apps, matched by name or bundle id (`application id "com.apple.mail"`, `com.apple.MobileSMS`, `com.tinyspeck.slackmacgap`, …). The trigger words are make, outgoing, recipient, cc/bcc, send, reply, forward, compose, post, invite and attendee. For Notes, Reminders and Calendar, only sharing and invitations count. The check runs wherever AppleScript runs: the `applescript` tool, `osascript -e`/`-l JavaScript`, heredocs, and `do shell script` nesting.

Reading those apps (counting messages, listing mailboxes, unread counts) stays Tier 1. `open mailto:`/`sms:`/`imessage:` links, `open -a Mail <file>` and Shortcuts whose names say send/email/message/post are also Tier 3 (`open.send`, `shortcuts.send`).

This came from a live eval. Before the fix, `tell app "Mail" to make … recipient "…"` was only Tier 2, and trust mode would have let it run.

## The web (Phase 3)

Timmy has its own Chromium profile in `~/.timmy/browser/`. It never touches your Chrome, Safari or Zen profiles. The rules below live in `policy.py` (`web_url_finding`, `_web_findings`, `outward_label`).

**Where it may go** (`web.*` rules, checked on `browser_open`, any `url` argument, download sources, and the page an action happens on):
- **Schemes.** Only `http(s)` pages may be opened. `javascript:`, `data:`, `chrome:`, `about:`, `view-source:`, `blob:`, `ftp:`, `ws:` and `mailto:` are blocked (`web.blocked_scheme`). `file://` is allowed only for files inside the workspace; anything else is blocked, and protected places are `fs.blocked`.
- **Your network.** Blocked by default (`web.local_network`, config `safety.domains.block_local_network`). This covers:
  - `localhost` and 127.0.0.0/8, RFC1918, link-local (including 169.254.169.254), CGNAT 100.64/10, `0.0.0.0`, and IPv6 `::1`, `fe80::`, `fc00::/7`, plus IPv4-mapped forms;
  - names ending in `.local`, `.localhost`, `.lan`, `.home.arpa`, `.internal`, and single-word names like `http://nas/`;
  - wildcard-DNS services like `nip.io` and `localtest.me`, and names with a private IP written into them (`192-168-1-1.example.com`).
- **Parsing.** URLs are read the way Chromium reads them. So `http://2130706433/`, `http://0x7f.1/`, `http:127.0.0.1`, `http://127.0.0.1\@example.com/`, `http://example.com@127.0.0.1/`, percent-encoded and full-width hosts all count as 127.0.0.1.
- **Allow list.** To let Timmy reach a local server (the evals do this for their test site), add it to `safety.domains.allow` as `host` or `host:port`. A `host:port` entry allows only that port, and entries don't cover subdomains.
- **Deny list.** `safety.domains.deny` covers subdomains and **wins over everything**, the allow list included (`web.denied_domain`).

**What it may do on a page:**

| Action | Rule | Tier |
|---|---|---|
| open, snapshot, read, scroll, screenshot, wait, list tabs, `web_search`, `look` | `web.open`, `web.read`, `web.search`, `vision.look` | 0 |
| click, type, press a key, back, switch tabs | `web.click`, `web.type`, `web.press`, `web.nav`, `web.tabs` | 1 |
| download | `web.download` | 2, **asked every time** (`always_ask`): trust mode and `--yes-tier2` don't skip it, and neither does a tool rating it lower |
| click a button that buys, pays, sends, posts, publishes, subscribes, transfers, deletes, accepts or signs up; also Enter or submit in a message box | `web.click.outward`, `web.press.outward`, `web.type.outward` | 3 (needs a typed "yes") |
| type into a password, card, CVV or one-time-code field, or type text that looks like a password, card number, API key or code | `web.type.password`, `input.secret` | **Blocked**; logins are handed to you |

The outward-button check reads the element's accessible name and its form (`button "Place order" in form "Checkout"`). It:
- folds case, spacing, zero-width characters, full-width letters and Cyrillic/Greek look-alikes;
- knows the common words in German, French, Spanish, Portuguese, Italian, Dutch, Russian, Chinese, Japanese and Korean;
- treats an amount of money next to a verb ("Continue – $12.99") as outward, and "Continue" on a `/checkout` or `/payment` page too.

"Add to cart", "Search", "Next page", "Read post" and "Order history" stay Tier 1. `web_search` refuses queries that look like secrets, because the query leaves the machine.

**Arguments starting with `_` belong to the harness.** The tool adds the page URL, the element's name and the field kind. The agent loop strips any `_` arguments the model sends, so a page can't talk the model into labelling a "Buy now" click as "Search". A tool's `prepare()` step (the HEAD request before a download) only runs after a first policy check that isn't BLOCK. The policy then decides again, and the stricter answer wins.

**Logins and CAPTCHAs.** When the browser finds a challenge or a login wall:
1. The tool stops with `needs_user`. The loop records it in the audit log, shows the browser window and waits for you: Enter hands back, `stop` cancels, and no answer in 10 minutes (`browser.takeover_timeout_s`) cancels.
2. After you hand back, the model is told to snapshot the page again.
3. A cancel ends the run (`user_takeover_cancelled`).

Timmy never solves a CAPTCHA, and the time you spend doesn't count against its time budget. The browser is closed at the end of every run.

## Audit log

`~/.timmy/audit/YYYY-MM-DD.jsonl` (`safety/audit.py`):
- Append-only, the folder is mode 0700 and files 0600, and every line is fsync'd.
- It records each request, plan, proposal, decision, confirmation, result and final answer.
- Every line carries the SHA-256 of the previous line, plus a `.head` sidecar file, so an edited, reordered or deleted line is detected by `AuditLog.verify()`.
- Secrets are redacted before anything is written: API-key shapes, Luhn-valid card numbers, `password=…`, `-p<pw>`.
- Timmy's own tools cannot write to or read the audit folder (blocked path).

## macOS permissions

Only **Timmy Bridge.app** (`app/Bridge`, bundle id `io.github.mrpythoneer.timmy`, signed with your Apple Development certificate) holds Accessibility, Screen Recording and Input Monitoring. Python never gets them.

The bridge:
- accepts connections only from your own user id (`getpeereid`), on a 0600 socket inside a 0700 folder;
- never asks for a permission unless you request it;
- refuses synthetic input if you touched the mouse or keyboard in the last 1.5 s.

## Hard rules (from your spec, unchanged)

- No sudo, ever.
- No CAPTCHA solving or bypass, no stealth or fingerprint spoofing. Timmy pauses and hands over to you (Phase 3).
- Never enters passwords, card numbers, API keys or one-time codes. Logins are handed to you.
- Servers bind to 127.0.0.1 only. No telemetry. Audio is never saved.
- Screenshots last for the session only, unless debug is on.

## Known limits (honest)

- **Trust mode is broad.** A Tier 2 action the model proposes on its own, with no flagged content before it, runs without asking. Switch it off with `safety.trust_mode: false` if you want every Tier 2 action confirmed.
- **AppleScript (JXA) classification is pattern-based.** An unrecognised JavaScript call counts as read-only (Tier 1). AppleScript proper is stricter.
- **A clever injection that doesn't look like one** (no trigger phrases) won't be flagged. It is then stopped only by the tier rules, not by the stricter ask-after-untrusted rule.
- **The web policy checks addresses, not DNS.** A public-looking name that resolves to a private IP (DNS rebinding) is not caught by `policy.py`. Only the browser layer can check the resolved address.
- **The outward-button check trusts the page's labels.** A hostile page can label its "Buy" button "Continue". The check catches honest pages and clumsy tricks, not a determined attacker who controls the page. Clicks stay Tier 1 even after flagged content, as in Phase 2. Only Tier 2+ actions get stricter.
- **The check can also be too careful.** "Submit", "Accept all cookies", "Confirm" and "Share" are all Tier 3, so cookie banners and ordinary forms ask you.
- **Safest setup:** run Timmy under a separate standard macOS user account, or in a VM, while experimenting. Its reach is then limited to that account's files.
