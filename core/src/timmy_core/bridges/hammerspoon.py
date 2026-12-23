"""Hammerspoon, through its `hs` command. Only the fixed expressions below ever reach it; text travels as an argument
(after `--`, which hs hands over as _cli.args[2]) and is never part of the Lua."""
from .lib import Bridge, BridgeError, run

bridge = Bridge("Hammerspoon", "org.hammerspoon.Hammerspoon", keep_open=True, about="""
The user's keyboard automation. status says if it works, hotkeys lists the shortcuts, problems shows errors from its
console, show_note puts a short text on the screen, reload_config loads the user's init.lua again. It can't run Lua.""")

_STATUS = '''return "Hammerspoon " .. hs.processInfo.version .. " is running. Config folder: " .. hs.configdir
.. ". Accessibility permission: " .. (hs.accessibilityState() and "yes" or "NO, hotkeys can't work without it")
.. ". Hotkeys on: " .. #hs.hotkey.getHotkeys() .. "."'''
_HOTKEYS = '''local out = {}
for _, k in ipairs(hs.hotkey.getHotkeys()) do out[#out + 1] = k.msg or k.idx end
return table.concat(out, "\\n")'''
_PROBLEMS = '''local out = {}
for line in tostring(hs.console.getConsole()):gmatch("[^\\n]+") do
  if line:find("ERROR", 1, true) or line:find("***", 1, true) or line:find("rror:", 1, true) then out[#out + 1] = line:sub(1, 300) end
end
return table.concat(out, "\\n", math.max(1, #out - 14))'''
_NOTE = 'hs.alert.show(_cli.args[2], 4) return "shown"'
_RELOAD = 'timmyReload = hs.timer.doAfter(0.5, hs.reload) return "reloading"'       # after hs has got its answer


def _hs(lua: str, *args: str) -> str:
    if not bridge.running():                       # hs would ask the user whether to start it
        raise BridgeError("Hammerspoon isn't running.")
    try:
        return run([bridge.path / "Contents/Frameworks/hs/hs", "-q", "-t", "8", "-c", lua, "--", *args], timeout=15).strip()
    except BridgeError as e:
        if "message port" in str(e):
            raise BridgeError('Hammerspoon doesn\'t listen to other programs. The user can add require("hs.ipc") to ~/.hammerspoon/init.lua.') from None
        raise


@bridge.tool(0)
def status() -> str:
    """Whether Hammerspoon is running, its version, its permission and how many hotkeys are on."""
    return _hs(_STATUS) if bridge.running() else "Hammerspoon isn't running."


@bridge.tool(0)
def hotkeys() -> str:
    """The keyboard shortcuts Hammerspoon has switched on right now."""
    return _hs(_HOTKEYS) or "No hotkeys are on."


@bridge.tool(0)
def problems() -> str:
    """The last errors in Hammerspoon's console, for example from a broken config."""
    return _hs(_PROBLEMS) or "No errors in the console."


@bridge.tool(1)
def show_note(text: str) -> str:
    """Show a short text in big letters on the screen for 4 seconds."""
    t = text.strip()[:200]
    if not t:
        raise BridgeError("There is no text to show.")
    _hs(_NOTE, t)
    return f"Shown on the screen: {t}"


@bridge.tool(2)
def reload_config() -> str:
    """Load the user's Hammerspoon config again. Hotkeys are off for a moment."""
    _hs(_RELOAD)
    return "Hammerspoon is loading its config again. problems shows if something is wrong with it."


SAMPLES = {"status": {}, "hotkeys": {}, "problems": {}, "show_note": {"text": 'Tea is "ready" ]] --'}, "reload_config": {}}
