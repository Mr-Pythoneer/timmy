"""Streaming the final answer (docs/phase8-contracts.md §1): pick the user-facing text out of a model turn
while it is still being written, and rebuild the whole message from its deltas.

- `SummaryStream`: `final_answer`'s arguments arrive as JSON cut at arbitrary places; this returns the decoded
  characters of the top-level "summary" string as soon as they are certain.
- `ContentStream`: plain text, minus <think> blocks, and silent from the first tool-call markup on. Only the
  end of the turn tells an answer from a remark before a tool call. Answers are common (12 of 26 finished runs in
  the audit log on 2026-12-21) and remarks rare (at most 4 for 51 tool calls in the app's log), so it streams,
  and is reset if a call follows.
- `TurnStream`: one model turn. `feed(chunk)` calls `token(text)` / `reset(why)`; `message()` is what a
  non-streamed call would have returned.

None of these decide what the answer is: the loop does, from the whole message, and resets if they disagree.
"""
from __future__ import annotations

from typing import Any, Callable

_ESC = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


class SummaryStream:
    def __init__(self, key: str = "summary"):
        self.key = key
        self.done = False            # the value is complete, or this isn't JSON we can follow
        self._depth = 0
        self._name = ""              # the current top-level key
        self._in: str | None = None  # inside a string: "key", "value" (ours) or "other"
        self._want_key = False
        self._esc = ""               # an unfinished escape: "\\", "\\u", "\\uD83D"…
        self._high = 0               # a high surrogate waiting for its low half
        self._started = False        # leading whitespace is dropped (the loop strips the summary)

    def feed(self, s: str) -> str:
        out: list[str] = []
        for c in s:
            if self.done:
                break
            if self._in is None:
                self._structure(c)
            elif self._esc:
                self._escape(c, out)
            elif c == "\\":
                self._esc = c
            elif c == '"':
                self.done = self._in == "value"
                self._in, self._high = None, 0
            else:
                self._char(c, out)
        return "".join(out)

    def _structure(self, c: str) -> None:
        if c == '"':
            top = self._depth == 1
            if top and self._want_key:
                self._in, self._name = "key", ""
            else:
                self._in = "value" if top and self._name == self.key else "other"
        elif c in "{[":
            self._depth += 1
            if self._depth == 1:
                self._want_key, self.done = True, c == "["
        elif c in "}]":
            self._depth -= 1
            self.done = self._depth <= 0
        elif self._depth == 1 and c in ",:":
            self._want_key = c == ","

    def _escape(self, c: str, out: list[str]) -> None:
        self._esc += c
        if self._esc == "\\u":
            return
        if len(self._esc) == 2:
            self._esc = ""
            if c in _ESC:
                self._char(_ESC[c], out)
            else:
                self.done = True
            return
        if c not in "0123456789abcdefABCDEF":
            self.done = True
        elif len(self._esc) == 6:
            code, self._esc = int(self._esc[2:], 16), ""
            if 0xD800 <= code < 0xDC00:
                self._high = code
            elif 0xDC00 <= code < 0xE000:       # a low half without its high half is dropped
                if self._high:
                    self._char(chr(0x10000 + ((self._high - 0xD800) << 10) + code - 0xDC00), out)
            else:
                self._char(chr(code), out)

    def _char(self, c: str, out: list[str]) -> None:
        self._high = 0
        if self._in == "key":
            self._name += c
        elif self._in == "value" and (self._started or not c.isspace()):
            self._started = True
            out.append(c)


class ContentStream:
    THINK, END = "<think>", "</think>"
    CALLS = ("<tool_call>", "<function=")     # a call the server couldn't parse: the loop retries it

    def __init__(self) -> None:
        self._buf = ""
        self._think = self._mute = False
        self._skip_ws = True                  # at the start and after </think>, as the loop's own clean-up does

    def feed(self, s: str) -> str:
        if self._mute:
            return ""
        self._buf += s
        out = ""
        while self._buf:
            if self._think:
                i = self._buf.find(self.END)
                if i < 0:
                    self._buf = self._buf[-len(self.END) + 1:]
                    break
                self._buf = self._buf[i + len(self.END):]
                self._think, self._skip_ws = False, True
                continue
            if self._skip_ws:
                self._buf = self._buf.lstrip()
                self._skip_ws = not self._buf
                continue
            i = self._buf.find("<")
            if i < 0:
                out, self._buf = out + self._buf, ""
                break
            out, self._buf = out + self._buf[:i], self._buf[i:]
            if self._buf.startswith(self.THINK):
                self._buf, self._think = self._buf[len(self.THINK):], True
            elif self._buf.startswith(self.CALLS):
                self._buf, self._mute = "", True
            elif any(m.startswith(self._buf) for m in (self.THINK, *self.CALLS)):
                break                         # could still become a marker: wait for the next piece
            else:
                out, self._buf = out + "<", self._buf[1:]
        return out

    def end(self) -> str:
        """The text is over: what was held back as a possible marker is plain text after all."""
        out, self._buf = "" if self._think else self._buf, ""
        return out


class TurnStream:
    def __init__(self, token: Callable[[str], None], reset: Callable[[str], None]):
        self._token, self._reset = token, reset
        self._content: list[str] = []
        self._reasoning: list[str] = []
        self._calls: dict[int, dict[str, Any]] = {}
        self._text = ContentStream()
        self._summary: SummaryStream | None = None
        self._summary_at: int | None = None

    def _say(self, text: str) -> None:
        if text:
            self._token(text)

    def feed(self, chunk: dict) -> None:
        delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
        if delta.get("reasoning_content"):
            self._reasoning.append(delta["reasoning_content"])
        if delta.get("content"):
            self._content.append(delta["content"])
            if not self._calls:
                self._say(self._text.feed(delta["content"]))
        for d in delta.get("tool_calls") or []:
            self._call(d)

    def _call(self, d: dict) -> None:
        if not self._calls:
            self._reset("the text came before a tool call")
        i = d.get("index")
        i = i if isinstance(i, int) else len(self._calls)
        tc = self._calls.setdefault(i, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
        fn, new = tc["function"], d.get("function") or {}
        tc["id"] = d.get("id") or tc["id"]
        fn["name"] = new.get("name") or fn["name"]
        args = new.get("arguments")
        if args is not None and not isinstance(args, str):
            fn["arguments"] = args            # already an object: the loop takes that too
            return
        if args:
            fn["arguments"] += args
        if fn["name"] != "final_answer":
            return
        if self._summary_at != i:             # with two final_answer calls the loop keeps the last one
            if self._summary is not None:
                self._reset("another final answer followed")
            self._summary, self._summary_at = SummaryStream(), i
            args = fn["arguments"]
        self._say(self._summary.feed(args or ""))

    def message(self) -> dict:
        if not self._calls:
            self._say(self._text.end())
        msg: dict[str, Any] = {"role": "assistant", "content": "".join(self._content)}
        if self._reasoning:
            msg["reasoning_content"] = "".join(self._reasoning)
        if self._calls:
            msg["tool_calls"] = [self._calls[i] for i in sorted(self._calls)]
        return msg
