"""UTM, through its AppleScript dictionary. Nothing here runs commands in a guest, deletes, or cuts the power."""
from .lib import Bridge

bridge = Bridge("UTM", "com.utmapp.UTM", keep_open=True, about="""
Virtual machines. machines lists them with their status. start_machine, suspend_machine and stop_machine take the exact
name. stop_machine asks the guest to shut down, which can take a minute. A paused machine must be resumed by the user
with the play button in UTM.""")

_FIND = '''set want to item 1 of argv
set m to missing value
repeat with i from 1 to count of virtual machines
if name of virtual machine i is want then set m to virtual machine i
end repeat
if m is missing value then error "There is no machine called " & want & ". Use machines to see the names."
'''


@bridge.tool(0)
def machines() -> str:
    """The virtual machines and whether each is stopped, started or paused."""
    return bridge.osa('''set out to ""
repeat with i from 1 to count of virtual machines
set m to virtual machine i
set out to out & (name of m) & ": " & ((status of m) as text) & linefeed
end repeat
return out''', launch=True) or "There are no virtual machines."


# UTM's dictionary says `start` also resumes, but on this Mac it crashed UTM on a paused machine and the paused state
# was lost (2026-10-19). There is no separate resume command, so a paused machine is left to the user.
@bridge.tool(2)
def start_machine(name: str) -> str:
    """Start a stopped virtual machine by name."""
    return bridge.osa(_FIND + '''if status of m is paused then error (name of m) & " is paused. The user should press the play button in UTM to resume it."
if status of m is not stopped then return (name of m) & " is already " & ((status of m) as text) & "."
start m
repeat 20 times
if status of m is started then exit repeat
delay 0.5
end repeat
return (name of m) & " is " & ((status of m) as text) & "."''', name.strip(), launch=True, timeout=45)


@bridge.tool(2)
def suspend_machine(name: str) -> str:
    """Pause a running virtual machine and save its state. The user resumes it in UTM."""
    return bridge.osa(_FIND + '''if status of m is not started then error (name of m) & " isn't running, it is " & ((status of m) as text) & "."
suspend m with saving
repeat 30 times
if status of m is not started and status of m is not pausing then exit repeat
delay 0.5
end repeat
return (name of m) & " is " & ((status of m) as text) & "."''', name.strip(), timeout=55)


@bridge.tool(2)
def stop_machine(name: str) -> str:
    """Ask a running virtual machine to shut down properly. Never cuts the power."""
    return bridge.osa(_FIND + '''if status of m is not started then error (name of m) & " isn't running, it is " & ((status of m) as text) & "."
stop m by request
repeat 60 times
if status of m is stopped then return (name of m) & " is shut down."
delay 0.5
end repeat
return (name of m) & " was asked to shut down but is still " & ((status of m) as text) & ". It may need longer, or the user has to answer something in it."''',
                      name.strip(), timeout=50)


SAMPLES = {"machines": {}, "start_machine": {"name": "Windows"}, "suspend_machine": {"name": "Windows"}, "stop_machine": {"name": "Windows"}}
