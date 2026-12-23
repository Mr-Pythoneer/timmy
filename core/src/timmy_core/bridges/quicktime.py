"""QuickTime Player, through its AppleScript dictionary. Its recording commands are left out on purpose."""
from ._rows import clock, num, rows
from .lib import Bridge, in_path

bridge = Bridge("QuickTime Player", "com.apple.QuickTimePlayerX", keep_open=True, about="""
Plays video and sound files. open_file opens one (and plays it if asked), whats_open lists what's open with length and
position. control, jump and volume work on the front one. It can't record or edit here.""")

_KINDS = (".mov", ".mp4", ".m4v", ".mpg", ".mpeg", ".3gp", ".avi", ".mp3", ".m4a", ".wav", ".aif", ".aiff", ".aac", ".caf")
_NEED = 'if (count of documents) is 0 then error "Nothing is open in QuickTime Player."\n'


@bridge.tool(0)
def whats_open() -> str:
    """The open videos and sounds, front one first: name, position, length, playing or paused."""
    out = []
    for name, at, length, playing in rows(bridge, '''repeat with i from 1 to count of documents
if i > 20 then exit repeat
set d to document i
try
set out to out & name of d & fs & current time of d & fs & duration of d & fs & playing of d & rs
end try
end repeat'''):
        out.append(f"{name}: {'playing' if playing == 'true' else 'paused'}, {clock(num(at))} of {clock(num(length))}")
    return "\n".join(out) or "Nothing is open in QuickTime Player."


@bridge.tool(1)
def open_file(path: str, play: bool = True) -> str:
    """Open a video or sound file, and play it unless play is false."""
    bridge.osa('''open ((POSIX file (item 1 of argv)) as alias)
activate
if (item 2 of argv) is "yes" then
repeat 20 times
if (count of documents) > 0 then exit repeat
delay 0.25
end repeat
play document 1
end if''', in_path(path, *_KINDS), "yes" if play else "no", launch=True)
    return whats_open()


@bridge.tool(1)
def control(action: str) -> str:
    """play, pause or restart (from the beginning)."""
    verbs = {"play": "play document 1", "pause": "pause document 1", "restart": "set current time of document 1 to 0\nplay document 1"}
    if action not in verbs:
        return f"action is one of: {', '.join(verbs)}."
    bridge.osa(_NEED + verbs[action])
    return whats_open()


@bridge.tool(1)
def jump(seconds: int) -> str:
    """Skip forward by this many seconds; a negative number goes back."""
    bridge.osa(_NEED + '''set p to (current time of document 1) + ((item 1 of argv) as integer)
if p < 0 then set p to 0
if p > (duration of document 1) then set p to duration of document 1
set current time of document 1 to p''', int(seconds))
    return whats_open()


@bridge.tool(1)
def volume(percent: int) -> str:
    """The volume of the front video or sound, 0 to 100."""
    v = max(0, min(100, int(percent)))
    bridge.osa(_NEED + "set audio volume of document 1 to ((item 1 of argv) as integer) / 100", v)
    return f"Its volume is {v}."


def setup(ws):
    (ws / "clip.mp4").write_bytes(b"x")


SAMPLES = {"whats_open": {}, "open_file": {"path": "clip.mp4"}, "control": {"action": "pause"}, "jump": {"seconds": 30},
           "volume": {"percent": 50}}
