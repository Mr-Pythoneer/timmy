"""LM Studio, through its local server's own REST API (/api/v1). The `lms` command isn't used: it may start the app."""
import json
import os
from pathlib import Path

from .lib import Bridge, BridgeError, http_json

bridge = Bridge("LM Studio", "ai.elementlabs.lmstudio", keep_open=True, about="""
Other AI models on this Mac. models lists what is downloaded and what is loaded. ask puts a question to a loaded model.
load_model takes a lot of memory. All but models need LM Studio's server, which the user starts in LM Studio's Developer
tab. Nothing can be downloaded from here.""")

_INDEX = Path("~/.lmstudio/.internal/model-index-cache.json")
_OFF = "LM Studio's server is off. The user can start it in LM Studio, in the Developer tab."


def _api(path: str, body: dict | None = None, timeout: float = 10) -> dict:
    got = http_json("http://127.0.0.1:1234" + path, body, timeout=timeout, app="LM Studio's server")
    return got if isinstance(got, dict) else {}


def _list() -> list[dict]:
    try:
        got = _api("/api/v1/models")
    except BridgeError as e:
        raise BridgeError(_OFF if "refused" in str(e).lower() else str(e)) from None
    if not isinstance(got.get("models"), list):
        raise BridgeError("The server on port 1234 doesn't answer like LM Studio 0.4 or newer.")
    return got["models"]


def _loaded(rows: list[dict]) -> list[tuple[str, dict]]:
    return [(str(i.get("id")), m) for m in rows for i in m.get("loaded_instances") or []]


def _pick(rows: list[dict], model: str) -> dict:
    want = model.strip().casefold()
    hits = [m for m in rows if want in (str(m.get("key")).casefold(), str(m.get("display_name")).casefold())] or \
           [m for m in rows if want and (want in str(m.get("key")).casefold() or want in str(m.get("display_name")).casefold())]
    if len(hits) != 1:
        raise BridgeError(f"{'More than one model fits' if hits else 'There is no model called'} {model!r}. "
                          f"Models: {', '.join(str(m.get('key')) for m in (hits or rows)) or 'none'}.")
    return hits[0]


def _gb(n) -> str:
    return f"{(n or 0) / 1e9:.1f} GB"


@bridge.tool(0)
def models() -> str:
    """The downloaded models with their size, which ones are loaded, and whether the server is on."""
    try:
        rows = _list()
    except BridgeError as e:
        try:
            known = json.loads(_INDEX.expanduser().read_text()).get("models") or []
        except (OSError, ValueError):
            raise e from None
        have = [f"{m.get('defaultIdentifier')}  {m.get('domain')}  {_gb(m.get('sizeBytes'))}" for m in known
                if Path(str(m.get("containingDirAbsolutePath"))).is_dir()]
        return "\n".join([str(e), "Downloaded, from LM Studio's own list:", *(have or ["nothing"])])
    out = [f"{m.get('key')}  {m.get('type')}  {_gb(m.get('size_bytes'))}{'  LOADED' if m.get('loaded_instances') else ''}" for m in rows]
    return "\n".join(["The server is on.", *(out or ["No models are downloaded."])])


@bridge.tool(0)
def ask(question: str, model: str = "") -> str:
    """Ask a loaded model a question and get its answer. Without a model: the first one that is loaded."""
    ready = [(i, m) for i, m in _loaded(_list()) if m.get("type") == "llm"]
    if model.strip():
        key = _pick([m for _, m in ready], model).get("key") if ready else None
        ready = [(i, m) for i, m in ready if m.get("key") == key]
    if not ready:            # asking for one that isn't loaded would make LM Studio load it
        raise BridgeError("No language model is loaded. load_model loads one.")
    got = _api("/v1/chat/completions", {"model": ready[0][0], "messages": [{"role": "user", "content": question}],
                                        "max_tokens": 1500, "stream": False}, timeout=55)
    choices = got.get("choices") or [{}]
    text = str((choices[0].get("message") or {}).get("content") or "").strip()
    return f"{ready[0][0]} says:\n{text}" if text else "The model gave no answer (it may have used up its room on thinking)."


@bridge.tool(2)
def load_model(model: str) -> str:
    """Load a downloaded model into memory. Can take a minute and a lot of memory."""
    rows = _list()
    m = _pick(rows, model)
    if m.get("loaded_instances"):
        return f"{m['key']} is already loaded."
    size, ram = m.get("size_bytes") or 0, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    in_use = sum(o.get("size_bytes") or 0 for _, o in _loaded(rows))
    if size + in_use > ram * 0.6:
        raise BridgeError(f"{m['key']} needs {_gb(size)} and {_gb(in_use)} is already loaded; that is too much for this Mac's {_gb(ram)}.")
    try:
        _api("/api/v1/models/load", {"model": m["key"]}, timeout=55)
    except BridgeError as e:
        if "timed out" not in str(e):
            raise
    if any(o.get("key") == m["key"] for _, o in _loaded(_list())):
        return f"{m['key']} is loaded ({_gb(size)})."
    return f"{m['key']} isn't loaded yet. Look with models in a moment."


@bridge.tool(1)
def unload_model(model: str) -> str:
    """Take a loaded model out of memory. It stays downloaded."""
    rows = _list()
    ids = [str(i.get("id")) for i in _pick(rows, model).get("loaded_instances") or []]
    if not ids:
        return "That model isn't loaded."
    for i in ids:
        _api("/api/v1/models/unload", {"instance_id": i}, timeout=30)
    return f"Took {', '.join(ids)} out of memory."


SAMPLES = {"models": {}, "ask": {"question": "What is 2 + 2?"}, "load_model": {"model": "qwen"}, "unload_model": {"model": "qwen"}}
