"""Serves one app bridge with the real tool names and descriptions, but every tool only gives a made-up answer.
So the model's choices can be tested without touching an app or reading anything of yours."""
import functools
import sys

from timmy_core.bridges import load

ANSWERS = {"tasks": "- Lab report (Science): due Fri Jan 9, 11:59 PM", "due": "- Lab report (Science): due Fri Jan 9, 11:59 PM",
           "find_contact": "Anna Example: mobile +1 555 010 0123 | anna@example.com", "find_person": "Anna Example: +15550100123",
           "search_notes": "Pancakes (in Recipes, changed Mon 01 Dec 2026 10:00), id x-coredata://1/ICNote/p1",
           "search_photos": "IMG_1.HEIC, Sat 01 Aug 2026 12:00, id 0A1B2C3D-0000-1111-2222-333344445555/L0/001",
           "machines": "Windows: stopped\nUbuntu: started", "open_reminders": "Call grandma, due Thu 24 Dec 2026 17:00 (list Home), id x-apple-reminder://1",
           "decks": "- Biology: 12 to review, 0 in learning, 5 new, 80 cards in all", "instances": "- Modded: Minecraft 1.21, Fabric 0.16, 3.0 h played",
           "installed_games": "- Portal [400], 4.1 GB, last played 2026-12-01", "selection": "/Users/you/Desktop/essay.pdf",
           "recent": "id 12, Tue 22 Dec 2026 09:00, from Anna <anna@example.com>: Lunch? [unread]"}

b = load(sys.argv[1])
for name, (fn, tier) in list(b.tools.items()):
    def fake(*a, _n=name, **k):
        return ANSWERS.get(_n, f"{_n} worked. " + ", ".join(f"{x}: {y}" for x, y in k.items()))
    b.tools[name] = (functools.wraps(fn)(fake), tier)
b.serve()
