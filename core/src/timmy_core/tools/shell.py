"""run_shell: one zsh command, own process group, scrubbed env, hard timeout."""
from __future__ import annotations

import asyncio
import os
import re
import signal
from pathlib import Path

from ..safety import sandbox
from .base import Tier, Tool, ToolContext, ToolResult, params, short

MAX_TIMEOUT_S = 300.0
DEFAULT_TIMEOUT_S = 30.0
_KEEP_BYTES = 1_000_000          # head kept in memory; a rolling tail of the same size

_SECRET_ENV = re.compile(r"(_TOKEN|_KEY|_SECRET)$|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|API_?KEY",
                         re.IGNORECASE)
_RM = re.compile(r"(^|[\s;&|(`$])(/bin/|/usr/bin/)?rm(\s|$)")


def scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """os.environ minus anything that looks like a credential, plus quiet tool settings."""
    env = {k: v for k, v in os.environ.items() if not _SECRET_ENV.search(k)}
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin")
    env.setdefault("LANG", "en_US.UTF-8")
    env.update({"TERM": "dumb", "PAGER": "cat", "GIT_PAGER": "cat", "NO_COLOR": "1",
                "GIT_TERMINAL_PROMPT": "0", "HOMEBREW_NO_AUTO_UPDATE": "1"})
    if extra:
        env.update(extra)
    return env


def resolve_cwd(cwd: str | None, ctx: ToolContext) -> Path:
    if not cwd:
        return Path(ctx.workspace).expanduser()
    p = Path(os.path.expandvars(cwd)).expanduser()
    if not p.is_absolute():
        p = Path(ctx.workspace).expanduser() / p
    return p.resolve()


