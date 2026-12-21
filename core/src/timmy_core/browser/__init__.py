"""Timmy's own browser: Playwright Chromium with snapshots, refs, challenge detection and takeover.

Contract: docs/phase3-contracts.md. Playwright is imported lazily (in
``BrowserSession.ensure``), so importing this package is cheap.
"""
from .session import (Blocked, BrowserError, BrowserSession, BrowserUnavailable, RateLimited, SecretField,
                      StaleRef, TakeoverActive, is_local_host, url_problem)

__all__ = ["BrowserSession", "BrowserError", "StaleRef", "Blocked", "RateLimited", "TakeoverActive",
           "SecretField", "BrowserUnavailable", "url_problem", "is_local_host"]
