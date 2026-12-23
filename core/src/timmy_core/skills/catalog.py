"""Skill discovery, SKILL.md parsing and the catalog the system prompt shows.

Format: Agent Skills (https://agentskills.io/specification). A skill is a folder
with a ``SKILL.md``: YAML frontmatter between ``---`` lines, then Markdown.

Frontmatter (spec):
- ``name`` (required): 1-64 chars of a-z, 0-9 and "-"; no leading, trailing or
  double hyphen; must match the folder name.
- ``description`` (required): 1-1024 chars, not blank.
- ``license``, ``compatibility`` (<= 500 chars), ``metadata`` (string map),
  ``allowed-tools`` (space-separated string): optional.

Timmy's extension lives under ``metadata.timmy`` (docs/phase4-contracts.md §4):
- ``tools``: built-in tool names made visible while the skill is active;
- ``python_tools``: ``module.Class`` paths to Tool classes in the skill folder;
- ``mcp``: ``{command, args, env, tier_map, default_tier}``.
The spec says metadata values are strings; ``timmy`` is the one mapping allowed.

Loading is lenient, as https://agentskills.io/integrate-skills recommends: a skill
is skipped only when it can't be used at all (no frontmatter, bad YAML, no usable
name or description). Everything else becomes a warning. ``strict=True`` turns
every rule into an error (the built-in skills are tested that way).

Built-in skills (``<repo>/skills``) are loaded first and win name clashes: a
user skill can't shadow one. Their bodies count as trusted text; user skills'
bodies are returned to the model as untrusted.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import yaml

CHARS_PER_TOKEN = 3.5          # same estimate as agent/prompt.py
CATALOG_TOKENS = 360           # contract was ~250; raised for app-control, mcp-builder, messages (D-24).
                               # The catalog sits in the cached system-prompt prefix, so it costs once.
LINE_CHARS = 100               # contract: each description truncated to about 100 chars

NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_KNOWN_FIELDS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
_PY_PATH = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)+$")


class SkillError(ValueError):
    """The SKILL.md can't be used (or, in strict mode, breaks a spec rule)."""


@dataclass
class McpSpec:
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    tier_map: dict[str, int] = field(default_factory=dict)
    default_tier: int = 2


@dataclass
class Skill:
    name: str
    description: str
    body: str
    path: Path                     # the skill's folder
    builtin: bool
    license: str | None = None
    compatibility: str | None = None
    metadata: dict = field(default_factory=dict)
    allowed_tools: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)          # metadata.timmy.tools
    python_tools: list[str] = field(default_factory=list)   # metadata.timmy.python_tools
    mcp: McpSpec | None = None                              # metadata.timmy.mcp
    listed: bool = True       # metadata.timmy.listed: false keeps it out of the prompt catalog (app drawers);
                              # still found by find_tools and opened by activate_skill
    warnings: list[str] = field(default_factory=list)

    @property
    def runs_code(self) -> bool:
        return bool(self.python_tools or self.mcp)

    def summary(self, limit: int = LINE_CHARS) -> str:
        """The catalog line's text: the description's first sentence, cut to ``limit`` chars."""
        d = " ".join(self.description.split())
        m = re.search(r"(?<=[.!?])\s", d)
        first = d[:m.start()] if m else d
        return clip(first, limit)


def clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: max(1, limit - 1)]
    if " " in cut[limit // 2:]:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-") + "…"


def estimate_tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) + 1


# ---------------------------------------------------------------- parsing

def split_frontmatter(text: str) -> tuple[str, str]:
    """(frontmatter yaml, body). Raises SkillError when there is no frontmatter."""
    t = text.lstrip("\ufeff")
    lines = t.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise SkillError("SKILL.md must start with a '---' frontmatter block")
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1:])
    raise SkillError("the frontmatter block is never closed with '---'")


