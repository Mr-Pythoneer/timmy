"""A small change to the model's chat template, so tools can join in the middle of a task.

Why: the model server remembers what it has read up to the first thing that changed. The template puts the tool list at the
very top, so opening one skill changed the top and the model read everything again (measured 2026-12-22: 9 to 17 s each time).
With this, `late_tools` (names, sent with the request) are left out of that list. The agent shows them at the end of the
tool result that brought them (agent/loop.py `_offer_more`): 2 to 3 s, and the model picks the same tool with the same words.

The template is read out of the user's own model file and written to ~/.timmy/run, so nothing is copied into this project.
If a model's template looks different, nothing changes and the old way is used.
"""
from __future__ import annotations

import struct
from pathlib import Path

KEY = b"tokenizer.chat_template"
HEAD = 40_000_000               # the template sits in the file's header, after the word list
TOOL = '''        {{- "\\n" }}
        {{- tool | tojson }}
'''
LATE = '''        {%- if late_tools is not defined or tool.function.name not in late_tools %}
        {{- "\\n" }}
        {{- tool | tojson }}
        {%- endif %}
'''


def read_template(model_file: Path) -> str | None:
    """The chat template inside a .gguf file (a string value: type 8, length, text)."""
    try:
        with open(model_file, "rb") as f:
            if f.read(4) != b"GGUF":
                return None
            head = f.read(HEAD)
    except OSError:
        return None
    i = head.find(struct.pack("<Q", len(KEY)) + KEY + struct.pack("<I", 8))
    if i < 0:
        return None
    at = i + 8 + len(KEY) + 4
    if at + 8 > len(head):
        return None
    n = struct.unpack_from("<Q", head, at)[0]
    raw = head[at + 8:at + 8 + n]
    if n > 200_000 or len(raw) != n:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def with_late_tools(template: str | None) -> str | None:
    return template.replace(TOOL, LATE) if template and template.count(TOOL) == 1 else None


def write_late_template(name: str, model_file: Path, folder: Path) -> Path | None:
    """Write the changed template for a model. None if its template isn't one this knows."""
    text = with_late_tools(read_template(model_file))
    if text is None:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / f"{name}.jinja"
        out.write_text(text, "utf-8")
    except OSError:
        return None
    return out
