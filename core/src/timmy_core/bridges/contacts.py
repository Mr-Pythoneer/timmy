"""Contacts, through its AppleScript dictionary. People can be looked up and added, never changed or deleted."""
import re

from ._rows import rows, when
from .lib import Bridge, BridgeError, limit

bridge = Bridge("Contacts", "com.apple.AddressBook", about="""
find_contact gives phone numbers and email addresses by name, company or email; use it before writing to someone.
contact_details has everything about one person. add_contact makes a new entry; existing ones can't be changed.""")

_SHORT = '''set out to out & name of p & fs
if organization of p is not missing value then set out to out & organization of p
set out to out & fs
repeat with x in phones of p
set out to out & (label of x) & " " & (value of x) & "; "
end repeat
set out to out & fs
repeat with x in emails of p
set out to out & (value of x) & "; "
end repeat
set out to out & fs & id of p & rs'''


def _label(s: str) -> str:
    return re.sub(r"_\$!<(.*?)>!\$_", lambda m: m.group(1).lower(), s).replace("missing value ", "").strip("; ")   # how Apple stores "Mobile"


def _lines(found: list[list[str]], nothing: str) -> str:
    out = []
    for name, org, phones, emails, _ in found:
        bits = [x for x in (org if org != name else "", _label(phones), emails.strip("; ")) if x]
        out.append(f"{name}: {' | '.join(bits) or 'no phone or email'}")
    return "\n".join(out) or nothing


@bridge.tool(0)
def find_contact(text: str, count: int = 10) -> str:
    """People whose name, nickname or company contains text, or who have exactly that email. Gives phone numbers and emails."""
    if not text.strip():
        raise BridgeError("Say who to look for.")
    return _lines(rows(bridge, '''set k to item 1 of argv
set found to (people whose name contains k or nickname contains k or organization contains k)
if (count of found) is 0 then set found to (people whose value of emails contains k)
repeat with i from 1 to count of found
if i > ((item 2 of argv) as integer) then exit repeat
set p to item i of found
''' + _SHORT + '''
end repeat''', text.strip(), limit(count, 30), launch=True), "Nobody like that in Contacts.")


@bridge.tool(0)
def contact_details(name: str) -> str:
    """Everything about one person: phones, emails, addresses, birthday, job and notes."""
    r = rows(bridge, '''set k to item 1 of argv
set found to (people whose name is k)
if (count of found) is 0 then set found to (people whose name contains k)
if (count of found) is 0 then error "Nobody called " & k & " in Contacts."
set p to item 1 of found
set more to count of found
''' + _SHORT + '''
if job title of p is not missing value then set out to out & "Job" & fs & job title of p & rs
if birth date of p is not missing value then set out to out & "Birthday" & fs & (((birth date of p) as «class isot») as string)
set out to out & rs
repeat with x in addresses of p
if formatted address of x is not missing value then set out to out & "Address" & fs & formatted address of x & rs
end repeat
repeat with x in urls of p
set out to out & "Web" & fs & value of x & rs
end repeat
try
if note of p is not missing value then set out to out & "Notes" & fs & note of p & rs
end try
if more > 1 then set out to out & "Also" & fs & (more - 1) & " more with a name like that; find_contact lists them" & rs''', name.strip(), launch=True)
    if not r:
        raise BridgeError("Contacts gave no answer.")
    out = [_lines(r[:1], "")]
    for kind, value in (x for x in r[1:] if len(x) == 2):
        if kind == "Birthday":
            value = when(value)[4:-6].replace(" 1604", "")      # 1604 is how Contacts says "year unknown"
        out.append(f"{kind}: {value.replace(chr(10), ', ')}")
    return "\n".join(out)


@bridge.tool(0)
def contact_groups() -> str:
    """The names of the groups in Contacts."""
    return bridge.osa('''set AppleScript's text item delimiters to linefeed
return (name of groups) as text''', launch=True) or "There are no groups."


@bridge.tool(0)
def group_members(group: str, count: int = 30) -> str:
    """The people in one group, with phone numbers and emails."""
    return _lines(rows(bridge, '''set hits to (groups whose name is (item 1 of argv))
if (count of hits) is 0 then error "There is no group called " & (item 1 of argv) & "."
set found to people of item 1 of hits
repeat with i from 1 to count of found
if i > ((item 2 of argv) as integer) then exit repeat
set p to item i of found
''' + _SHORT + '''
end repeat''', group.strip(), limit(count), launch=True, timeout=60), "That group is empty.")


@bridge.tool(2)
def add_contact(first_name: str, last_name: str = "", phone: str = "", email: str = "") -> str:
    """Add a new person to Contacts."""
    first, last, phone, email = (x.strip() for x in (first_name, last_name, phone, email))
    if not (first or last):
        raise BridgeError("The contact needs a name.")
    if phone and not re.fullmatch(r"\+?[\d\s().\-/]{3,30}", phone):
        raise BridgeError(f"{phone} doesn't look like a phone number.")
    if email and not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+", email):
        raise BridgeError(f"{email} doesn't look like an email address.")
    r = rows(bridge, '''set {f, l, ph, em} to {item 1 of argv, item 2 of argv, item 3 of argv, item 4 of argv}
if (count of (people whose name is (item 5 of argv))) > 0 then error (item 5 of argv) & " is already in Contacts."
set p to make new person with properties {first name:f, last name:l}
if ph is not "" then make new phone at end of phones of p with properties {label:"mobile", value:ph}
if em is not "" then make new email at end of emails of p with properties {label:"home", value:em}
save
''' + _SHORT, first, last, phone, email, f"{first} {last}".strip(), launch=True)
    if not r:
        raise BridgeError("Contacts didn't confirm the new entry.")
    return "Added " + _lines(r, "")


SAMPLES = {"find_contact": {"text": "Anna"}, "contact_details": {"name": "Anna Example"}, "contact_groups": {},
           "group_members": {"group": "Family"},
           "add_contact": {"first_name": "Anna", "last_name": "Example", "phone": "+1 555 0100", "email": "anna@example.com"}}