def parse_skill(skill_md: Path, *, builtin: bool = False, strict: bool = False) -> Skill:
    """Parse and validate one SKILL.md. Raises SkillError if it can't be used."""
    skill_md = Path(skill_md)
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise SkillError(f"can't read {skill_md}: {e}") from None
    fm_text, body = split_frontmatter(text)
    try:
        fm = yaml.safe_load(fm_text)
    except yaml.YAMLError as e:
        raise SkillError(f"the frontmatter is not valid YAML: {str(e).splitlines()[0]}") from None
    if not isinstance(fm, dict):
        raise SkillError("the frontmatter must be a YAML mapping")

    warnings: list[str] = []

    def problem(msg: str, *, fatal: bool = False) -> None:
        if fatal or strict:
            raise SkillError(msg)
        warnings.append(msg)

    name = fm.get("name")
    if not isinstance(name, str) or not name:
        raise SkillError("'name' is required")
    if len(name) > 64:
        problem(f"'name' is {len(name)} chars; the limit is 64", fatal=True)
    if not NAME_RE.match(name):
        problem(f"'name' {name!r} may only use a-z, 0-9 and single hyphens, not at the start or end", fatal=True)
    folder = skill_md.parent.name
    if folder != name:
        problem(f"'name' {name!r} must match its folder name {folder!r}")

    desc = fm.get("description")
    if not isinstance(desc, str) or not desc.strip():
        raise SkillError("'description' is required and can't be blank")
    if len(desc) > 1024:
        problem(f"'description' is {len(desc)} chars; the limit is 1024")
        desc = desc[:1024]

    lic = fm.get("license")
    if lic is not None and not isinstance(lic, str):
        problem("'license' must be a string")
        lic = str(lic)
    comp = fm.get("compatibility")
    if comp is not None:
        if not isinstance(comp, str) or not comp.strip():
            problem("'compatibility' must be a non-empty string")
            comp = str(comp)
        elif len(comp) > 500:
            problem(f"'compatibility' is {len(comp)} chars; the limit is 500")
    allowed = fm.get("allowed-tools")
    allowed_list: list[str] = []
    if allowed is not None:
        if isinstance(allowed, str):
            allowed_list = allowed.split()
        else:
            problem("'allowed-tools' must be a space-separated string")
    unknown = sorted(set(fm) - _KNOWN_FIELDS)
    if unknown:
        problem(f"unknown frontmatter fields: {', '.join(map(str, unknown))}")

    meta = fm.get("metadata")
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        problem("'metadata' must be a mapping")
        meta = {}
    for k, v in meta.items():
        if k == "timmy":
            continue
        if not isinstance(k, str) or not isinstance(v, str):
            problem(f"metadata {k!r} must map a string to a string")

    skill = Skill(name=name, description=desc.strip(), body=body.strip(), path=skill_md.parent.resolve(),
                  builtin=builtin, license=lic, compatibility=comp, metadata=meta, allowed_tools=allowed_list,
                  warnings=warnings)
    _parse_timmy(skill, meta.get("timmy"), problem)
    return skill


def _parse_timmy(skill: Skill, tm: Any, problem) -> None:
    if tm is None:
        return
    if not isinstance(tm, dict):
        problem("metadata.timmy must be a mapping")
        return
    unknown = sorted(set(tm) - {"tools", "python_tools", "mcp", "listed"})
    if "listed" in tm:
        if isinstance(tm["listed"], bool):
            skill.listed = tm["listed"]
        else:
            problem("metadata.timmy.listed must be true or false")
    if unknown:
        problem(f"unknown metadata.timmy fields: {', '.join(map(str, unknown))}")
    tools = tm.get("tools") or []
    if not isinstance(tools, list) or not all(isinstance(t, str) and t for t in tools):
        problem("metadata.timmy.tools must be a list of tool names")
    else:
        skill.tools = list(dict.fromkeys(tools))
    py = tm.get("python_tools") or []
    if not isinstance(py, list):
        problem("metadata.timmy.python_tools must be a list of 'module.Class' paths")
    else:
        for p in py:
            if isinstance(p, str) and _PY_PATH.match(p):
                skill.python_tools.append(p)
            else:
                problem(f"python_tools entry {p!r} must look like 'module.Class'")
    mcp = tm.get("mcp")
    if mcp is not None:
        spec = _parse_mcp(mcp, problem)
        if spec is not None:
            skill.mcp = spec


def _parse_mcp(m: Any, problem) -> McpSpec | None:
    if not isinstance(m, dict):
        problem("metadata.timmy.mcp must be a mapping")
        return None
    cmd = m.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        problem("metadata.timmy.mcp.command is required")
        return None
    args = m.get("args") or []
    if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) for a in args):
        problem("metadata.timmy.mcp.args must be a list of strings")
        return None
    env = m.get("env") or {}
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, (str, int, float))
                                            for k, v in env.items()):
        problem("metadata.timmy.mcp.env must map strings to strings")
        return None

    def tier(v: Any, what: str) -> int | None:
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 3:
            problem(f"{what} must be a tier from 0 to 3")
            return None
        return v

    default = m.get("default_tier", 2)
    default = tier(default, "metadata.timmy.mcp.default_tier")
    tm = m.get("tier_map") or {}
    tiers: dict[str, int] = {}
    if not isinstance(tm, dict):
        problem("metadata.timmy.mcp.tier_map must map tool names to tiers")
    else:
        for k, v in tm.items():
            t = tier(v, f"tier_map[{k!r}]")
            if t is not None:
                tiers[str(k)] = t
    return McpSpec(command=cmd, args=[str(a) for a in args], env={k: str(v) for k, v in env.items()},
                   tier_map=tiers, default_tier=2 if default is None else default)


