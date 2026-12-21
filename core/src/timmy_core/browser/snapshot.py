"""Compact page snapshots for the model.

Input is the tree from Playwright's ``page.aria_snapshot_json(mode="ai")``
(verified in playwright 1.66.1: nodes are dicts with ``role``, ``name``,
``text``, ``children``, state flags, ``url``/``placeholder`` props, ``ref`` and
``cursor``; plain strings are text fragments). Refs (``e12``, ``f1e3`` inside
iframes) are Playwright's own and resolve with ``page.get_by_ref``.

Output is one element per line, e.g.::

    e12 button "Submit"
    e13 textbox "Email" [value=a@b.c]
    e14 link "Pricing" → /pricing
    e15 textbox "Password" [password: Timmy won't type here]

Pure functions only (no Playwright imports), so they are easy to test.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

INTERACTIVE = {
    "button", "link", "textbox", "searchbox", "checkbox", "radio", "combobox", "listbox",
    "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "switch", "slider", "spinbutton",
    "treeitem", "option", "gridcell", "columnheader", "rowheader", "scrollbar",
}
# roles that only count as interactive when the page marks them clickable
WEAK_INTERACTIVE = {"option", "gridcell", "columnheader", "rowheader"}
TEXT_ENTRY = {"textbox", "searchbox", "spinbutton", "combobox"}
# block elements shown as one line, with inline links/buttons kept as [eN role "name"]
ONE_LINE = {"paragraph", "listitem", "row", "heading", "caption", "term", "definition", "blockquote",
            "status", "alert", "note", "cell", "label", "legend", "time", "code", "emphasis", "strong",
            "deletion", "insertion", "subscript", "superscript", "mark"}
# containers worth a marker line (their ref is useful for browser_read(ref))
SECTIONS = {"form", "dialog", "alertdialog", "main", "article", "region", "navigation", "table",
            "list", "tablist", "menu", "menubar", "toolbar", "search", "complementary", "banner",
            "contentinfo", "grid", "tree", "group", "radiogroup", "tabpanel", "figure"}
NAMED_ONLY_SECTIONS = {"group", "region", "list", "figure", "toolbar"}   # skip these when unnamed

SECRET_NOTE = {"password": "password: Timmy won't type here",
               "one-time code": "one-time code: Timmy won't type here",
               "card": "card field: Timmy won't type here"}

NAME_CAP, VALUE_CAP, LINE_CAP, URL_CAP = 100, 60, 300, 90


@dataclass
class RefInfo:
    ref: str
    role: str
    name: str = ""
    form: str = ""            # name of the closest form/dialog around it, if any
    url: str = ""
    secret: str | None = None  # "password" | "one-time code" | "card"
    interactive: bool = False

    def describe(self) -> str:
        s = f'{self.role} "{self.name}"' if self.name else self.role
        if self.form:
            s += f' in {self.form}'
        return s


@dataclass
class Rendered:
    lines: list[str] = field(default_factory=list)
    refs: dict[str, RefInfo] = field(default_factory=dict)

    @property
    def interactive_count(self) -> int:
        return sum(1 for r in self.refs.values() if r.interactive)


def _cap(s: str, n: int) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _q(s: str) -> str:
    return '"' + _cap(s, NAME_CAP).replace('"', "'") + '"'


def is_interactive(node: dict) -> bool:
    if not node.get("ref"):
        return False
    role = node.get("role", "")
    if role in WEAK_INTERACTIVE:
        return node.get("cursor") == "pointer"
    return role in INTERACTIVE or node.get("cursor") == "pointer"


def _flags(node: dict, secret: str | None) -> str:
    out: list[str] = []
    role = node.get("role", "")
    if secret:
        out.append(SECRET_NOTE.get(secret, f"{secret}: Timmy won't type here"))
    elif role in TEXT_ENTRY and node.get("text"):
        out.append(f"value={_cap(node['text'], VALUE_CAP)}")
    if node.get("placeholder") and not node.get("text"):
        out.append(f"placeholder={_cap(node['placeholder'], 40)}")
    chk = node.get("checked")
    if chk is True:
        out.append("checked")
    elif chk == "mixed":
        out.append("mixed")
    elif chk in (False, None) and role in ("checkbox", "radio", "switch", "menuitemcheckbox", "menuitemradio"):
        out.append("unchecked")   # Playwright's ai snapshot omits "checked" for an off control
    for flag in ("selected", "disabled", "required", "invalid"):
        if node.get(flag):
            out.append(flag)
    if node.get("pressed") is True:
        out.append("pressed")
    if "expanded" in node:
        out.append("expanded" if node["expanded"] else "collapsed")
    if role == "combobox" or role == "listbox":
        opts = [c for c in node.get("children") or [] if isinstance(c, dict) and c.get("role") == "option"]
        sel = [o.get("name", "") for o in opts if o.get("selected")]
        if sel and not node.get("text"):
            out.append(f"value={_cap(sel[0], VALUE_CAP)}")
        if opts:
            names = [_cap(o.get("name", ""), 30) for o in opts[:8]]
            more = f", … +{len(opts) - 8}" if len(opts) > 8 else ""
            out.append("options: " + ", ".join(names) + more)
    return " ".join(f"[{f}]" for f in out)


def _text_of(node) -> str:
    """All text under a node, flattened (used for names of unnamed clickables)."""
    if isinstance(node, str):
        return node
    parts = []
    if node.get("name"):
        return node["name"]
    if node.get("text"):
        parts.append(str(node["text"]))
    for c in node.get("children") or []:
        parts.append(_text_of(c))
    return " ".join(p for p in parts if p)


class _Renderer:
    def __init__(self, secrets: dict[str, str] | None):
        self.secrets = secrets or {}
        self.out = Rendered()

    # -- refs bookkeeping
    def _note(self, node: dict, form: str, interactive: bool) -> None:
        ref = node.get("ref")
        if not ref:
            return
        name = node.get("name") or ""
        if not name and interactive:
            name = _cap(_text_of(node), NAME_CAP)
        self.out.refs[ref] = RefInfo(ref=ref, role=node.get("role", ""), name=name, form=form,
                                     url=str(node.get("url") or ""), secret=self.secrets.get(ref),
                                     interactive=interactive)

    def _note_all(self, node, form: str) -> None:
        """Register every ref in a subtree (rendered inline or skipped)."""
        if isinstance(node, dict):
            if node.get("ref") and node["ref"] not in self.out.refs:
                self._note(node, form, is_interactive(node))
            for c in node.get("children") or []:
                self._note_all(c, form)

    # -- one element
    def item(self, node: dict) -> str:
        role = node.get("role", "")
        ref = node.get("ref", "")
        name = node.get("name") or ""
        if not name and role not in TEXT_ENTRY:
            name = _text_of(node)
        s = f"{ref} {role}"
        if name:
            s += " " + _q(name)
        fl = _flags(node, self.secrets.get(ref))
        if fl:
            s += " " + fl
        if node.get("url"):
            s += " → " + _cap(str(node["url"]), URL_CAP)
        return s

    def inline(self, node, form: str) -> str:
        if isinstance(node, str):
            return node
        role = node.get("role", "")
        if role == "text":
            return str(node.get("text") or "")
        if is_interactive(node):
            self._note(node, form, True)
            return "[" + self.item(node) + "]"
        self._note(node, form, False)
        if role == "img":
            return f"[img {_q(node['name'])}]" if node.get("name") else ""
        parts = []
        if node.get("text"):
            parts.append(str(node["text"]))
        elif node.get("name") and role not in ("generic", "row", "list", "listitem", "paragraph"):
            parts.append(str(node["name"]))
        for c in node.get("children") or []:
            t = self.inline(c, form)
            if t:
                parts.append(t)
        sep = " | " if role == "row" else " "
        return sep.join(p.strip() for p in parts if p and p.strip())

    def block(self, node, form: str, indent: str) -> None:
        lines = self.out.lines
        if isinstance(node, str):
            t = _cap(node, LINE_CAP)
            if t:
                lines.append(indent + t)
            return
        role = node.get("role", "")
        if role == "text":
            t = _cap(node.get("text") or "", LINE_CAP)
            if t:
                lines.append(indent + t)
            return
        kids = node.get("children") or []

        if is_interactive(node):
            self._note(node, form, True)
            lines.append(indent + self.item(node))
            # a clickable container (card, row) may hold other controls: show them too
            if role not in ("combobox", "listbox") and any(_has_interactive(c) for c in kids):
                for c in kids:
                    if _has_interactive(c):
                        self.block(c, form, indent + "  ")
            else:
                for c in kids:
                    self._note_all(c, form)
            return

        if role == "iframe":
            self._note(node, form, False)
            lines.append(indent + f"{node.get('ref', '')} iframe".strip() + ":")
            for c in kids:
                self.block(c, form, indent + "  ")
            return

        if role == "img":
            self._note(node, form, False)
            if node.get("name"):
                lines.append(indent + f"img {_q(node['name'])}")
            return

        if role == "heading":
            self._note(node, form, False)
            lvl = node.get("level") or ""
            txt = node.get("name") or self.inline({"role": "generic", "children": kids}, form)
            lines.append(indent + f"{'#' * int(lvl) if str(lvl).isdigit() else '#'} {_cap(txt, LINE_CAP)}")
            for c in kids:
                self._note_all(c, form)
            return

        if role in ONE_LINE:
            self._note(node, form, False)
            txt = self.inline(node, form)
            if txt:
                prefix = {"listitem": "• ", "alert": "ALERT: ", "status": "status: ", "row": "| "}.get(role, "")
                lines.append(indent + prefix + _cap(txt, LINE_CAP))
            return

        if role in SECTIONS and (node.get("name") or role not in NAMED_ONLY_SECTIONS):
            self._note(node, form, False)
            label = f"{node.get('ref', '')} {role}".strip()
            if node.get("name"):
                label += " " + _q(node["name"])
            lines.append(indent + f"[{label}]")
            if role in ("form", "dialog", "alertdialog") :
                form = f'{role} "{_cap(node.get("name") or "", 40)}"' if node.get("name") else role
            for c in kids:
                self.block(c, form, indent)
            return

        # generic containers: text, then children
        self._note(node, form, False)
        if node.get("text"):
            t = _cap(str(node["text"]), LINE_CAP)
            if t:
                lines.append(indent + t)
        for c in kids:
            self.block(c, form, indent)


def _has_interactive(node) -> bool:
    if not isinstance(node, dict):
        return False
    if is_interactive(node):
        return True
    return any(_has_interactive(c) for c in node.get("children") or [])


def render(tree, *, secrets: dict[str, str] | None = None) -> Rendered:
    """Turn an ai-mode aria JSON tree (a node or a list of nodes) into compact lines + a ref table."""
    r = _Renderer(secrets)
    nodes = tree if isinstance(tree, list) else [tree]
    for n in nodes:
        r.block(n, "", "")
    # drop exact duplicate neighbouring lines, and label text that the next control repeats
    lines = r.out.lines
    dedup: list[str] = []
    for i, ln in enumerate(lines):
        if dedup and dedup[-1] == ln:
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        bare = ln.strip()
        if bare and not _REF_LINE.match(bare) and len(bare) <= NAME_CAP and _REF_LINE.match(nxt.strip()) \
                and f'"{bare.replace(chr(34), chr(39))}"' in nxt:
            continue
        dedup.append(ln)
    r.out.lines = dedup
    return r.out


_REF_LINE = re.compile(r"^(f\d+)?e\d+ ")


def text_refs(tree) -> list[str]:
    """Refs of text-entry fields (the ones that might be password inputs)."""
    found: list[str] = []

    def walk(n):
        if isinstance(n, dict):
            if n.get("ref") and n.get("role") in TEXT_ENTRY:
                found.append(n["ref"])
            for c in n.get("children") or []:
                walk(c)
    for n in (tree if isinstance(tree, list) else [tree]):
        walk(n)
    return found


def paginate(lines: list[str], max_chars: int) -> list[list[str]]:
    """Split lines into parts of at most ``max_chars`` characters (a too-long line is cut)."""
    max_chars = max(200, int(max_chars))
    parts: list[list[str]] = [[]]
    size = 0
    for ln in lines:
        if len(ln) > max_chars - 1:
            ln = ln[: max_chars - 2] + "…"
        if size + len(ln) + 1 > max_chars and parts[-1]:
            parts.append([])
            size = 0
        parts[-1].append(ln)
        size += len(ln) + 1
    return parts


def chunk_text(text: str, max_chars: int) -> list[str]:
    """Split prose into chunks at paragraph, then line, then hard boundaries."""
    max_chars = max(200, int(max_chars))
    text = text.strip()
    if not text:
        return [""]
    chunks: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        pieces = [para]
        if len(para) > max_chars:
            pieces = []
            for ln in para.split("\n"):
                while len(ln) > max_chars:
                    cut = ln.rfind(" ", 0, max_chars)
                    cut = cut if cut > max_chars // 2 else max_chars
                    pieces.append(ln[:cut])
                    ln = ln[cut:].lstrip()
                pieces.append(ln)
        for p in pieces:
            sep = "\n\n" if cur and p is para else ("\n" if cur else "")
            if len(cur) + len(sep) + len(p) > max_chars and cur:
                chunks.append(cur)
                cur, sep = "", ""
            cur += sep + p
    if cur:
        chunks.append(cur)
    return chunks


def part_footer(part: int, total: int, tool: str) -> str:
    if total <= 1:
        return ""
    if part < total:
        return f"[part {part}/{total}, ask for part={part + 1}: {tool}(part={part + 1})]"
    return f"[part {part}/{total}, last part]"


__all__ = ["RefInfo", "Rendered", "render", "text_refs", "paginate", "chunk_text", "part_footer",
           "is_interactive", "INTERACTIVE", "SECRET_NOTE"]
