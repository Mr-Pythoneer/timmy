""""Always allow" answers the user gave to Timmy's questions (2026-12-21, user: "make it so I don't need to
click allow for everything").

A remembered rule turns future ASKs for that policy rule into ALLOWs, with three hard limits enforced here
and in `Policy.decide`:
  - never Tier 3 (sending, permanent delete, purchases, system settings, credentials): spec §13 says ask every
    time, with a click;
  - never right after untrusted content that tried to steer Timmy (spec §13.2);
  - never the catch-all rules (unknown tool, a tool's own tier hint, a policy error).
Only the user writes this file, through the app's confirmation card (IPC `confirm_reply` with `remember`) or
`timmy-core allowed`. The agent can't: the file is a protected path in the policy.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

DEFAULT_PATH = Path("~/.timmy/state/always-allow.json").expanduser()
NEVER = frozenset({"tool.tier_hint", "tool.unknown", "policy.error", ""})


def rememberable(rule: str, tier: int, *, require_click: bool = False, after_untrusted: bool = False) -> bool:
    return bool(rule) and rule not in NEVER and int(tier) < 3 and not require_click and not after_untrusted


class Remembered:
    def __init__(self, path: Path | str = DEFAULT_PATH):
        self.path = Path(path).expanduser()
        self._cache: dict[str, dict] = {}
        self._mtime: float | None = None

    def _load(self) -> dict[str, dict]:
        try:
            m = self.path.stat().st_mtime
        except FileNotFoundError:
            self._cache, self._mtime = {}, None
            return self._cache
        if m != self._mtime:
            try:
                data = json.loads(self.path.read_text())
                rules = data.get("rules", {}) if isinstance(data, dict) else {}
                self._cache = {str(k): (v if isinstance(v, dict) else {}) for k, v in rules.items()}
            except Exception:
                self._cache = {}
            self._mtime = m
        return self._cache

    def rules(self) -> dict[str, dict]:
        return dict(self._load())

    def has(self, rule: str) -> bool:
        return bool(rule) and rule not in NEVER and rule in self._load()

    def _save(self, rules: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"v": 1, "rules": rules}, indent=1))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)
        self._mtime = None

    def add(self, rule: str, *, tier: int, require_click: bool = False, after_untrusted: bool = False,
            example: str = "") -> bool:
        if not rememberable(rule, tier, require_click=require_click, after_untrusted=after_untrusted):
            return False
        rules = self._load().copy()
        rules[rule] = {"since": time.strftime("%Y-%m-%d %H:%M"), "example": example[:200]}
        self._save(rules)
        return True

    def forget(self, rule: str | None = None) -> int:
        rules = self._load().copy()
        if rule is None:
            n = len(rules)
            rules = {}
        else:
            n = 1 if rules.pop(rule, None) is not None else 0
        self._save(rules)
        return n
