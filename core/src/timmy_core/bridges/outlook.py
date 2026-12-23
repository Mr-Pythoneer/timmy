"""Microsoft Outlook, through its AppleScript dictionary. There is no way to send anything from here, on purpose.

The dictionary belongs to classic Outlook. The "New Outlook" answers little or none of it; then these tools say so."""
import re

from .lib import Bridge, BridgeError, limit

bridge = Bridge("Microsoft Outlook", "com.microsoft.Outlook", keep_open=True, about="""
unread_count says how many are unread, recent lists the newest in the inbox with an id, read_item reads the one with that id.
draft writes an email and leaves it open for the user to check. Nothing here can send: the user presses Send.""")

CELL, ROW = "\x1f", "\x1e"
OLD = " If this is New Outlook: it may not allow this, the classic version does."


def _ask(body: str, *args, **kw) -> str:
    try:
        return bridge.osa(body, *args, launch=True, **kw)
    except BridgeError as e:
        raise BridgeError(f"{e}{OLD}" if "got an error" in str(e) else str(e)) from None


@bridge.tool(0)
def unread_count() -> str:
    """How many unread emails are in the inbox."""
    return f"Unread in the inbox: {_ask('return unread count of inbox') or 'unknown'}"


@bridge.tool(0)
def recent(count: int = 10, unread_only: bool = False) -> str:
    """The newest emails in the inbox: id, date, sender and subject. Not the text."""
    raw = _ask('''set f to inbox
set n to count of messages of f
if n is 0 then return ""
set want to (item 1 of argv) as integer
set cellEnd to item 3 of argv
set i to 1
set d to 1
if n > 1 then
if (time received of message 1 of f) < (time received of message n of f) then
set i to n
set d to -1
end if
end if
set out to ""
set found to 0
set looked to 0
repeat while found < want and i > 0 and i ≤ n and looked < 200
set m to message i of f
if item 2 of argv is "no" or not (is read of m) then
set who to ""
try
set s to sender of m
set who to address of s
set who to (name of s) & " <" & who & ">"
end try
set unreadMark to ""
if not (is read of m) then set unreadMark to "unread"
set out to out & (id of m) & cellEnd & ((time received of m) as text) & cellEnd & who & cellEnd & (subject of m) & cellEnd & unreadMark & item 4 of argv
set found to found + 1
end if
set i to i + d
set looked to looked + 1
end repeat
return out''', limit(count, 30), "yes" if unread_only else "no", CELL, ROW, timeout=60)
    rows = [r.split(CELL) for r in raw.split(ROW) if r.count(CELL) == 4]
    return "\n".join(f"id {i}: {when}, {who or 'unknown sender'}: {subj or '(no subject)'}{' (unread)' if flag else ''}"
                     for i, when, who, subj, flag in rows) or "Nothing found in the inbox."


@bridge.tool(0)
def read_item(id: int) -> str:
    """The text of one email. Get the id from recent."""
    return _ask('''set m to message id ((item 1 of argv) as integer)
set who to ""
try
set s to sender of m
set who to address of s
set who to (name of s) & " <" & who & ">"
end try
return "From: " & who & linefeed & "Date: " & ((time received of m) as text) & linefeed & "Subject: " & (subject of m) & linefeed & linefeed & (plain text content of m)''',
                int(id), timeout=40).replace("\r", "\n")


# Tier 3 although nothing is sent: writing a mail for you has always asked first (policy rule osa.send).
@bridge.tool(3)
def draft(to: str, subject: str, text: str) -> str:
    """Write an email and leave it open as a draft. It is NOT sent. Several addresses: put a comma between them."""
    people = [a.strip() for a in re.split(r"[,;]", to) if a.strip()]
    wrong = [a for a in people if not re.fullmatch(r"[^\s@<>\"]+@[^\s@<>\"]+\.[^\s@<>\"]+", a)]
    if wrong or not people or len(people) > 20:
        raise BridgeError(f"{wrong[0]} isn't an email address." if wrong else "Give 1 to 20 email addresses.")
    _ask('''set m to make new outgoing message with properties {subject:item 1 of argv, plain text content:item 2 of argv}
repeat with i from 3 to count of argv
make new to recipient at m with properties {email address:{address:item i of argv}}
end repeat
open m''', subject.strip(), text.strip(), *people)
    return f"The draft to {', '.join(people)} is open in Outlook. It is not sent: the user checks it and presses Send."


SAMPLES = {"unread_count": {}, "recent": {"count": 5, "unread_only": True}, "read_item": {"id": 1234},
           "draft": {"to": "ana@example.com, ben@example.com", "subject": "Friday", "text": "See you at ten."}}
