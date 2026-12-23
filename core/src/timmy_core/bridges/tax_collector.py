"""Tax Collector, the user's own self-control app that locks the Mac over homework: reading its list and showing a task.
Nothing here unlocks, extends, completes or excuses anything, and it never starts the app: another copy of it (there are
build copies on this Mac) would close the user's apps."""
import json
import re
from pathlib import Path

from ._shared import iso, open_link, owed, owed_line, pick_owed, when
from .lib import Bridge, BridgeError, limit, run

bridge = Bridge("Tax Collector", "io.github.mrpythoneer.taxcollector", keep_open=True, about="""
Homework the user must prove is done, or the Mac locks. tasks lists what's owed, task_details one of them, todo the plain
to-do list, open_task shows one. Timmy can't hand in proof, ask for more time or unlock: only the user can, in the app.""")


@bridge.tool(0)
def tasks(count: int = 20) -> str:
    """The assignments still owed, soonest first; the late ones say LATE."""
    rows = owed()
    n = limit(count)
    return "\n".join(owed_line(t) for t in rows[:n]) + (f"\n({len(rows)} in all.)" if len(rows) > n else "") or "Nothing is owed."


@bridge.tool(0)
def task_details(title: str) -> str:
    """One owed assignment: instructions, checklist and what happened with its proof."""
    t = pick_owed(title)
    task, out = t["task"], [owed_line(t)]
    if task.get("details"):
        out.append(str(task["details"]).strip())
    out += [f"[{'x' if c.get('done') else ' '}] {c.get('text')}" for c in task.get("checklist") or []]
    for p in (task.get("proofs") or [])[-3:]:
        out.append(f"Proof from {when(iso(p['submittedAt']))}: {p.get('verdict') or 'not checked yet'}. {p.get('reason') or ''}".strip())
    return "\n".join(out)


@bridge.tool(0)
def todo() -> str:
    """The plain to-do list, which locks nothing."""
    try:
        rows = json.loads(Path("~/Library/Application Support/TaxCollector/todo.json").expanduser().read_text("utf-8"))
        return "\n".join(f"- {r['title']}" + (" (done)" if r.get("doneAt") or r.get("done") else "") for r in rows) or "The to-do list is empty."
    except FileNotFoundError:
        return "The to-do list is empty."
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise BridgeError(f"Couldn't read the to-do list: {e}") from None


@bridge.tool(1)
def open_task(title: str) -> str:
    """Show an owed assignment in Tax Collector."""
    t = pick_owed(title)
    said = run(["/usr/bin/lsappinfo", "info", "-only", "bundlepath", "-app", bridge.bundle], timeout=5)
    m = re.search(r'"LSBundlePath"="([^"]+\.app)"', said)
    if not m:
        raise BridgeError("Tax Collector isn't running, and Timmy doesn't start it. Ask the user to open it.")
    open_link(f"taxcollector://task/{t['id']}", Path(m.group(1)))      # exactly the copy that's running
    return f"Tax Collector shows {t['title']}."


SAMPLES = {"tasks": {"count": 5}, "task_details": {"title": "Essay"}, "todo": {}, "open_task": {"title": "Essay"}}
