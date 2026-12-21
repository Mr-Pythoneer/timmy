"""Spec §12, the modality rule, in one place:

    I used                Timmy responds with
    voice (talk hotkey)   spoken answer + typed answer in the result bar
    text (double-tap ⌘)   typed answer only, never speaks

Overrides: `modality.always_silent: true` never speaks; `voice.muted: true` (the mute toggle) never speaks.
Text replies never speak, whatever the config says (the spec's table has no exception)."""
from __future__ import annotations

from typing import Any, Literal

Modality = Literal["voice", "text"]


def _data(cfg: Any) -> dict:
    d = getattr(cfg, "data", cfg)
    return d if isinstance(d, dict) else {}


def should_speak(modality: str, cfg: Any = None, *, muted: bool | None = None) -> bool:
    d = _data(cfg)
    mod = d.get("modality") or {}
    voice = d.get("voice") or {}
    if muted is None:
        muted = bool(voice.get("muted", False))
    if muted or mod.get("always_silent", False):
        return False
    if modality == "voice":
        return True
    return False          # text (and anything else) never speaks: spec §12


def shows_text(modality: str) -> bool:
    """Both modalities show the typed answer in the result bar."""
    return modality in ("voice", "text")