# ---------------------------------------------------------------- catalog

_WORD = re.compile(r"[a-z0-9]+")


_STOP = {"a", "an", "the", "my", "me", "i", "you", "your", "it", "its", "is", "are", "was", "be", "to", "of", "in",
         "on", "at", "for", "with", "and", "or", "but", "this", "that", "these", "those", "what", "whats", "which",
         "who", "how", "when", "where", "do", "does", "can", "could", "please", "some", "any", "all", "from", "by",
         "up", "out", "about", "into", "use", "user", "s", "t", "no", "not", "as", "so", "if", "than", "then",
         "one", "get", "want", "need"}


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and re.search(r"(s|x|z|ch|sh)es$", w):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    if len(w) > 5 and w.endswith("ing"):
        return w[:-3]
    if len(w) > 4 and w.endswith("ed"):
        return w[:-2]
    return w


def words(text: str) -> set[str]:
    """Lower-cased, lightly stemmed content words (stop words dropped)."""
    raw = _WORD.findall(text.lower().replace("_", " ").replace("-", " ").replace("'", ""))
    return {_stem(w) for w in raw if w not in _STOP}


def score(query: str, name: str, description: str) -> float:
    """Keyword match of ``query`` against a name (weight 3) and a description (weight 1)."""
    q = words(query)
    if not q:
        return 0.0
    n, d = words(name), words(description)
    s = 0.0
    for w in q:
        if w in n:
            s += 3
        elif w in d:
            s += 1
        elif len(w) >= 4 and any(x.startswith(w) or (len(x) >= 4 and w.startswith(x)) for x in n | d):
            s += 0.5
    return s


class Catalog:
    def __init__(self, skills: Iterable[Skill] = (), warnings: Iterable[str] = ()):
        self.skills: dict[str, Skill] = {}
        self.warnings: list[str] = list(warnings)
        for s in skills:
            if s.name in self.skills:
                self.warnings.append(f"skill {s.name!r} at {s.path} is ignored: {self.skills[s.name].path} "
                                     "already has that name")
                continue
            self.skills[s.name] = s
        self._text: dict[int, str] = {}

    def __len__(self) -> int:
        return len(self.skills)

    def listed_names(self) -> list[str]:
        return [n for n, s in self.skills.items() if s.listed]

    def names(self) -> list[str]:
        return list(self.skills)

    def get(self, name: str) -> Skill | None:
        return self.skills.get(name)

    def catalog_text(self, budget_tokens: int = CATALOG_TOKENS) -> str:
        """The skill lines for the system prompt, within ``budget_tokens`` (estimated).

        One ``- name: first sentence`` line per skill (about 100 chars). Over budget the
        descriptions are cut shorter (down to 30 chars); still over, only the names are
        listed and ``find_tools`` searches the descriptions.
        """
        if budget_tokens in self._text:
            return self._text[budget_tokens]
        text = self._build_text(budget_tokens)
        self._text[budget_tokens] = text
        return text

    def _build_text(self, budget: int) -> str:
        if not self.skills:
            return ""
        skills = [s for s in self.skills.values() if s.listed]
        hidden = len(self.skills) - len(skills)
        head = "Skills: activate_skill(name) opens one and adds its tools; find_tools(query) searches."
        if hidden:
            head += f" Every installed app also has a drawer named app-<name> ({hidden}; find_tools finds them)."
        if not skills:
            return head
        for cap in (LINE_CHARS, 80, 70, 60, 50, 45, 40, 35, 30):
            text = head + "".join(f"\n- {s.name}: {s.summary(cap)}" for s in skills)
            if estimate_tokens(text) <= budget:
                return text
        names = [s.name for s in skills]
        head = "Skills (activate_skill(name) opens one; find_tools(query) searches them): "
        for k in range(len(names), 0, -1):
            more = f", +{len(names) - k} more" if k < len(names) else ""
            text = head + ", ".join(names[:k]) + more
            if estimate_tokens(text) <= budget:
                return text
        return "Skills: use find_tools(query) to search them, activate_skill(name) to open one."

    def search(self, query: str, k: int = 5) -> list[tuple[float, Skill]]:
        hits = [(score(query, s.name, s.description), s) for s in self.skills.values()]
        hits = [h for h in hits if h[0] > 0]
        hits.sort(key=lambda h: (-h[0], h[1].name))
        return hits[:k]


