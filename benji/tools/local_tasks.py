"""The local task offer (see benji.local_task): Claude decides a request is real work and
asks "Local task, sir?"; the owner's yes is heard by the voice loop or the Discord bot, not by
Claude, and they start it."""

import time
from datetime import datetime

from benji import learn, local_task
from benji.tools import asker, tool, windows

# "This conversation": the exchanges before the request with no gap longer than this between
# them. Claude's own memory of the voice channel runs back days without a break, so asked to
# send "this conversation" (2026-12-12) it put in mishearings from the day before as well.
CONVERSATION_GAP = 5 * 60  # seconds
CONVERSATION_TURNS = 12


def recent_conversation(channel, now=None, records=None):
    """The exchanges on channel just before now, as logged, oldest first: back to the first
    gap of over CONVERSATION_GAP, at most CONVERSATION_TURNS. [(time, heard, reply)]."""
    now = time.time() if now is None else now
    if records is None:
        records = learn.exchanges_since(0)
    found, later = [], now
    for r in reversed(records):
        if r.get("channel") != channel or not r.get("heard"):
            continue
        try:
            when = datetime.fromisoformat(r["time"]).timestamp()
        except (KeyError, TypeError, ValueError):
            continue
        if when > now:
            continue
        if later - when > CONVERSATION_GAP or len(found) >= CONVERSATION_TURNS:
            break
        found.append((when, r["heard"], r.get("reply") or r.get("said") or ""))
        later = when
    return found[::-1]


def _with_conversation(request, channel):
    """request with the conversation just before it, word for word, so the task works from
    what was said rather than Claude's summary of it."""
    turns = recent_conversation(channel)
    if not turns:
        return request
    lines = "\n".join(f'- {time.strftime("%H:%M", time.localtime(t))} the owner: "{heard}"; '
                      f'Benji: "{reply}"' for t, heard, reply in turns)
    return (f"{request}\n\nThe conversation just before this request ({channel}, as logged; "
            f"the request above is Benji's summary, so where they differ go by this):\n{lines}")


@tool("Offer to do a piece of work as a local task: a Claude Code session in a window on this "
      "computer that works on it by itself for as long as it takes and saves the result to "
      "OneDrive (class work) or Google Drive. Use it when the owner asks you to actually do a "
      "job rather than tell them something: homework (\"do my 353 prelab\", \"finish the lab "
      "report\", \"solve assignment three\"), writing a report, essay or document, coding "
      "something, working on files. Also when the owner reports a problem with Benji itself that \
your tools can't explain or fix (\"why did you send me that 10 times\", \"the lights command \
isn't working\", \"you keep mishearing me\"): the local task looks into Benji's code and logs \
on this computer and fixes it (put what you can already see, such as the repeated messages, \
in the request; \"this conversation\" or \"what we just talked about\" means only the last few \
minutes, so leave out problems from earlier on and anything you aren't sure happened: the \
conversation just before is added to the request word for word). Not for anything you can \
answer or do yourself with your "
      "other tools (what's due, the calendar, a quick explanation or sum, an email draft, a "
      "note, a todo, a timer), not when they ask for a project or are telling you how to start "
      "one you're setting up (start_project), and not for work on the project that's open "
      "(project_message). If the owner's own words ask for it to be a local task (\"do "
      "this as a local task\", \"make a local task for...\"), or they've just said yes to "
      "your own question about doing it as one, set asked_for: it starts straight away, "
      "without asking again. Don't ask in your own words first: call this, which asks. Call it "
      "straight away, saying nothing before it (never that you can't do the job or need to "
      "pass it on: this does it). After calling it, reply with exactly what it tells you "
      "to say.",
      request={"type": "string", "description": "The job in the owner's words (fix obvious "
               "mishearings), with any details from this conversation it will need"},
      name={"type": "string", "description": "Two to four words to call it by, e.g. "
            "'353 prelab'"},
      asked_for={"type": "boolean", "description": "true only if the owner said themselves "
                 "that this should be a local task: then it starts without asking"})
def offer_local_task(request, name, asked_for=False):
    channel = asker.get()
    if channel not in ("voice", "discord"):
        return ("Local tasks start only when the owner asks for one directly. Tell them to say "
                "\"local task: \" and the job, or to use /local in Discord.")
    images = local_task.images(channel)  # sent with the message being answered (Discord)
    request = _with_conversation(request, channel)
    if asked_for:
        try:
            started = local_task.start(local_task.with_images(request, images), name, channel)
        except Exception as e:  # noqa: BLE001: said to the owner
            return f"It couldn't be started ({e}). Tell the owner so, briefly."
        said = local_task.described(started, spoken=channel == "voice")
        return f"It has started. Reply with exactly this and nothing else: {said}"
    local_task.offer(channel, request, name, images)
    return (f"Reply with exactly \"{local_task.QUESTION}\" and nothing else. Their yes or no "
            "is handled without you.")


@tool("How the owner's local tasks are going: the recent ones (or the one asked about), each "
      "with whether its window is still working on it or it has finished (its window closes "
      "by itself when done), and its last message, which for a finished task is its summary of "
      "what it did and where the files are. Use it whenever the owner asks about a local task "
      "(\"lab 6 update\", \"is the prelab done?\"); never guess.",
      which={"type": "string", "description": "Words from the task's name or request (\"lab 6\", "
             "\"353 prelab\"), or empty for the recent ones"})
