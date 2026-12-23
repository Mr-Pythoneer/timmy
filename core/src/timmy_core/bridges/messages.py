"""Messages, through its AppleScript dictionary. It has no message texts in it, only chats and people, so nothing here can
read a conversation (the database behind it is protected, and stays that way)."""
import re

from ._rows import rows
from .lib import Bridge, BridgeError, limit

bridge = Bridge("Messages", "com.apple.MobileSMS", keep_open=True, about="""
chats and find_person give names with their phone number or email. Conversations can't be read here.
send_message needs that exact number or email, not a name, and the user confirms every message.""")


@bridge.tool(0)
def chats(count: int = 20) -> str:
    """The chats in Messages: name of the chat or the people in it, with their number or email."""
    out = []
    for r in rows(bridge, '''repeat with i from 1 to count of chats
if i > ((item 1 of argv) as integer) then exit repeat
set c to chat i
set nm to ""
try
if name of c is not missing value then set nm to name of c
end try
set out to out & nm & fs
try
repeat with p in participants of c
set fn to ""
try
if full name of p is not missing value then set fn to full name of p
end try
set out to out & fn & " " & handle of p & "; "
end repeat
end try
set out to out & rs
end repeat''', limit(count), launch=True):
        name, people = r[0], r[1].strip("; ") if len(r) > 1 else ""
        out.append(f"{name}: {people}" if name and people else name or people)
    return "\n".join(x for x in out if x) or "Messages shows no chats."


@bridge.tool(0)
def find_person(name: str, count: int = 10) -> str:
    """The phone number or email of someone the user has written with, by name."""
    if not name.strip():
        raise BridgeError("Say who to look for.")
    got = rows(bridge, '''set found to (participants whose full name contains (item 1 of argv) or name contains (item 1 of argv))
repeat with i from 1 to count of found
if i > 50 then exit repeat
set p to item i of found
set out to out & full name of p & fs & handle of p & rs
end repeat''', name.strip(), launch=True)
    return "\n".join(list(dict.fromkeys(f"{a or name.strip()}: {b}" for a, b in got))[:limit(count)]) or "Nobody like that in Messages. Contacts may know."


@bridge.tool(3)
def send_message(to: str, text: str, sms: bool = False) -> str:
    """Send a message. to: the exact phone number (with + and country code) or email. sms: as a text message, not iMessage."""
    who = to.strip()
    if "@" not in who:
        who = re.sub(r"[\s().\-/]", "", who)
    if not re.fullmatch(r"\+?\d{5,15}|[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", who):
        raise BridgeError("to is one exact phone number or email address, not a name. find_person has it.")
    if sms and "@" in who:
        raise BridgeError("A text message needs a phone number.")
    if not text.strip():
        raise BridgeError("The message is empty.")
    bridge.osa('''if (item 3 of argv) is "sms" then
set found to (accounts whose service type is SMS and enabled is true)
else
set found to (accounts whose service type is iMessage and enabled is true)
end if
if (count of found) is 0 then error "Messages isn't signed in for that kind of message."
send (item 2 of argv) to participant (item 1 of argv) of (item 1 of found)''', who, text.strip(), "sms" if sms else "imessage", launch=True)
    return f"Messages took it for {who}. It doesn't tell whether it arrived."


SAMPLES = {"chats": {}, "find_person": {"name": "Anna"}, "send_message": {"to": "+1 555 010 0123", "text": "On my way"}}
