"""Everything the owner and Benji said, on every channel, searchable from any of them: so what
was asked by voice can be found from Discord, a text, the Benji window or claude.ai (through MCP),
and the other way round. Each conversation already sees the other channels' last few exchanges
(llm.OTHERS_NOTE); this reaches further back, and into what Benji sent by itself.
"""

import json
import re
import time
from datetime import datetime

from benji import learn, notify
from benji.tools import tool

SHOWN = 12  # matches given back, newest first
# llm.CHANNELS and two more (llm imports the tools, so it can't be imported here at the start)
CHANNELS = {"voice": "by voice", "discord": "in Discord", "terminal": "in the terminal",
            "text": "by text message (@benji)", "email": "by email (@benji)",
            "claude": "from a Claude session on the owner's devices",
            "window": "in the Benji window", "sent": "sent by Benji unprompted"}


def _words(text):
    return [w for w in re.findall(r"[a-z0-9']+", text.lower()) if len(w) > 1]


def _lines(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _records():
    """(epoch, channel, owner's words or None, Benji's) for everything logged, any order."""
    for line in _lines(learn.EXCHANGES):
        try:
            r = json.loads(line)
            yield (datetime.fromisoformat(r["time"]).timestamp(), r["channel"], r.get("heard"),
                   r.get("reply") or r.get("said") or "")
        except (ValueError, KeyError, TypeError):
            continue
    for line in _lines(notify.SENT_FILE):
        try:
            e = json.loads(line)
            yield float(e["at"]), "sent", None, f"({e.get('where', 'sent')}) {e['text']}"
        except (ValueError, KeyError, TypeError):
            continue
    from benji import llm
    for w in llm.window_turns_all():
        yield w["at"], "window", w.get("heard"), w.get("reply") or ""


@tool("Search what the owner and Benji said on every channel (voice, Discord, the terminal, "
      "texts and emails to @benji, Claude sessions, the Benji window) and what Benji sent on its "
      "own (reminders, alerts, briefings), newest first. Use it when the owner refers to "
      "something said or sent elsewhere or earlier (\"what did I ask you this morning?\", "
      "\"the link you sent me\", \"what did I tell you about the lab?\") and it isn't in this "
      "conversation. For the Benji window's whole conversations, use find_conversations.",
      search={"type": "string", "description": "Words to look for (all must appear), or empty "
                                               "for the latest"},
      channel={"type": "string", "enum": ["", *CHANNELS],
               "description": "Only this channel, or empty for all"},
      days={"type": "number", "description": "Only the last this many days, or 0 for any"})
def search_history(search, channel, days):
    wanted = _words(search)
    since = time.time() - days * 86400 if days else 0
    found = []
    for at, where, heard, said in _records():
        if at < since or (channel and where != channel):
            continue
        text = f"{heard or ''} {said}".lower()
        if all(w in text for w in wanted):
            found.append((at, where, heard, said))
    found.sort(key=lambda f: f[0], reverse=True)
    lines = []
    for at, where, heard, said in found[:SHOWN]:
        who = "it asked" if where == "claude" else "the owner"
        lines.append(f"- {time.strftime('%a %b %d %H:%M', time.localtime(at))}, "
                     f"{CHANNELS.get(where, where)}: "
                     + (f"{who}: {heard[:300]!r}; " if heard else "")
                     + f"{'Benji' if where != 'window' else 'it replied'}: {said[:500]!r}")
    if not lines:
        return "Nothing found" + (f" for {search!r}" if search else "") + "."
    more = len(found) - SHOWN
    return "\n".join(lines) + (f"\n({more} older matches not shown.)" if more > 0 else "")
