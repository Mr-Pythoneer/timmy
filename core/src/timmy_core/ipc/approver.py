"""Is the program on the other end of the socket really Timmy.app?

Any program running as you can open Timmy's socket. For most calls that's fine: it could do those things itself.
But "yes, go ahead" to a Tier 3 question must come from your click in Timmy's window, so the core asks macOS who
is calling (the kernel's audit token for the socket, which can't be faked or reused) and checks that program's code
signature against the installed Timmy.app's own signing requirement.
"""
from __future__ import annotations

import ctypes
import logging
import socket
import subprocess
import sys
from ctypes import byref, c_char_p, c_int32, c_long, c_uint32, c_void_p
from pathlib import Path

log = logging.getLogger("timmy.ipc")
BUNDLE_ID = "io.github.mrpythoneer.timmy"
APP_PATHS = (Path.home() / "Applications" / "Timmy.app", Path("/Applications/Timmy.app"))
_SOL_LOCAL, _LOCAL_PEERTOKEN = 0, 0x006
_UTF8 = 0x08000100


def app_requirement(paths=APP_PATHS) -> str | None:
    """The installed app's designated requirement ("this id, signed by this certificate"). None = no signed app."""
    for p in paths:
        if not Path(p).is_dir():
            continue
        r = subprocess.run(["/usr/bin/codesign", "-d", "-r-", str(p)], capture_output=True, text=True, timeout=20)
        for line in (r.stdout + r.stderr).splitlines():
            if line.startswith("designated => "):
                req = line.removeprefix("designated => ").strip()
                if f'identifier "{BUNDLE_ID}"' in req and "certificate" in req:    # ad-hoc signing proves nothing
                    return req
    return None


class Approver:
    """``Approver()(sock)`` -> True if the peer is the installed Timmy.app."""

    def __init__(self, requirement: str | None = None):
        self.requirement = requirement if requirement is not None else app_requirement()
        self.usable = sys.platform == "darwin" and self.requirement is not None
        if self.usable:
            self._load()

    def _load(self) -> None:
        cf = self._cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        sec = self._sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        cf.CFDataCreate.restype = cf.CFDictionaryCreate.restype = cf.CFStringCreateWithCString.restype = c_void_p
        cf.CFDataCreate.argtypes = [c_void_p, c_char_p, c_long]
        cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        cf.CFDictionaryCreate.argtypes = [c_void_p, c_void_p, c_void_p, c_long, c_void_p, c_void_p]
        cf.CFRelease.argtypes = [c_void_p]
        sec.SecCodeCopyGuestWithAttributes.argtypes = [c_void_p, c_void_p, c_uint32, c_void_p]
        sec.SecRequirementCreateWithString.argtypes = [c_void_p, c_uint32, c_void_p]
        sec.SecCodeCheckValidity.argtypes = [c_void_p, c_uint32, c_void_p]
        for f in (sec.SecCodeCopyGuestWithAttributes, sec.SecRequirementCreateWithString, sec.SecCodeCheckValidity):
            f.restype = c_int32

    def __call__(self, sock: socket.socket) -> bool:
        if not self.usable:
            return False
        try:
            token = sock.getsockopt(_SOL_LOCAL, _LOCAL_PEERTOKEN, 32)
            return len(token) == 32 and self._check(token)
        except OSError as e:
            log.warning("could not check who is calling: %r", e)
            return False

    def _check(self, token: bytes) -> bool:
        cf, sec, held = self._cf, self._sec, []
        try:
            key = c_void_p.in_dll(sec, "kSecGuestAttributeAudit")
            data = c_void_p(cf.CFDataCreate(None, token, len(token)))
            held.append(data)
            kcb = ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"))
            vcb = ctypes.addressof(ctypes.c_char.in_dll(cf, "kCFTypeDictionaryValueCallBacks"))
            attrs = c_void_p(cf.CFDictionaryCreate(None, byref(key), byref(data), 1, kcb, vcb))
            held.append(attrs)
            code, req = c_void_p(), c_void_p()
            if sec.SecCodeCopyGuestWithAttributes(None, attrs, 0, byref(code)) != 0:
                return False
            held.append(code)
            text = c_void_p(cf.CFStringCreateWithCString(None, self.requirement.encode(), _UTF8))
            held.append(text)
            if sec.SecRequirementCreateWithString(text, 0, byref(req)) != 0:
                return False
            held.append(req)
            return sec.SecCodeCheckValidity(code, 0, req) == 0
        finally:
            for h in held:
                if h:
                    cf.CFRelease(h)
