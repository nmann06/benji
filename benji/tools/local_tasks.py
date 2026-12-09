"""The local task offer (see benji.local_task): Claude decides a request is real work and
asks "Local task, sir?"; the owner's yes is heard by the voice loop or the Discord bot, not by
Claude, and they start it."""

from benji import local_task
from benji.tools import asker, tool, windows


@tool("Offer to do a piece of work as a local task: a Claude Code session in a window on this "
      "computer that works on it by itself for as long as it takes and saves the result to "
      "OneDrive (class work) or Google Drive. Use it when the owner asks you to actually do a "
      "job rather than tell them something: homework (\"do my 353 prelab\", \"finish the lab "
      "report\", \"solve assignment three\"), writing a report, essay or document, coding "
      "something, working on files. Also when the owner reports a problem with Benji itself that \
your tools can't explain or fix (\"why did you send me that 10 times\", \"the lights command \
isn't working\", \"you keep mishearing me\"): the local task looks into Benji's code and logs \
on this computer and fixes it (put what you can already see, such as the repeated messages, \
in the request). Not for anything you can answer or do yourself with your "
      "other tools (what's due, the calendar, a quick explanation or sum, an email draft, a "
      "note, a todo, a timer), not when they ask for a project or are telling you how to start "
      "one you're setting up (start_project), and not for work on the project that's open "
      "(project_message). If the owner's own words ask for it to be a local task (\"do "
      "this as a local task\", \"make a local task for...\"), or they've just said yes to "
      "your own question about doing it as one, set asked_for: it starts straight away, "
      "without asking again. Don't ask in your own words first: call this, which asks. After calling it, reply with exactly what it tells you "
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
      "the owner asks to reopen, open or go back to a local task.",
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
        return (f"Reopened \"{opened['name']}\" in tmux (no desktop): "
                f"`tmux attach -t {opened['tmux']}`.")
    return f"Reopened \"{opened['name']}\" in a window on hyde."
