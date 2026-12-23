"""Xcode: opening with `open` and `xed`, everything else through its AppleScript dictionary."""
from pathlib import Path

from .lib import Bridge, BridgeError, in_path, run

bridge = Bridge("Xcode", "com.apple.dt.Xcode", keep_open=True, about="""
open_project first; loading takes a moment. schemes says what is open and which scheme is chosen. build builds that
scheme, problems lists the errors and warnings of the last build started here or by script. To read or change code use
the fs_ tools, then build again.""")

_DOC = '''if (count of workspace documents) is 0 then error "No project is open in Xcode."
set w to active workspace document
if w is missing value then set w to workspace document 1
if not (loaded of w) then error "Xcode is still loading the project. Try again in a moment."
'''
_PROBLEMS = '''
set out to "Last action: " & ((status of r) as text) & linefeed
if error message of r is not missing value then set out to out & (error message of r) & linefeed
set out to out & (count of build errors of r) & " errors, " & (count of build warnings of r) & " warnings" & linefeed
repeat with i from 1 to count of build errors of r
if i > 15 then exit repeat
set e to build error i of r
set out to out & "error: " & (message of e)
if file path of e is not missing value then set out to out & "  [" & (file path of e) & ":" & (starting line number of e) & "]"
set out to out & linefeed
end repeat
repeat with i from 1 to count of build warnings of r
if i > 10 then exit repeat
set e to build warning i of r
set out to out & "warning: " & (message of e)
if file path of e is not missing value then set out to out & "  [" & (file path of e) & ":" & (starting line number of e) & "]"
set out to out & linefeed
end repeat
return out'''


@bridge.tool(1)
def open_project(path: str) -> str:
    """Open an Xcode project: the .xcodeproj, .xcworkspace, Package.swift, or the folder that holds it."""
    if path.rstrip("/").endswith("Package.swift"):
        p = in_path(path)
    else:
        p = in_path(path, folder=True)
        if p.suffix not in (".xcodeproj", ".xcworkspace"):
            found = [*sorted(p.glob("*.xcworkspace")), *sorted(p.glob("*.xcodeproj")), *p.glob("Package.swift")]
            if not found:
                raise BridgeError(f"There is no Xcode project in {p}.")
            p = found[0]
    run(["/usr/bin/open", "-b", bridge.bundle, p], timeout=30)
    return f"Xcode is opening {p}."


@bridge.tool(1)
def open_at_line(path: str, line: int = 1) -> str:
    """Open a source file in Xcode at a line (1 is the first)."""
    p, n = in_path(path), max(1, int(line))
    run(["/usr/bin/xed", "--line", n, p], timeout=50)
    return f"Opened {p} at line {n}."


@bridge.tool(0)
def schemes() -> str:
    """The open project, its schemes, and the scheme and device that build uses."""
    return bridge.osa(_DOC + '''set AppleScript's text item delimiters to ", "
set out to "Project: " & (path of w) & linefeed & "Schemes: " & ((name of schemes of w) as text)
try
set out to out & linefeed & "Chosen scheme: " & (name of active scheme of w)
end try
try
set out to out & linefeed & "Builds for: " & (name of active run destination of w)
end try
return out''')


@bridge.tool(2)
def build() -> str:
    """Build the open project with its chosen scheme and list the errors. Waits up to 45 seconds."""
    return bridge.osa(_DOC + '''set r to build w
repeat 90 times
if completed of r then exit repeat
delay 0.5
end repeat
if not (completed of r) then return "Still building. Ask for problems in a moment."
''' + _PROBLEMS, timeout=55)


@bridge.tool(0)
def problems() -> str:
    """Result, errors and warnings of the last build that was started by build."""
    return bridge.osa(_DOC + '''set r to last scheme action result of w
if r is missing value then return "Nothing was built since the project was opened."
if not (completed of r) then return "Still building."
''' + _PROBLEMS)


def setup(ws: Path) -> None:
    (ws / "App/App.xcodeproj").mkdir(parents=True, exist_ok=True)
    (ws / "App/main.swift").write_text("print(1)\nprint(2)\n")


SAMPLES = {"open_project": {"path": "App"}, "open_at_line": {"path": "App/main.swift", "line": 2}, "schemes": {}, "build": {}, "problems": {}}