def _killpg(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def run_process(argv: list[str], *, cwd: Path, env: dict[str, str], timeout_s: float,
                      stdin_data: bytes | None = None) -> dict:
    """Run argv in its own session; merge stdout+stderr; kill the whole group on timeout.

    Returns {"exit_code", "output", "timed_out", "cut_bytes"}.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), env=env, start_new_session=True,
        stdin=asyncio.subprocess.PIPE if stdin_data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    head = bytearray()
    tail = bytearray()
    cut = 0

    async def reader() -> None:
        nonlocal cut, tail
        assert proc.stdout is not None
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                return
            room = _KEEP_BYTES - len(head)
            if room > 0:
                head.extend(chunk[:room])
                chunk = chunk[room:]
            if chunk:
                tail.extend(chunk)
                if len(tail) > _KEEP_BYTES:
                    extra = len(tail) - _KEEP_BYTES
                    cut += extra
                    del tail[:extra]

    async def exited() -> None:
        # proc.wait() also waits for the pipes to close, which a background child can
        # hold open forever; returncode is set as soon as the main process exits.
        while proc.returncode is None:
            await asyncio.sleep(0.02)

    read_task = asyncio.create_task(reader())
    timed_out = False
    try:
        if stdin_data is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_data)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            proc.stdin.close()
        await asyncio.wait_for(exited(), timeout=timeout_s)
        # The main process is done; give leftover background children a moment to
        # close the pipe, then take the rest of the group down.
        try:
            await asyncio.wait_for(asyncio.shield(read_task), timeout=2.0)
        except asyncio.TimeoutError:
            _killpg(proc.pid, signal.SIGKILL)
    except asyncio.TimeoutError:
        timed_out = True
        _killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(exited(), timeout=1.5)
        except asyncio.TimeoutError:
            pass
        _killpg(proc.pid, signal.SIGKILL)
        try:
            await asyncio.wait_for(exited(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
    except BaseException:           # Stop pressed (cancelled) or anything unexpected: nothing keeps running
        _killpg(proc.pid, signal.SIGKILL)
        read_task.cancel()
        raise
    try:
        await asyncio.wait_for(read_task, timeout=2.0)
    except asyncio.TimeoutError:
        read_task.cancel()
    except BaseException:
        _killpg(proc.pid, signal.SIGKILL)
        read_task.cancel()
        raise
    text = head.decode("utf-8", "replace")
    if cut:
        text += f"\n[… {cut} bytes of output dropped …]\n"
    text += tail.decode("utf-8", "replace")
    return {"exit_code": proc.returncode, "output": text, "timed_out": timed_out, "cut_bytes": cut}


SDEF_GUARD = ('sdef() { local d=("${@[-1]}"/Contents/Resources/*.sdef(N)); if (( $#d )) || [[ "${@[-1]}" == *.sdef ]]; '
              'then /usr/bin/sdef "$@"; else print -u2 "no scripting dictionary file in ${@[-1]}"; return 1; fi }\n')


class RunShell(Tool):
    name = "run_shell"
    description = ("Run one shell command with zsh in the workspace (or cwd). Returns the merged "
                   "stdout/stderr and the exit code. Use fs_trash instead of rm.")
    parameters = params({
        "command": {"type": "string", "description": "the zsh command line"},
        "cwd": {"type": "string", "description": "working directory; default: the workspace"},
        "timeout_s": {"type": "number", "description": "seconds before it is killed (default 30, max 300)"},
    }, ["command"])
    category = "os"
    timeout_s = DEFAULT_TIMEOUT_S
    output_cap = 8000
    priority = 1

    def run_timeout(self, args: dict) -> float:
        t = args.get("timeout_s") or DEFAULT_TIMEOUT_S
        try:
            t = float(t)
        except (TypeError, ValueError):
            t = DEFAULT_TIMEOUT_S
        return max(1.0, min(t, MAX_TIMEOUT_S))

    def classify(self, args: dict, ctx: ToolContext) -> tuple[Tier, str, str, bool]:
        """Ask the safety module; anything that goes wrong counts as Tier 2 (unknown)."""
        cmd = str(args.get("command", ""))
        try:
            from timmy_core.safety.policy import classify_shell
        except ImportError:
            return Tier.WIDE, "shell.unclassified", "the safety classifier is not available", False
        try:
            pol = ctx.policy if hasattr(ctx.policy, "classify_shell") else None  # use the user's config
            tier, rule, reason, blocked = classify_shell(cmd, resolve_cwd(args.get("cwd"), ctx), policy=pol)
        except Exception as e:  # never let a classifier bug lower the tier
            return Tier.WIDE, "shell.classifier_error", f"classifier error: {e}", False
        return Tier(int(tier)), rule, reason, bool(blocked)

    def sandbox_level(self, args: dict, ctx: ToolContext) -> tuple[str, frozenset[str]]:
        """How tightly to run it: by what the policy believed about it. Unsure = "contained"."""
        inspect = getattr(ctx.policy, "inspect_shell", None)
        if inspect is None:
            return "guard", frozenset()
        try:
            tier, _r, _w, _b, names = inspect(str(args.get("command", "")), resolve_cwd(args.get("cwd"), ctx))
        except Exception:
            return "contained", frozenset()
        return ("read" if tier == 0 else "contained" if tier == 1 else "guard"), names

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        tier, _rule, _reason, blocked = self.classify(args, ctx)
        return Tier.DANGEROUS if blocked else tier

    def plain(self, args: dict) -> str:
        cmd = str(args.get("command", ""))
        s = f"Run the shell command `{short(cmd, 120)}`"
        if args.get("cwd"):
            s += f" in {args['cwd']}"
        if _RM.search(cmd):
            s += " — this permanently deletes files (fs_trash would move them to the Trash instead)"
        return s + "."

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        cmd = args["command"]
        cwd = resolve_cwd(args.get("cwd"), ctx)
        if not args.get("cwd"):
            cwd.mkdir(parents=True, exist_ok=True)
        if not cwd.is_dir():
            return ToolResult(ok=False, output=f"cwd {cwd} is not a directory", data={"error": "bad_cwd"})
        timeout = self.run_timeout(args)
        from ..agent.focus import asked_to_open_something, focus_of
        fo = focus_of(ctx)
        # `sdef` launches an app that has no dictionary file (D-40), so only let it read files
        run = SDEF_GUARD + cmd
        if fo is not None and not asked_to_open_something(fo.request):
            run = 'open() { /usr/bin/open -g "$@" }\n' + run       # apps open in the background (D-39)
        level, names = self.sandbox_level(args, ctx)
        argv, extra = sandbox.wrap(["/bin/zsh", "-f", "-c", run], level, ctx.policy, names)
        r = await run_process(argv, cwd=cwd, env=scrubbed_env(extra), timeout_s=timeout)
        out = r["output"].rstrip("\n")
        if r["timed_out"]:
            out += f"\n[killed after {timeout:.0f} s timeout]"
        else:
            out += f"\n[exit {r['exit_code']}]"
        ok = (not r["timed_out"]) and r["exit_code"] == 0
        if argv[0] == sandbox.SANDBOX_EXEC and (note := sandbox.hint(out, level)):
            out += "\n" + note
        return ToolResult(ok=ok, output=out.lstrip("\n"), untrusted=True, source="shell",
                          data={"exit_code": r["exit_code"], "timed_out": r["timed_out"],
                                "cwd": str(cwd), "cut_bytes": r["cut_bytes"], "sandbox": level})
