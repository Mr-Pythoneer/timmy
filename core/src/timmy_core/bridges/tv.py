"""TV, through its AppleScript dictionary: the user's own library. Streaming from Apple TV+ isn't in the dictionary."""
from ._rows import clock, num, rows
from .lib import Bridge, limit

bridge = Bridge("TV", "com.apple.TV", keep_open=True, about="""
Films and shows in the TV library (bought or added; streams from Apple TV+ can't be searched). now_playing says what's on.
play starts a film, or a show's next unwatched episode. control pauses and resumes, jump skips. volume is TV's own.""")

_LINE = '''set out to out & name of t & fs & show of t & fs & season number of t & fs & episode number of t & fs & year of t & fs & duration of t & rs'''


def _line(r: list[str]) -> str:
    name, show, season, episode, year, length = r
    ep = f" ({show}, season {season} episode {episode})" if show else f" ({year})" if year not in ("", "0") else ""
    return f"{name}{ep}, {clock(num(length))}"


@bridge.tool(0)
def now_playing() -> str:
    """What is playing in TV: title, position, state and volume."""
    r = rows(bridge, '''if player state is stopped then return ""
set out to (player state as text) & fs & sound volume
try
set out to out & fs & player position
on error
set out to out & fs & "0"
end try
set out to out & rs
try
set t to current track
''' + _LINE + '''
end try''')
    if not r:
        return "Nothing is playing in TV."
    state, volume, at = r[0]
    return f"{state}: {_line(r[1]) if len(r) > 1 else 'something TV gives no title for'}, at {clock(num(at))}, volume {volume}"


@bridge.tool(0)
def search_videos(text: str, count: int = 15) -> str:
    """Films and episodes in the TV library whose title or show matches text."""
    found = rows(bridge, '''set found to search library playlist 1 for (item 1 of argv)
repeat with i from 1 to count of found
if i > ((item 2 of argv) as integer) then exit repeat
set t to item i of found
''' + _LINE + '''
end repeat''', text, limit(count), launch=True)
    return "\n".join(map(_line, found)) or "Nothing like that in the TV library."


@bridge.tool(0)
def unwatched(count: int = 15) -> str:
    """Films and episodes in the TV library that weren't watched yet."""
    found = rows(bridge, '''set found to (tracks of library playlist 1 whose unplayed is true)
repeat with i from 1 to count of found
if i > ((item 1 of argv) as integer) then exit repeat
set t to item i of found
''' + _LINE + '''
end repeat''', limit(count), launch=True)
    return "\n".join(map(_line, found)) or "Nothing unwatched in the TV library."


@bridge.tool(1)
def play(name: str = "") -> str:
    """Play a film, an episode, or the next unwatched episode of a show, by name. Without a name: resume."""
    if not name.strip():
        bridge.osa("play", launch=True)
    else:
        bridge.osa('''set n to item 1 of argv
set best to missing value
set found to (tracks of library playlist 1 whose name is n)
if (count of found) > 0 then
set best to item 1 of found
else
set found to (tracks of library playlist 1 whose show is n and unplayed is true)
set low to 1.0E+9
repeat with i from 1 to count of found
set t to item i of found
set k to (season number of t) * 10000 + (episode number of t)
if k < low then
set low to k
set best to t
end if
end repeat
end if
if best is missing value then
set found to search library playlist 1 for n
if (count of found) is 0 then error "Nothing in the TV library is called " & n & "."
set best to item 1 of found
end if
play best
activate''', name.strip(), launch=True)
    return now_playing()


@bridge.tool(1)
def control(action: str) -> str:
    """pause, resume or stop."""
    verbs = {"pause": "pause", "resume": "play", "stop": "stop"}
    if action not in verbs:
        return f"action is one of: {', '.join(verbs)}."
    bridge.osa(verbs[action])
    return now_playing()


@bridge.tool(1)
def jump(seconds: int) -> str:
    """Skip forward by this many seconds; a negative number goes back."""
    bridge.osa('''if player state is stopped then error "Nothing is playing."
set p to player position + ((item 1 of argv) as integer)
if p < 0 then set p to 0
set player position to p''', int(seconds))
    return now_playing()


@bridge.tool(1)
def volume(percent: int) -> str:
    """TV's own volume, 0 to 100."""
    v = max(0, min(100, int(percent)))
    bridge.osa("set sound volume to ((item 1 of argv) as integer)", v)
    return f"TV's volume is {v}."


SAMPLES = {"now_playing": {}, "search_videos": {"text": "space"}, "unwatched": {}, "play": {"name": "Planet Earth"},
           "control": {"action": "pause"}, "jump": {"seconds": -30}, "volume": {"percent": 40}}
