from __future__ import annotations

import pytest

from timmy_core.quickmath import quick_math
from test_session import make


@pytest.mark.parametrize("q,a", [
    ("what's 17% of 2350?", "399.5"), ("whats 17 times 23", "391"), ("what's 1024 divided by 16", "64"),
    ("What is 12 × 12?", "144"), ("2 + 3 * 4", "14"), ("(2 + 3) * 4 =", "20"), ("what's 0.1 plus 0.2", "0.3"),
    ("hey timmy, how much is 1,250 minus 99.99?", "1,150.01"), ("what's 2 to the power of 16", "65,536"),
    ("calculate 7 squared plus 1", "50"), ("15 percent of 84.20", "12.63"), ("what's 5 - 8", "-3"), ("-2^2", "-4"),
    ("what's 12/4", "3"), ("20% of 50 plus 10", "20"), ("80 plus 15% of (40 + 40)", "92"), ("what’s 10 x 10", "100"), ("what's 100 - 100", "0"),
    ("how many seconds are in a week", "604,800"), ("how many minutes are there in 2.5 hours?", "150"), ("how many days in a week", "7")])
def test_sums(q, a):
    assert quick_math(q) == f"That's {a}."


def test_rounding_is_said():
    assert quick_math("what's 10 / 3") == "That's about 3.333333."
    assert quick_math("what's 1 / 3000") == "That's about 0.0003333."
    assert "zero" in quick_math("what's 5 / 0")


@pytest.mark.parametrize("q", [
    "", "hi", "2350", "12/22/2026", "what is 12/22/2026?", "555-0142", "what's on 12/22/2026", "derivative of x squared times sin x",
    "solve 3x plus 7 equals 22", "set brightness to 50 percent", "what's 17% of my disk", "what's 20% off 60",
    "what's 9^9^9", "10^100", "what's 1,2 plus 3", "2 +", "what's (2 + 3", "how many days in a year", "how many files are in a folder", "add 5 and 6 to my note", "( ( ( 1", "1 + 2; rm -rf /"])
def test_everything_else_goes_the_normal_way(q):
    assert quick_math(q) is None


async def test_the_session_uses_no_model(tmp_path):
    events = []
    s = make(tmp_path, events=events)
    s = s[0] if isinstance(s, tuple) else s
    r = await s.handle("what's 17% of 2350?", modality="voice")
    assert r.text == "That's 399.5." and r.spoken and r.route.reason.startswith("a plain sum")
    assert not s.backend.calls and s.history[-1]["content"] == "That's 399.5."
