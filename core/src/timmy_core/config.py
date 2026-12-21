"""Load Timmy's configuration.

Order (later wins): the repo's config/timmy.example.yaml -> ~/.timmy/config.yaml.
The model catalog always comes from the repo's config/models.yaml.

Why merge instead of replace: you only write the settings you want to change in
~/.timmy/config.yaml, and new defaults keep working after an update.
"""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = REPO_ROOT / "config"


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def expand(p: str | os.PathLike) -> Path:
    return Path(os.path.expandvars(str(p))).expanduser()


@dataclass
class Config:
    data: dict[str, Any]
    catalog: dict[str, Any]

    @property
    def home(self) -> Path:
        return expand(self.data["paths"]["home"])

    @property
    def models_root(self) -> Path:
        return expand(self.data["paths"]["models_root"])

    @property
    def run_dir(self) -> Path:
        d = self.home / "run"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def state_dir(self) -> Path:
        d = self.home / "state"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def role(self, name: str) -> dict[str, Any]:
        return self.data["roles"][name]

    def model_for_role(self, role: str) -> str:
        m = self.role(role)["model"]
        if m == "same-as-tool":
            return self.model_for_role("tool")
        return m

    def model(self, name: str) -> dict[str, Any]:
        try:
            return self.catalog["models"][name]
        except KeyError:
            raise KeyError(f"model {name!r} is not in config/models.yaml") from None


def load_config(user_path: str | os.PathLike | None = None, overrides: dict | None = None) -> Config:
    base = yaml.safe_load((CONFIG_DIR / "timmy.example.yaml").read_text())
    user_file = expand(user_path or "~/.timmy/config.yaml")
    if user_file.exists():
        base = _merge(base, yaml.safe_load(user_file.read_text()) or {})
    if overrides:
        base = _merge(base, overrides)
    catalog = yaml.safe_load((CONFIG_DIR / "models.yaml").read_text())
    return Config(base, catalog)
