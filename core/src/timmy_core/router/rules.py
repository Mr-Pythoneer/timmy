"""Zero-cost routing rules (docs/phase4-contracts.md §1).

`apply_rules(text, has_image=False)` returns a `RuleHit` or None. Only a hit with
confidence >= RULE_CONFIDENT (0.85) skips the classifier; weaker hits are hints the
router combines with the classifier (a weak "tool" hint wins ties, because talking
when the user wanted something done is the bad error, D-20).

Rule of thumb, same as the eval labels: asking HOW = chat; asking Timmy to DO it, or
needing live or local information = tool.

Order matters. Strong "tool" evidence (an attached image, a URL, "this" pointing at
the screen) is checked before the "how do I…" chat rule, and the how-to rule before
the imperative-verb rule, so "how do you open the terminal" stays chat.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

RULE_CONFIDENT = 0.85


@dataclass(frozen=True)
class RuleHit:
    route: str              # "chat" | "tool"
    confidence: float
    needs_vision: bool = False
    needs_browser: bool = False
    reason: str = ""


def _rx(p: str) -> re.Pattern:
    return re.compile(p, re.I)


# ---------- normalising voice/text input ----------

_FILLER = _rx(r"\b(um+|uh+|er+m?|hmm+|like|so|okay|ok|pls|plz|please|real quick|quickly|just|actually|"
              r"hey timmy|timmy|yo|hey)\b[,.!]?\s*")
_POLITE = _rx(r"^(can|could|would|will|wo)(n'?t)? (you|u|ya)( please)?\s+|^(i want you to|i need you to|"
              r"i'?d like you to|go ahead and|try to|help me)\s+")


def normalise(text: str) -> str:
    t = " ".join(text.lower().replace("’", "'").split())
    t = _FILLER.sub("", t).strip(" ,.!")
    return " ".join(t.split())


def strip_polite(t: str) -> str:
    prev = None
    while prev != t:
        prev, t = t, _POLITE.sub("", t).strip()
    return t


# ---------- vocab ----------

_URL = _rx(r"https?://|\bwww\.|\b[\w-]+\.(com|org|net|io|dev|edu|gov|co|ai|info|me|tv|news|wiki|ly|app|uk|de|fr)"
           r"(/\S*)?\b|\b(github|youtube|reddit|wikipedia|hacker news|hn|google|amazon|ebay|twitter|instagram|"
           r"tiktok|netflix|bbc|cnn|nytimes|stack ?overflow|canvas|blackboard|course site|course page)\b")
_IMAGE_ATTACHED = _rx(r"\[(image|photo|picture|screenshot) attached")
_PASTED = _rx(r"[:\n`]\s*\S.{6,}|[{};=<>^$\\]")   # content after a colon, code-ish characters

# "this"/"here"/"what I'm looking at" with nothing pasted: the screen.
_SCREEN = _rx(r"\b(on|of) (my|the) screen\b|\bscreen ?shot (this|that)\b|\bscreenshot this\b|"
              r"\bwhat am i (even )?looking at\b|\bwhat('s| is) (this|that) (on|in)\b|"
              r"\bthis (error|popup|pop-up|window|dialog|message|alert|warning|button|page|tab|code|screen|chart|"
              r"graph|diagram|thing|app|menu|form|field|website|site|email|doc|document|pdf|image|picture|photo|"
              r"text|paragraph)\b|\b(click|press|tap) here\b|\bwhich button\b|\bwhere do i click\b|"
              r"\bwhat i (just )?(wrote|typed)\b|\b(look|looking) at (this|that|my screen|the screen)\b")

# Facts only this Mac knows.
_LOCAL = _rx(r"\b(battery|charge)\b.*\b(have|left|at|level|percent|%)\b|\bhow much battery\b|"
             r"\b(disk|storage|drive|ssd) ?(space)?\b.*\b(left|free|have|using|used|full)\b|"
             r"\bhow much (free )?(disk|storage|space|room)\b|\bhow much (storage|space|room) (is|are|does)\b|"
             r"\b(eating|using|hogging|taking up) (all )?(my )?(ram|memory|cpu|space|storage)\b|"
             r"\bwhat('s| is) (eating|using|hogging)\b|"
             r"\b(what|which) (apps?|programs?|process(es)?) (is|are|uses?) (using |eating |hogging |taking )?(up )?(the )?(most|all)\b|"
             r"\b(what|which) (macos|os|mac ?os) (version )?(am i|is this|do i)\b|\bmacos version\b.*\b(i|my)\b|"
             r"\bam i (on|connected to) (wifi|wi-fi|the internet|ethernet|vpn|a vpn)\b|"
             r"\bis my (vpn|wifi|wi-fi|bluetooth|mic|camera|internet)\b|\bwifi password\b|"
             r"\bwhy is my (mac|computer|laptop|macbook) (so )?(slow|hot|loud|lagging)\b|"
             r"\b(right now|currently)\b.*\b(my mac|my computer|running|open)\b|"
             r"\bwhat('s| is| apps are) (open|running)\b|\buptime\b|"
             r"\bmy (ip|ip address|mac address|serial number|hostname|computer name|username|screen resolution)\b|"
             r"\b(does|is|on|in) my (mac|computer|laptop|macbook)\b|\bwhat time is it\b|"
             r"\bwhat('s| is) (the )?(date|day|time)( today| now| right now| it is)?\??$|"
             r"\bwhat('s| is) (playing|on) (right now|now)\b")

# Things that change over time: the web.
_LIVE = _rx(r"\b(weather|forecast|temperature outside|rain(ing)? (today|tomorrow|later))\b|"
            r"\b(going to|gonna|will it) (rain|snow|storm|be (hot|cold|sunny|windy))\b|"
            r"\b(right now|today|tonight|this weekend)\b.*\?$|\b(time|date) (in|at) \w+.*\b(now|right now)\b|"
            r"\b(latest|newest|most recent|current|currently|right now|rn|today'?s?|tonight|tomorrow|"
            r"this week'?s?|yesterday)\b.*\b(version|release|price|score|news|update|weather|rate|stock|game|"
            r"match|iphone|model|deadline|hours|open|close|status)\b|"
            r"\b(latest|newest) (version|release|iphone|macbook|model|update)\b|\bthe latest\b|"
            r"\b(who won|final score|scores?)\b.*\b(game|match|last night|yesterday|today)\b|\bwho won\b|"
            r"\b(price|cost) of (bitcoin|btc|eth|ethereum|gold|a? ?stock|\w+ stock)\b|\bstock price\b|"
            r"\b(bitcoin|btc|ethereum)\b.*\b(price|worth|at)\b|\bprice of\b|"
            r"\b(euros?|dollars?|usd|eur|gbp|pounds?|yen|yuan|rmb|hkd|cad|aud|pesos?|rupees?)\b.*\b(in|to)\b.*"
            r"\b(euros?|dollars?|usd|eur|gbp|pounds?|yen|yuan|rmb|hkd|cad|aud|pesos?|rupees?)\b|"
            r"\bis \w+ down\b|\b(news|headlines|top stor(y|ies))\b|"
            r"\bwhen is the next\b|\bwhat time does\b.*\b(open|close)\b|\b(open|close)s? today\b")

# The user's own calendar ("…today?" alone would otherwise count as live web data).
_CALENDAR = _rx(r"\bmy (calendar|schedule|day|agenda|(next|first|last) (meeting|appointment|class|event)|"
                r"meetings?|appointments?)\b|\bam i (free|busy)\b|"
                r"\bdo i have (any |a |an )?(meetings?|appointments?|events?|anything (on|scheduled|planned))\b|"
                r"\bon (the|my) calendar\b|\b(what|which) class(es)? (do|am) i\b|"
                r"\b(what|which|any|is there)\b[^.?!]{0,30}\b(homework|assignments?)\b[^.?!]{0,30}"
                r"\b(do i have|due|today|tonight|tomorrow|this week|left)\b|\bdo i have (any |more )?(homework|assignments?)\b|"
                r"\bmy (homework|assignments)\b.{0,20}\bdue\b|\b(what'?s|what is|anything) due\b")
_LIVE_TOPIC = _rx(r"\b(weather|forecast|rain|snow|news|headlines|price|score|economic calendar)\b")

# Things the user's own apps or files hold.
_LOCAL_DATA = _rx(r"\bmy (calendar|schedule|reminders?|notes?|emails?|inbox|messages?|texts?|downloads?|desktop|"
                  r"documents?|files?|photos?|todo|to-do|shopping list|contacts?)\b|"
                  r"\b(unread|new) (emails?|messages?|texts?)\b|\b[\w-]+\.(txt|md|pdf|docx?|csv|json|py|js|ts|"
                  r"swift|png|jpe?g|heic|key|pages|xlsx?|pptx?|zip)\b|\b(notes|docs|documents|desktop|downloads)"
                  r"/[\w./-]+")

# "What's in A1 to C5 in Excel?": Timmy can look there (timmy_core/bridges). Names that are also ordinary words need "app"
# ("tempo in music"). A question about a word or an idea stays chat: "what is a macro in Excel?".
_IN_APP = _rx(r"\b(in|on|from|with|using|to) (my |the )?(contacts|reminders|finder|safari|(google )?chrome|(microsoft )?(word|excel|"
              r"powerpoint|outlook)|blender|openscad|libre ?office|darktable|audacity|bambu ?studio|arduino( ide)?|draw things|"
              r"(vs|visual studio) ?code|pycharm|xcode|utm|unity( hub)?|lm studio|hammerspoon|(ü|u|ue)bersicht|kitty|qflipper|steam|"
              r"prism( launcher)?|itch|anki|trilium( notes)?|ledger|scanner|class ?capture|tax collector|quicktime( player)?|textedit)"
              r"(?=[?.!,]|$| (app|right now|now|today|tomorrow|still|again|please)\b)|"
              r"\b(in|on|from|with|using) (my |the )?(music|photos|pages|maps|preview|notes|arc|tv|dictionary|messages|mail) app\b")
_ABOUT_WORDS = _rx(r"^(what('s| is| are) (a|an|the difference|the point|the meaning)\b|what does\b.*\b(do|mean)\b|explain\b|why\b)")

_HOWTO = _rx(r"^(how (do|can|should|would|could|to) (i|you|u|we|one|people)?\b|how to\b|how does\b|how do\b|"
             r"how is\b|how are\b|"
             r"what('s| is) the (best |easiest |fastest |quickest )?(shortcut|keyboard shortcut|command|way|trick|"
             r"key|hotkey) (to|for)\b|is it (safe|ok|okay|bad|normal|worth)\b|is there a (way|shortcut)\b|"
             r"any tips\b|tips (for|on)\b|what should i\b|should i\b|whats? (a|the) good way\b|"
             r"what('s| is) the (best|right|proper|correct) way\b)")

_GREETING = _rx(r"^(hi+|hello+|helo( helo)?|hey+|heya|hiya|yo+|sup|wassup|what'?s up|whats up|howdy|"
                r"good (morning|afternoon|evening|night)|morning|evening|gm|gn|night|nighty night|"
                r"hey there|you there|are you there|u there)\b")
_THANKS = _rx(r"^(thanks|thank you|thx|ty|tysm|cheers|nice|cool|awesome|great|perfect|lol|lmao|haha+|hah|"
              r"good job|nice job|well done|nice one|i love you|love you|you rock|"
              r"nvm|never ?mind|no worries|all good|ok cool|got it|bye|see ya|later|good night)\b")
_JOKE = _rx(r"\b(joke|jokes|pun|puns|roast me|roast|limerick|haiku|poem|riddle|knock knock|say something funny|"
            r"make me laugh|entertain me|fun fact|wrong answers only|rap about|song about|story about)\b")
_SMALLTALK = _rx(r"^(i'?m|im|i am|i feel|i finally|i just|ugh|ughh+|omg|wow|man|dude|bro|you'?re|youre|you are|"
                 r"are you|do you|did you|have you|what('s| is) your|whats your|who are you|who made you|"
                 r"what can you|can you keep|tell me about yourself|how are you|how'?s your|hows your|"
                 r"how was your)\b")
_OPINION = _rx(r"\b(or|vs\.?|versus)\b.*\b(better|best|cooler|which|be honest|prefer)\b|"
               r"\b(which is|what'?s) (better|cooler|best)\b|\bdo you (think|like|prefer)\b|\bworth it\b|"
               r"\bbe honest\b|\byour (favou?rite|opinion|take)\b|\b(tabs or spaces|dark mode or light mode)\b|"
               r"\b\w+ or \w+[?,!]?$")
_KNOWLEDGE = _rx(r"^(what (is|are|was|were|does|do|did)|what'?s|whats|who (is|was|wrote|invented|discovered|"
                 r"painted|made)|why (is|are|do|does|did)|when (did|was|were)|where (is|was|are|did)|"
                 r"explain|define|definition of|meaning of|tell me about|what'?s the difference|"
                 r"whats the diff?ere?nce|difference between|give me (a|an|some)|translate|summari[sz]e the plot|"
                 r"what year|how many|how much|how far|how long|how old|how big|how tall)\b")
_MATH = _rx(r"\d\s*([-+*/x×÷^%]|times|plus|minus|divided by|over|to the power|squared|cubed|percent)\s*\d|"
            r"\b(\d+(\.\d+)?\s*%\s*of)\b|\b(percent of|derivative|integral|solve|factor|simplify|square root|"
            r"sqrt|power of|how many (seconds|minutes|hours|days|weeks|ounces|grams|inches|feet|cups|meters|"
            r"kilometers|miles)|convert \d+(\.\d+)? ?(f|c|fahrenheit|celsius|kelvin|km|miles|kg|lbs?|pounds|"
            r"inches|cm|feet|meters|ounces|grams|cups))\b|\bequals\b.*\d|\b\d+\s*(fahrenheit|celsius|kelvin)\b")
_CREATIVE = _rx(r"^(write|make up|come up with|give me|draft|rewrite|rephrase|reword|paraphrase|translate|"
                r"brainstorm|suggest|help me (name|think|come up|write|pick|decide))\b")

# Verbs that ask Timmy to act. `_DO_OBJ` handles the verbs that are also used for chat ("write me a poem").
_DO_VERB = _rx(r"^(open|launch|start|quit|close|kill|force quit|click|press|tap|double click|right click|scroll|"
               r"type|find|locate|search|download|upload|install|uninstall|update|run|execute|move|rename|copy|"
               r"paste|duplicate|delete|remove|trash|empty|zip|unzip|compress|extract|send|text|email|e-mail|"
               r"message|dm|reply|forward|call|facetime|remind|schedule|book|set|turn|switch|toggle|enable|"
               r"disable|mute|unmute|pause|resume|play|skip|stop|lock|unlock|restart|reboot|shut down|"
               r"shutdown|log out|sleep|eject|mount|connect|disconnect|pair|check|look up|lookup|google|"
               r"browse|visit|go to|navigate|bookmark|summari[sz]e|read|list|show me|show|clean up|"
               r"clean|tidy|organi[sz]e|sort|archive|backup|back up|sync|save|export|print|screenshot|"
               r"take a screenshot|record|add|append|insert|resize|maximi[sz]e|minimi[sz]e|hide|fullscreen|"
               r"split|snap|tile|mark|star|flag|label|tag|undo|redo|retry|do it|try (that|it) again|"
               r"brighten|dim|lower|raise|increase|decrease|bump|crank|max|fetch|grab|pull up|bring up|"
               r"put|drop|attach|share|airdrop|convert (this|that|the|my|these|those|all)|transcribe|"
               r"compare (my|the|these)|count (the|my|how many files))\b")
_DO_OBJ = _rx(r"^(make|create|write|new|build|generate|draft|start|set up|setup)\b.*\b(folder|file|note|notes|"
              r"reminder|event|doc|document|(todo|to-do|shopping|grocery|reading) list|todo|to-do|playlist|alarm|timer|shortcut|project|repo|"
              r"directory|spreadsheet|email|message|calendar|script|\.\w{2,4})\b")
_DO_ANYWHERE = _rx(r"\b(remind me|set (a|an) (timer|alarm|reminder)|turn (on|off|up|down)|"
                   r"(text|email|message|tell|ping|dm) (\w+ )?(that|saying|i'?ll|im|i'm|i am|to)\b|"
                   r"and (send|email|text|save|put|move|open|play|remind)\b|"
                   r"in (my )?(reminders|notes|calendar|finder)\b|on youtube\b)")
_TELL_PERSON = _rx(r"^(?:ask|message) claude\b|^tell (?!me\b|us\b|a\b|an\b|the\b|some\b|him a\b|her a\b)\w+ ")
_FOLLOWUP_TOOL = _rx(r"^(do (it|that|this) again|try (that|it|again)|again|undo( that| it)?|redo|retry|"
                     r"yes,? (go ahead|do it)|go ahead|do it|ok do it|same (for|with)|now do|do the same)\b|"
                     r"\bdo the same (for|with|to)\b")
_PERSONAL = _rx(r"\b(my|mine|am i|do i have|i have|i'?m on|right now|currently|today|tonight|tomorrow|"
                r"this (week|weekend|morning|afternoon|evening)|yesterday|last night|now)\b")
_NEED = _rx(r"^(i need|i want|get me|i'?d like)\b.*\b(the|my)\b.*\b(file|slides|pdf|notes|folder|doc|"
            r"document|photo|screenshot|email|link)s?\b")
_COMPLAINT_DEVICE = _rx(r"^my (screen|display|volume|sound|mac|music|wifi)\b.*\b(too|so|way too)\b.*"
                        r"\b(bright|dark|loud|quiet|dim|slow)\b")


def _browser_hint(t: str) -> bool:
    return bool(_URL.search(t) or _LIVE.search(t) or re.search(r"\b(web|online|internet|website|search for|"
                                                                 r"look up|lookup|google|tutorial|flights?)\b", t))


def apply_rules(text: str, has_image: bool = False) -> RuleHit | None:
    raw = " ".join(text.lower().replace("’", "'").split())
    t = normalise(text)
    core = strip_polite(t)
    if has_image or _IMAGE_ATTACHED.search(raw):
        return RuleHit("tool", 0.97, needs_vision=True, needs_browser=bool(_URL.search(raw)),
                       reason="an image is attached")
    if not core:
        return RuleHit("chat", 0.9, reason="greeting or filler only") if t or raw else None

    pasted = bool(_PASTED.search(raw))

    # ---- strong tool evidence
    if re.search(r"https?://|\bwww\.|\b[\w-]+\.(com|org|net|io|dev|edu|gov|co|ai|app)(/\S*)?\b", raw):
        return RuleHit("tool", 0.95, needs_browser=True, reason="mentions a URL")
    if _SCREEN.search(core) and not pasted:
        return RuleHit("tool", 0.92, needs_vision=True, needs_browser=bool(_browser_hint(core)),
                       reason="points at the screen")
    if re.fullmatch(r"(explain|what does|whats|what's|what is|read|fix|check|summari[sz]e|translate|review|"
                    r"debug)( (this|that|it))?( (code|mean|say|do|error|for me))*\??", core) and not pasted:
        return RuleHit("tool", 0.86, needs_vision=True, reason="'this' with nothing pasted")

    # ---- follow-ups that repeat or undo an action
    if _FOLLOWUP_TOOL.search(core):
        return RuleHit("tool", 0.86, reason="repeats/undoes/confirms an action")

    # ---- how-to and advice questions are chat unless they need live or local data
    if _HOWTO.search(core):
        if _LIVE.search(core) and not re.search(r"\bhow (do|can|to)\b", core):
            return RuleHit("tool", 0.7, needs_browser=True, reason="how-question about live data")
        return RuleHit("chat", 0.9, reason="asks how / for advice")

    # ---- local state and live data
    if _LOCAL.search(core):
        return RuleHit("tool", 0.9, reason="asks about this Mac's live state")
    if _CALENDAR.search(core) and not _LIVE_TOPIC.search(core):
        return RuleHit("tool", 0.9, reason="asks about the user's calendar")
    if _LIVE.search(core) and not _MATH.search(core):
        return RuleHit("tool", 0.9, needs_browser=True, reason="needs live data from the web")

    # ---- imperative "do" requests (also "can you …?" once the politeness is stripped)
    if _TELL_PERSON.search(core) or _DO_ANYWHERE.search(core):
        return RuleHit("tool", 0.9, needs_browser=_browser_hint(core), reason="asks Timmy to do something")
    if _DO_OBJ.search(core) and not re.search(r"^(write|make|draft|generate) (me )?(a |an )?(poem|haiku|story|joke|"
                                              r"song|limerick|essay|pun|rap|list of (ideas|names))\b", core):
        return RuleHit("tool", 0.9, needs_browser=_browser_hint(core), reason="asks Timmy to make something")
    m = _DO_VERB.search(core)
    if m and not re.match(r"^(show me how|tell me|read me a|list (some|a few|the best|ideas|reasons|ways)|"
                          r"check out\b|look up to|play (a game|with)|set up\b(?!.*\b(my|the)\b))", core):
        verb = m.group(1)
        weak = verb in ("show", "list", "read", "check", "start", "stop", "put", "add", "mark", "sort", "update",
                        "summarize", "summarise",
                        "split", "count", "compare", "max", "clean", "record", "call", "lower", "raise",
                        "increase", "decrease")
        return RuleHit("tool", 0.8 if weak and not _LOCAL_DATA.search(core) else 0.9,
                       needs_browser=_browser_hint(core),
                       needs_vision=bool(re.search(r"\b(screen|this page|this window)\b", core)),
                       reason=f"imperative '{verb}'")
    if _NEED.search(core):
        return RuleHit("tool", 0.8, reason="asks for a local thing")
    if _COMPLAINT_DEVICE.search(core):
        return RuleHit("tool", 0.75, reason="device complaint that implies a setting change")
    if _LOCAL_DATA.search(core) and not pasted:
        return RuleHit("tool", 0.88 if re.search(r"^(what|whats|what's|do i|did i|is|are|any|when|where|who|"
                                                 r"how many|which)\b", core) else 0.75,
                       reason="needs the user's own data")
    if _IN_APP.search(core) and not _ABOUT_WORDS.search(core) and not pasted:
        return RuleHit("tool", 0.88, reason="asks for something in one of the user's apps")
    if re.search(r"\b(look (it |this |that )?up|search (for|online)|find (me|out)|google it)\b", core):
        return RuleHit("tool", 0.88, needs_browser=True, reason="asks for a lookup")

    # ---- chat
    if _GREETING.search(t or raw) and len(core.split()) <= 6:
        return RuleHit("chat", 0.95, reason="greeting")
    if _THANKS.search(core) and len(core.split()) <= 6:
        return RuleHit("chat", 0.93, reason="thanks / reaction")
    if _JOKE.search(core):
        return RuleHit("chat", 0.93, reason="joke / creative")
    if _MATH.search(core):
        return RuleHit("chat", 0.92, reason="maths with no data source")
    if _CREATIVE.search(core):
        return RuleHit("chat", 0.88, reason="writing in the reply itself")
    if _SMALLTALK.search(core):
        return RuleHit("chat", 0.88, reason="small talk / about Timmy")
    if _OPINION.search(core):
        return RuleHit("chat", 0.87, reason="asks for an opinion")
    if _KNOWLEDGE.search(core):
        if _PERSONAL.search(core):   # "what is my ip", "what's playing right now": not general knowledge
            return RuleHit("tool", 0.7, reason="question about the user's own or current state")
        return RuleHit("chat", 0.86, reason="explanation / general knowledge")
    if len(core.split()) <= 3 and re.fullmatch(r"[a-z' ]+\??", core) and not _DO_VERB.search(core):
        return RuleHit("chat", 0.6, reason="very short, no action word")
    return None
