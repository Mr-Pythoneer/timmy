"""Audacity through mod-script-pipe, the module it brings for scripts. It is off until the user switches it on."""
import json
import os
import stat
import time
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, made, out_path

bridge = Bridge("Audacity", "org.audacityteam.audacity", """
Works on the project open in Audacity. tracks shows what is in it. open_audio adds a sound file to it.
export_audio makes a WAV, MP3, FLAC or OGG of the whole project. playback plays or stops.""", keep_open=True)

PIPES = "/tmp/audacity_script_pipe.{}.{}"      # the names are fixed in the module: to/from and the user's number
_OFF = ("Audacity's door for scripts is closed. Only the user can open it: in Audacity, Preferences (Settings) → Modules, "
        "set mod-script-pipe to Enabled, then quit and reopen Audacity.")
_AUDIO = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".aif", ".aiff", ".opus", ".wma", ".mp4")


class _Pipe:
    """One conversation. Everything is non-blocking with a deadline: a pipe left behind by an Audacity that quit would
    otherwise hang forever."""

    def __init__(self, wait: float = 2.0):
        end = time.monotonic() + wait
        while True:
            try:
                self.to = self._open("to", os.O_WRONLY)
                break
            except OSError:                    # not there, or nobody listens; Audacity remakes it after every conversation
                if time.monotonic() > end:
                    raise BridgeError(_OFF) from None
                time.sleep(0.1)
        try:
            self.back = self._open("from", os.O_RDONLY)
        except OSError:
            os.close(self.to)
            raise BridgeError(_OFF) from None

    @staticmethod
    def _open(way: str, flag: int) -> int:
        fd = os.open(PIPES.format(way, os.getuid()), flag | os.O_NONBLOCK | os.O_NOFOLLOW)
        st = os.fstat(fd)
        if not stat.S_ISFIFO(st.st_mode) or st.st_uid != os.getuid():       # /tmp is open to everyone
            os.close(fd)
            raise BridgeError("The pipe in /tmp isn't Audacity's.")
        return fd

    def __enter__(self) -> "_Pipe":
        return self

    def __exit__(self, *_: object) -> None:
        os.close(self.to)
        os.close(self.back)

    def ask(self, command: str, file: Path | None = None, rest: str = "", timeout: float = 20) -> str:
        """command is always one of the fixed ones below; a file name is the only thing that varies."""
        if file is not None:
            if any(c in '"\\' or not c.isprintable() for c in str(file)):
                raise BridgeError("Audacity can't take that file name. Use one without quotes or backslashes.")
            command = f'{command} Filename="{file}"{rest}'
        line = (command + "\n").encode()
        if len(line) > 1000:                   # the module reads 1023 bytes at a time
            raise BridgeError("That file path is too long for Audacity.")
        os.write(self.to, line)
        got, end, quiet = b"", time.monotonic() + timeout, 0.0
        while time.monotonic() < end:
            try:
                new = os.read(self.back, 65536)
            except BlockingIOError:
                new = b""
            if new:
                got, quiet = got + new, 0.0
            elif b"BatchCommand finished:" in got and got.endswith(b"\n\n"):
                break
            else:
                time.sleep(0.03)
                quiet += 0.03
                if got and not got.strip() and quiet > 1:
                    raise BridgeError("Audacity has no project window open.")
        else:
            raise BridgeError(f"Audacity didn't answer within {timeout:.0f} s. It may be showing a question to the user.")
        text, _, result = got.decode("utf-8", "replace").partition("BatchCommand finished:")
        if "OK" not in result:
            raise BridgeError(f"Audacity couldn't do that. {text.strip()[-300:]}")
        return text.strip()


def _pipe() -> _Pipe:
    if not bridge.running():
        raise BridgeError("Audacity isn't open.")
    return _Pipe()


@bridge.tool(0)
def tracks() -> str:
    """The tracks in the open project: name, kind, start, end, muted."""
    with _pipe() as p:
        said = p.ask("GetInfo: Type=Tracks Format=JSON")
    try:
        rows = json.loads(said)
    except ValueError:
        return said or "The project is empty."
    return "\n".join(f"{i}. {t.get('name')} ({t.get('kind')}), {float(t.get('start') or 0):.1f} to {float(t.get('end') or 0):.1f} s, "
                     f"{t.get('channels', 1)} channel(s)" + (", muted" if t.get("mute") else "") for i, t in enumerate(rows, 1)) or "The project is empty."


@bridge.tool(1)
def open_audio(file: str) -> str:
    """Add a sound file to the project open in Audacity, as a new track. Opens Audacity if needed. The file itself isn't changed."""
    src = in_path(file, *_AUDIO)
    fresh = not bridge.running()
    if fresh:
        bridge.launch()
    with _Pipe(wait=15 if fresh else 2) as p:
        p.ask("Import2:", src, timeout=35)
    return f"{src.name} is in the project.\n{tracks()}"


@bridge.tool(1)
def export_audio(output: str, format: str = "wav", mono: bool = False) -> str:
    """Make one sound file of the whole project. format is wav, mp3, flac or ogg. Everything is selected afterwards."""
    fmt = format.lower().lstrip(".")
    if fmt not in ("wav", "mp3", "flac", "ogg"):
        return "format is wav, mp3, flac or ogg."
    out = out_path(output, f".{fmt}")
    with _pipe() as p:
        p.ask("SelectAll:")
        p.ask("Export2:", out, f" NumChannels={1 if mono else 2}", timeout=45)
    return made(out)


@bridge.tool(1)
def playback(action: str) -> str:
    """play or stop."""
    if action not in ("play", "stop"):
        return "action is play or stop."
    with _pipe() as p:
        p.ask("Stop:")                         # Play: alone would stop it if it is playing already
        if action == "play":
            p.ask("Play:")
    return "Playing." if action == "play" else "Stopped."


def setup(ws: Path) -> None:
    """For the tests: a sound file, and pipes that aren't there, so an open Audacity is never touched."""
    global PIPES
    PIPES = f"{ws}/no-pipe.{{}}.{{}}"
    (ws / "clip.wav").write_bytes(b"RIFF")


SAMPLES = {"tracks": {}, "open_audio": {"file": "clip.wav"}, "export_audio": {"output": "mix", "format": "mp3"}, "playback": {"action": "stop"}}
