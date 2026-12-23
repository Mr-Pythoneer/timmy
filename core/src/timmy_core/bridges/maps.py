"""Maps: Apple's documented map links (developer.apple.com, "Adopting unified Maps URLs"). They only open; nothing comes back."""
import urllib.parse

from ._shared import open_link
from .lib import Bridge

bridge = Bridge("Maps", "com.apple.Maps", keep_open=True, about="""
search_map shows a place or a kind of place on the map, directions shows the way. The answer is on the user's screen: Timmy
doesn't see distances or times, so don't make them up.""")


def _open(what: str, **query: str) -> None:
    open_link(f"https://maps.apple.com/{what}?" + urllib.parse.urlencode({k: v for k, v in query.items() if v}, quote_via=urllib.parse.quote), bridge.path)


@bridge.tool(1)
def search_map(text: str) -> str:
    """Show a place, an address, or a kind of place near somewhere, like "pizza in Toronto"."""
    if not text.strip():
        return "Say what to look for."
    _open("search", query=text.strip())
    return f"Maps shows {text.strip()}."


@bridge.tool(1)
def directions(to: str, start: str = "", by: str = "driving") -> str:
    """Show the way to a place. Without start: from here. by: driving, walking, transit or cycling."""
    if by not in ("driving", "walking", "transit", "cycling"):
        return "by is driving, walking, transit or cycling."
    if not to.strip():
        return "Say where to."
    _open("directions", source=start.strip(), destination=to.strip(), mode=by)
    return f"Maps shows the way to {to.strip()} ({by})."


SAMPLES = {"search_map": {"text": "coffee & cake in Zürich"}, "directions": {"to": "1 Infinite Loop, Cupertino", "by": "walking"}}