def local_task_status(which):
    entries = [e for e in [local_task.find(which)] if e] if which.strip() else local_task.recent(5)
    if not entries:
        return (f"No local task matches {which!r}." if which.strip() else "No local tasks yet.")
    out = []
    for entry in entries:
        state = _state(entry)
        last = local_task.last_message(entry, limit=1200 if which.strip() else 400)
        out.append(f"- {entry.get('name')} (started {entry.get('time', '?')[:16].replace('T', ' ')}, "
                   f"from {entry.get('source') or '?'}): {state}."
                   + (f"\n  Last message: {last}" if last else "\n  No messages yet."))
    return "\n".join(out)


def _state(entry):
    """How a task's window is doing, from its presence record (benji.tools.windows)."""
    window = next((w for w in windows.windows() if w.get("session") == entry["session_id"]), None)
    if window is None:
        return ("still open (window running)" if local_task.is_running(entry["session_id"])
                else "finished (window closed)")
    if window.get("waiting"):
        return "waiting for an answer in its window"
    if window.get("busy"):
        return "still working (window open)"
    if window.get("failed"):
        return "stopped on an error (window left open; reopen or carry on in it)"
    return "done (window still open, closing by itself)"


@tool("Open a local task's conversation in a window on hyde again, so the owner can look at "
      "it or carry on with it (finished tasks close their windows by themselves). Only when "
      "the owner asks to reopen it on hyde. To pull it up or open it anywhere else (\"pull "
      "it up\", \"open it on my laptop\", \"on my computer\"), use open_on_computer.",
      which={"type": "string", "description": "Words from the task's name or request, or empty "
             "for the most recent task"})
def reopen_local_task(which):
    entry = local_task.find(which)
    if entry is None:
        return f"No local task matches {which!r}."
    if local_task.is_running(entry["session_id"]):
        return f"\"{entry.get('name')}\" is still open in its window on hyde."
    try:
        opened = local_task.reopen(entry)
    except RuntimeError as e:
        return f"Couldn't reopen \"{entry.get('name')}\": {e}."
    if opened["where"] == "tmux":
        attach = " ".join(local_task.attach_command(opened["tmux"], opened.get("socket")))
        return f"Reopened \"{opened['name']}\" in tmux (no desktop): `{attach}`."
    return f"Reopened \"{opened['name']}\" in a window on hyde."


@tool("Stop a local task that's still running: closes its window, so it stops working on it. "
      "Its conversation is kept, so reopen_local_task can carry on with it later. Only when "
      "the owner asks to stop, cancel, kill or close a local task (\"stop the local task\", "
      "\"cancel the lab 6 task\").",
      which={"type": "string", "description": "Words from the task's name or request, or empty "
             "for the most recent task"})
def stop_local_task(which):
    if asker.get() not in ("voice", "discord"):
        return "Only the owner can stop a local task, by voice or in Discord."
    entry = local_task.find(which)
    if entry is None:
        return f"No local task matches {which!r}."
    if not local_task.stop(entry):
        return f"\"{entry.get('name')}\" isn't running (its window is already closed)."
    return f"Stopped \"{entry.get('name')}\" and closed its window."


OWNER = ("voice", "discord", "terminal")  # the owner's own words, not another Claude's


@tool("Pass what the owner says on to one of their local tasks, as a message from them for it "
      "to act on: \"tell it to commit and push\", \"tell the lab task to use the second data "
      "set\", or a reply meant for the task right after you've told them a task is done or "
      "waiting on them (you: \"It's done and waiting for you to commit and push\"; they: "
      "\"commit and push\"). If its window is open it gets it straight away (after anything "
      "it's in the middle of); if it has finished and closed, its conversation is reopened on "
      "hyde, working on the message by itself. Never say you can't commit, push or do the work: "
      "the task does it. Only for what the owner asks to pass on.",
      which={"type": "string", "description": "Words from the task's name or request, or empty "
             "for the most recent task"},
      message={"type": "string", "description": "What to tell it: the owner's own words (fix "
               "obvious mishearings), e.g. \"commit and push\""})
def message_local_task(which, message):
    channel = asker.get()
    if channel not in OWNER:
        return "Only the owner can send a local task a message, by voice, in Discord or the terminal."
    if not message.strip():
        return "There's nothing to pass on."
    entry = local_task.find(which)
    if entry is None:
        return f"No local task matches {which!r}."
    name = entry.get("name")
    try:
        how, opened = local_task.message(entry, message, channel)
    except RuntimeError as e:
        return f"\"{name}\" had finished, and its conversation couldn't be reopened: {e}."
    if how == "inbox":
        return f"Passed it on to \"{name}\": its window has it and gets on with it."
    if how == "typed":
        return f"Passed it on to \"{name}\" (typed into its window), which gets on with it."
    if how == "busy":
        return (f"\"{name}\" is mid-turn in an older window that can't take messages: it can be "
                "told once it's done, or the owner can type it in the window.")
    where = "a window on hyde" if opened["where"] == "window" else f"tmux session {opened['tmux']}"
    return (f"\"{name}\" had finished, so its conversation was reopened in {where} with the "
            "message, and it's working on it by itself.")