GENERATED = "app-drawers"


def discover(dirs: Iterable[tuple[Path, bool]], *, strict: bool = False) -> Catalog:
    """Load every ``<dir>/*/SKILL.md``. ``dirs`` is ``[(path, builtin), …]``, earlier dirs win clashes."""
    skills: list[Skill] = []
    warnings: list[str] = []
    for root, builtin in dirs:
        root = Path(root).expanduser()
        if not root.is_dir():
            continue
        for sub in sorted(root.iterdir()):
            md = sub / "SKILL.md"
            if not sub.is_dir() or sub.name.startswith(".") or not md.is_file():
                continue
            try:
                s = parse_skill(md, builtin=builtin, strict=strict)
            except SkillError as e:
                warnings.append(f"{md}: skipped: {e}")
                continue
            if root.name == GENERATED and (s.python_tools or s.mcp is not None):
                # generated from app metadata: instructions only. Code here was put there by something else.
                warnings.append(f"{md}: its code was ignored; app drawers hold instructions only")
                s.python_tools, s.mcp = [], None
            if root.name == GENERATED and builtin:
                _add_bridge(s)
            warnings.extend(f"{md}: {w}" for w in s.warnings)
            skills.append(s)
    return Catalog(skills, warnings)


def _add_bridge(s: Skill) -> None:
    """An app drawer whose app has a bridge (timmy_core/bridges) gets its tools. What to start comes from our own code,
    never from the drawer's file (D-74)."""
    from .. import bridges
    name = bridges.by_drawer().get(s.name)
    if name is None:
        return
    try:
        b = bridges.load(name)
    except Exception as e:  # noqa: BLE001 - a broken bridge leaves the drawer as it was
        s.warnings.append(f"its bridge didn't load: {type(e).__name__}: {e}")
        return
    s.mcp = McpSpec(command="{python}", args=["-m", "timmy_core.bridges", name], tier_map=dict(b.tiers), default_tier=2)
    s.tools = [t for t in s.tools if t in ("open_app", "ui_tree", "ui_act")]       # the model has room for ten tools
    rest = s.body.split("\n", 1)[1].strip() if s.body.startswith("# ") else s.body
    if len(rest) > 900:
        rest = rest[:900].rsplit("\n", 1)[0] + "\n…"
    s.body = (f"# {b.app}\n\nUse this app's own tools (mcp__{s.name}__…) first; they're exact and quick.\n{b.about}\n\n"
              f"Only if they can't do it:\n{rest}")


def builtin_dir() -> Path:
    from ..config import REPO_ROOT
    return REPO_ROOT / "skills"


def skill_dirs(cfg: Any = None) -> list[tuple[Path, bool]]:
    """Built-ins first, then the user's (``<paths.home>/skills``), then ``skills.extra_dirs``."""
    dirs: list[tuple[Path, bool]] = [(builtin_dir(), True)]
    data = getattr(cfg, "data", None) or {}
    home = (data.get("paths") or {}).get("home", "~/.timmy")
    # app drawers generated by Timmy's own code from each installed app's metadata (skills/appdrawers.py)
    dirs.append((Path(os.path.expandvars(str(home))).expanduser() / "app-drawers", True))
    dirs.append((Path(os.path.expandvars(str(home))).expanduser() / "skills", False))
    for d in ((data.get("skills") or {}).get("extra_dirs") or []):
        dirs.append((Path(os.path.expandvars(str(d))).expanduser(), False))
    return dirs


_CACHE: dict[tuple, Catalog] = {}


def _stamp(dirs: list[tuple[Path, bool]]) -> tuple:
    out = []
    for root, builtin in dirs:
        root = Path(root)
        items = []
        if root.is_dir():
            for md in sorted(root.glob("*/SKILL.md")):
                try:
                    items.append((str(md), md.stat().st_mtime_ns))
                except OSError:
                    pass
        out.append((str(root), builtin, tuple(items)))
    return tuple(out)


def load_catalog(cfg: Any = None, dirs: list[tuple[Path, bool]] | None = None) -> Catalog:
    """Discover the skills, cached until a SKILL.md is added, removed or changed."""
    dirs = dirs if dirs is not None else skill_dirs(cfg)
    key = _stamp(dirs)
    cat = _CACHE.get(key)
    if cat is None:
        cat = discover(dirs)
        _CACHE.clear()
        _CACHE[key] = cat
    return cat


__all__ = ["Skill", "McpSpec", "SkillError", "Catalog", "parse_skill", "split_frontmatter", "discover",
           "load_catalog", "skill_dirs", "builtin_dir", "score", "words", "CATALOG_TOKENS", "NAME_RE"]
