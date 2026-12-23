"""Music, through its AppleScript dictionary."""
from .lib import Bridge, limit

bridge = Bridge("Music", "com.apple.Music", keep_open=True, about="""
now_playing says what's on. play starts a playlist or a song from the library by name, or resumes with no name.
control does pause, resume, next, previous. volume is Music's own, not the Mac's.""")


@bridge.tool(0)
def now_playing() -> str:
    """What is playing: song, artist, album, state and volume."""
    return bridge.osa('''if player state is stopped then return "Nothing is playing."
set t to current track
return (player state as text) & ": " & name of t & " — " & artist of t & " (" & album of t & "), volume " & sound volume''')


@bridge.tool(0)
def search_songs(text: str, count: int = 15) -> str:
    """Songs in the library whose name, artist or album matches text."""
    return bridge.osa('''set out to ""
set found to search library playlist 1 for (item 1 of argv)
repeat with i from 1 to count of found
if i > ((item 2 of argv) as integer) then exit repeat
set t to item i of found
set out to out & name of t & " — " & artist of t & " (" & album of t & ")" & linefeed
end repeat
return out''', text, limit(count), launch=True) or "No song like that in the library."


@bridge.tool(0)
def playlists() -> str:
    """The names of the playlists."""
    return bridge.osa('''set AppleScript's text item delimiters to linefeed
return (name of user playlists) as text''', launch=True)


@bridge.tool(1)
def play(name: str = "") -> str:
    """Play a playlist or a song by name. Without a name: resume."""
    if not name.strip():
        bridge.osa("play", launch=True)
    else:
        bridge.osa('''set n to item 1 of argv
if exists (first user playlist whose name is n) then
play (first user playlist whose name is n)
else
set found to search library playlist 1 for n
if (count of found) is 0 then error "Nothing in the library is called " & n & "."
play item 1 of found
end if''', name.strip(), launch=True)
    return now_playing()


@bridge.tool(1)
def control(action: str) -> str:
    """pause, resume, next or previous."""
    verbs = {"pause": "pause", "resume": "play", "next": "next track", "previous": "previous track"}
    if action not in verbs:
        return f"action is one of: {', '.join(verbs)}."
    bridge.osa(verbs[action])
    return now_playing()


@bridge.tool(1)
def volume(percent: int) -> str:
    """Music's own volume, 0 to 100."""
    v = max(0, min(100, int(percent)))
    bridge.osa("set sound volume to ((item 1 of argv) as integer)", v)
    return f"Music's volume is {v}."


SAMPLES = {"now_playing": {}, "search_songs": {"text": "blue"}, "playlists": {}, "play": {"name": "Chill"}, "control": {"action": "next"},
           "volume": {"percent": 40}}
