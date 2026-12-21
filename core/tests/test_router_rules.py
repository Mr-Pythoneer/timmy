"""Router rules: zero-cost routing. Phrases here are NOT from eval/router/prompts.yaml."""
from __future__ import annotations

import pytest

from timmy_core.router.rules import RULE_CONFIDENT, apply_rules, normalise, strip_polite


def confident(text: str, **kw):
    h = apply_rules(text, **kw)
    return h.route if h and h.confidence >= RULE_CONFIDENT else None


@pytest.mark.parametrize("text,want", [
    # chat: greetings, thanks, jokes, maths, how-to, knowledge, opinions
    ("hello", "chat"), ("thanks!", "chat"), ("good job", "chat"), ("could you tell me a fun fact", "chat"),
    ("what's the square root of 144", "chat"), ("what's an ip address", "chat"), ("read me a poem", "chat"),
    ("who is the president of france", "chat"), ("what do you think about ai art", "chat"),
    ("why is the ocean salty", "chat"), ("how do i change my wallpaper", "chat"),
    ("how much ram do i need for video editing", "chat"), ("what's 2+2", "chat"),
    ("how do you take a screenshot of one window", "chat"), ("can you explain dns", "chat"),
    # tool: imperatives, local state, live data, URLs, the screen
    ("hey timmy open safari", "tool"), ("what's the time in tokyo right now", "tool"),
    ("what is my ip address", "tool"), ("show me my downloads", "tool"), ("list the files in my documents folder", "tool"),
    ("what's playing right now", "tool"), ("summarize my notes from today", "tool"),
    ("is it going to snow this weekend", "tool"), ("check my email", "tool"), ("set an alarm for 7am", "tool"),
    ("what's on my desktop", "tool"), ("make a reminder to call mom", "tool"), ("how much ram does my mac have", "tool"),
    ("google how tall the eiffel tower is", "tool"), ("search my files for tax", "tool"),
    ("start a 5 minute timer", "tool"), ("whats the weather", "tool"), ("could you please mute the mac", "tool"),
    ("read https://example.org/post and sum it up", "tool"), ("what does this dialog want from me", "tool"),
    ("text Ana that the bus is late", "tool"),
])
def test_probe_phrases(text, want):
    assert confident(text) == want


@pytest.mark.parametrize("text", [
    "summarize the french revolution", "make a list of 5 dinner ideas", "stop", "would you mind closing slack",
])
def test_uncertain_phrases_are_left_to_the_classifier(text):
    assert confident(text) is None


def test_attached_image_is_tool_with_vision():
    h = apply_rules("what is this", has_image=True)
    assert (h.route, h.needs_vision, h.confidence >= RULE_CONFIDENT) == ("tool", True, True)
    h = apply_rules("whats in this photo [image attached: a.jpg]")
    assert h.route == "tool" and h.needs_vision


def test_url_sets_browser():
    h = apply_rules("what does news.example.com say about the launch")
    assert h.route == "tool" and h.needs_browser and h.confidence >= RULE_CONFIDENT


def test_screen_deixis_sets_vision_but_pasted_text_does_not():
    h = apply_rules("explain this code")
    assert h.route == "tool" and h.needs_vision
    assert confident("explain this code: for i in range(3): print(i)") != "tool"


def test_how_to_beats_action_words():
    for t in ("how do I open the terminal", "how can i delete my browser history", "whats the shortcut to lock the screen"):
        assert confident(t) == "chat", t


def test_can_you_action_is_tool_but_can_you_explain_is_chat():
    assert confident("can you open finder?") == "tool"
    assert confident("could you explain what a mutex is") == "chat"


def test_live_data_sets_browser():
    h = apply_rules("whats the latest version of rust")
    assert h.route == "tool" and h.needs_browser


def test_normalise_strips_fillers_and_politeness():
    assert normalise("Um, hey Timmy, like open Spotify please") == "open spotify"
    assert strip_polite("can you please open notes") == "open notes"
    assert strip_polite("i want you to rename it") == "rename it"


def test_empty_and_filler_only():
    assert apply_rules("") is None
    assert apply_rules("um uh").route == "chat"
