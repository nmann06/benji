"""The owner's Claude Code conversations: the Benji window's (on hyde, and on the Windows laptop,
whose window copies its own to hyde after each turn) and plain Claude Code's. They're read by
the window's own archive.py in ~/benji-wrapper, which keeps them together on hyde, so this and
the window's "pull up that conversation" see the same ones.
"""

import importlib.util
from pathlib import Path

from benji.tools import tool

ARCHIVE = Path.home() / "benji-wrapper" / "benji_code" / "archive.py"
READ_CHARS = 12000  # of one conversation passed to Claude: its start and its end past this

_archive = None


def archive():
    """archive.py, loaded from its file (it's standard library only, and not a package here)."""
    global _archive
    if _archive is None:
        if not ARCHIVE.exists():
            raise RuntimeError(f"The Benji window isn't installed on hyde ({ARCHIVE} is missing)")
        spec = importlib.util.spec_from_file_location("benji_window_archive", ARCHIVE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _archive = module
    return _archive


@tool("Find the owner's conversations in the Benji window (Claude Code, on hyde or their Windows "
      "laptop): newest first, or the best matches for a search. Use it when they ask about "
      "something they worked on or talked about there (\"what did we do in the window today?\", "
      "\"what did we decide about the power tracker?\"), then read_conversation the right one. "
      "Each line: id · title · when · computer · folder.",
      search={"type": "string", "description": "Words it's about, or empty for the latest ones"},
      days={"type": "number", "description": "Only ones from the last this many days, or 0 for any"})
def find_conversations(search, days):
    found = archive().find(search, days or 0, limit=10)
    return "\n".join(c.line() for c in found) or "No conversations found."


@tool("Read one of the owner's Benji window conversations (an id from find_conversations, or its "
      "first 8 characters): their prompts and Claude's replies, without the tool calls. A long one "
      "comes with its middle left out. Answer from it in your own words; don't read it out.",
      id={"type": "string", "description": "The conversation's id"})
def read_conversation(id):
    try:
        got = archive().read(id, READ_CHARS)
    except LookupError as e:
        return str(e.args[0] if e.args else e)
    head = " · ".join(p for p in (got["title"], got["when"], f"on {got['computer']}", got["cwd"]) if p)
    return f"{head}\n\n{got['transcript']}"
