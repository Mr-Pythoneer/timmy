"""Dictionary: macOS's own DictionaryServices, which reads the dictionaries the user has on. No app is started for a lookup."""
import ctypes
import functools
import urllib.parse

from ._shared import open_link
from .lib import Bridge

bridge = Bridge("Dictionary", "com.apple.Dictionary", about="""
define looks a word up in the Mac's own dictionaries, without the internet. open_word shows it in the Dictionary app.""")

_UTF8 = 0x08000100


class _Range(ctypes.Structure):
    _fields_ = [("location", ctypes.c_long), ("length", ctypes.c_long)]


@functools.lru_cache(maxsize=1)
def _libs() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ds = ctypes.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
    P, L = ctypes.c_void_p, ctypes.c_long
    cf.CFStringCreateWithBytes.restype, cf.CFStringCreateWithBytes.argtypes = P, [P, ctypes.c_char_p, L, ctypes.c_uint32, ctypes.c_bool]
    cf.CFStringGetLength.restype, cf.CFStringGetLength.argtypes = L, [P]
    cf.CFStringGetCString.restype, cf.CFStringGetCString.argtypes = ctypes.c_bool, [P, ctypes.c_char_p, L, ctypes.c_uint32]
    cf.CFRelease.restype, cf.CFRelease.argtypes = None, [P]
    ds.DCSCopyTextDefinition.restype, ds.DCSCopyTextDefinition.argtypes = P, [P, P, _Range]
    return cf, ds


def _define(word: str) -> str:
    cf, ds = _libs()
    raw = word.encode("utf-8", "ignore")
    s = cf.CFStringCreateWithBytes(None, raw, len(raw), _UTF8, False)
    if not s:
        return ""
    d = ds.DCSCopyTextDefinition(None, s, _Range(0, cf.CFStringGetLength(s)))
    cf.CFRelease(s)
    if not d:
        return ""
    buf = ctypes.create_string_buffer(cf.CFStringGetLength(d) * 4 + 1)
    ok = cf.CFStringGetCString(d, buf, len(buf), _UTF8)
    cf.CFRelease(d)
    return buf.value.decode("utf-8", "replace") if ok else ""


@bridge.tool(0)
def define(word: str) -> str:
    """What a word or short phrase means."""
    w = " ".join(word.split())[:100]
    return (_define(w) or _define(w.lower()) if w else "") or f"The Mac's dictionaries don't have {w!r}."


@bridge.tool(1)
def open_word(word: str) -> str:
    """Show a word in the Dictionary app."""
    w = " ".join(word.split())[:100]
    if not w:
        return "Say which word."
    open_link("dict://" + urllib.parse.quote(w, safe=""), bridge.path)
    return f"Dictionary shows {w}."


SAMPLES = {"define": {"word": "ledger"}, "open_word": {"word": "café au lait"}}
