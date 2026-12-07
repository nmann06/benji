"""Auto todos: cards on the owner's "Jarvis todo" Trello list whose title starts with /auto are
jobs Benji does by itself overnight, as Claude Code runs on the owner's Claude plan.

- When: only within AUTO_TODO_WINDOW (0:00-5:00 local time), and only on a night the owner
  has said goodnight to Benji: the goodnight routine ran (not one held back for homework due
  tonight) in the LOOKBACK (12) hours before the window opened, or since. It's remembered in
  data/goodnight.json, so the nightly restart doesn't forget it.
- Usage: before each job, and every USAGE_EVERY while it runs, the plan's weekly usage
  (benji.plan_usage) must be under 100 - AUTO_TODO_DAILY_RESERVE (12) x the days left until the
  weekly reset. Days left are counted to the minute, not in whole days: 3 days left -> 64%,
  3.5 -> 58%. At or past it, a job running is stopped and nothing more starts that night.
- How: one at a time, top of the list first. Each is `claude -p` in the home folder, in auto
  permission mode with nobody to answer (anything that would ask is refused), given the card's
  title (without /auto) and description. It's told local tasks' standing instructions
  (benji.local_task) and AUTO_RULES: nothing outward-facing (no sending, pushing, committing or
  buying: drafts only), nothing that wakes the owner, and Benji left running; the worst of
  those tools are refused outright too (DENIED). Each job gets AUTO_TODO_MINUTES (90), or until
  END_MARGIN before the window closes if that's sooner, then it's stopped. Its session is
  kept: `benji -r <id>` from the home folder reopens it.
- Results: posted in #benji when a job starts, every PROGRESS_EVERY while it works, and when
  it ends, and commented on the card. Done: the card moves to Done. Otherwise it stays, with a
  comment saying why. A card is tried once a night. One that was stopped (usage, time, a
  failure, a restart) is tried again on later nights, MAX_TRIES times in all; one the job
  said it couldn't do, or didn't say, isn't tried again until its title or description
  changes. Kept in data/auto-todos.json.

proactive's loop calls check() every EVERY seconds; the jobs run in a thread of their own.
A job's `claude -p` is a process in Benji's service, so the nightly restart
(deploy/nightly_reboot.py) waits for it to finish.

    python -m benji.auto_todo      what it would do now, and why (starts nothing)
"""

import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta
from datetime import time as clock_time

from benji import config, extras, local_task, notify, plan_usage, prewarm
from benji.tools import trello
from benji.tools.clock import TZ

log = logging.getLogger(__name__)

STATE_FILE = config.ROOT / "data" / "auto-todos.json"
GOODNIGHT_FILE = config.ROOT / "data" / "goodnight.json"
EVERY = 300  # seconds between proactive's looks
USAGE_EVERY = 300  # seconds between usage checks while a job runs
PROGRESS_EVERY = 1800  # seconds between "still working" posts
LOOKBACK = timedelta(hours=12)  # a goodnight this long before the window opens counts for it
END_MARGIN = timedelta(minutes=5)  # each job is stopped this long before the window closes
MIN_JOB = timedelta(minutes=15)  # with less time than this left, no more jobs start
MAX_TRIES = 3
USAGE_TRIES = 3  # reads of the usage before giving up on the night
LIST_FALLBACKS = ("Benji todo", "Jarvis todo")  # if AUTO_TODO_LIST isn't on the board
AUTO = re.compile(r"^\s*/auto\b[\s:,.\-]*", re.I)
VERDICT = re.compile(r"^[\s*_`]*AUTO-TODO:\s*(DONE|NOT DONE)\b[\s:.\-]*(.*?)[\s*_`]*$", re.I | re.M)

# Refused outright, on top of what AUTO_RULES says: asking (nobody's there), git that leaves
# the machine or that the owner does themselves, stopping Benji or the machine, and Benji's
# own tools that send, speak, or wake the owner, the extras' among them (through any name its
# server goes by).
_LOUD = ["tell_owner", "ask_benji", "lights", "spotify_play", "spotify_control",
         "speaker_volume", "set_timer", "do_not_disturb", "start_project", "project_message",
         "resume_project", "trello_move_card", "trello_finish_card"]
DENIED = (["AskUserQuestion", "Bash(git push)", "Bash(git push *)", "Bash(git commit *)",
           "Bash(systemctl --user restart *)", "Bash(systemctl --user stop *)", "Bash(sudo *)",
           "Bash(reboot *)", "Bash(shutdown *)", "Bash(tmux kill-server *)",
           "Bash(tmux kill-session *)", "mcp__claude_ai_Google_Drive__share_file"]
          + [f"{server}{name}" for server in ("mcp__claude_ai_Jarvis__", "mcp__benji__")
             for name in _LOUD + extras.loud_tools()])

AUTO_RULES = """This is an auto todo: a card the owner put on their Trello list "{list}" marked \
/auto, which Benji runs by itself at night while the owner is asleep. The first message is \
the card. Nobody will read anything until morning. The local task instructions below apply \
too, with these on top:

- Nothing outward-facing. Don't send emails, texts or messages, and don't post anywhere; \
don't push, commit or open pull requests (leave changes in the working tree: the owner \
reviews and commits them); don't buy, book, sign up, share files or accept anything; don't \
change accounts, passwords or keys. Where the job needs one of those, prepare it as a draft \
(an email draft, a message written out in your summary, a diff) and stop there.
- Don't wake the owner: nothing spoken aloud, and no lights, music, volume, alarms or timers.
- Leave Benji and this computer running: don't restart, stop or reload Benji or any service, \
don't reboot, and don't kill processes or tmux sessions you didn't start. Changes to Benji's \
code take effect when the owner restarts it; say so in your summary. Run the tests for code \
you change.
- Don't move, finish or edit this Trello card: Benji does that from your answer.
- You will be stopped at {until} (about {minutes} minutes from now). If the job is too big \
for that, do a solid, self-contained part of it and say what's left.
- End your final message with a line of its own, either exactly
AUTO-TODO: DONE
when the card can go to Done, or
AUTO-TODO: NOT DONE: <one-line reason>
when it should stay on the list for the owner."""

_lock = threading.Lock()
_worker = None


# --- when ----------------------------------------------------------------------------------

def window(text):
    """AUTO_TODO_WINDOW, "0:00-5:00" (24-hour, local time) -> (start, end) as times; raises
    ValueError. It may run past midnight ("23:00-5:00")."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d\d)\s*-\s*(\d{1,2}):(\d\d)\s*", text or "")
    if not m or int(m[1]) > 23 or int(m[3]) > 23 or int(m[2]) > 59 or int(m[4]) > 59:
        raise ValueError(f"{text!r} isn't a window like 0:00-5:00")
    start, end = clock_time(int(m[1]), int(m[2])), clock_time(int(m[3]), int(m[4]))
    if start == end:
        raise ValueError(f"{text!r} starts and ends at the same time")
    return start, end


def window_start(now, start, end):
    """When the window now is in opened (an aware datetime), or None if now is outside it."""
    t = now.astimezone(TZ).time().replace(tzinfo=None)
    today = now.astimezone(TZ).date()
    if start < end:
        opened = today if start <= t < end else None
    else:  # past midnight
        opened = today if t >= start else today - timedelta(days=1) if t < end else None
    return None if opened is None else datetime.combine(opened, start, TZ)


def window_end(opened, start, end):
    """When the window that opened at opened closes."""
    return datetime.combine(opened.date() + timedelta(days=1 if end <= start else 0), end, TZ)


def goodnight_said(now=None):
    """The goodnight routine ran (benji.routines.goodnight): remember when. Never raises."""
    now = now or datetime.now(TZ)
    try:
        GOODNIGHT_FILE.parent.mkdir(exist_ok=True)
        GOODNIGHT_FILE.write_text(json.dumps({"at": now.isoformat(timespec="seconds")}))
    except OSError:
        log.exception("couldn't save when goodnight was said")


def last_goodnight():
    """When the goodnight routine last ran (aware datetime), or None."""
    try:
        return datetime.fromisoformat(json.loads(GOODNIGHT_FILE.read_text())["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def goodnight_counts(said, opened):
    """Whether a goodnight said at said (None: never) is for the night whose window opened at
    opened: said in the LOOKBACK hours before it opened, or since."""
    return said is not None and said >= opened - LOOKBACK


# --- usage ---------------------------------------------------------------------------------

def days_left(now, resets):
    """Days until the weekly reset, to the minute (fractional); 7 if it isn't known."""
    if resets is None:
        return 7.0
    return max(0.0, (resets - now).total_seconds() / 86400)


def usage_cap(now, resets, per_day):
    """The most of the week auto todos may take it to: 100 - per_day x days left, in %."""
    return max(0.0, 100 - per_day * days_left(now, resets))


def over_cap(usage, now, per_day=None):
    """(over, weekly %, cap %) for a plan_usage.read() reading."""
    per_day = config.AUTO_TODO_DAILY_RESERVE if per_day is None else per_day
    weekly = usage["weekly"]
    cap = usage_cap(now, weekly["resets"], per_day)
    return weekly["percent"] >= cap, weekly["percent"], cap


def _read_usage():
    """plan_usage.read(), tried USAGE_TRIES times a minute apart; raises RuntimeError."""
    for attempt in range(USAGE_TRIES):
        try:
            return plan_usage.read()
        except RuntimeError as e:
            log.warning("auto todos: no usage reading (%s)", e)
            if attempt == USAGE_TRIES - 1:
                raise
            time.sleep(60)


# --- cards ---------------------------------------------------------------------------------

def task_of(title):
    """The job in an /auto card's title, without the /auto ("" if that's all it says), or
    None if the card isn't one."""
    m = AUTO.match(title or "")
    return title[m.end():].strip() if m else None


def card_key(card):
    """Changes when the card's title or description does."""
    return hashlib.sha1(f"{card['name']}\n{card.get('desc') or ''}".encode()).hexdigest()[:12]


def eligible(cards, saved, night):
    """The /auto cards to do tonight (night: the date the window opened, ISO), in list order:
    not tried yet tonight, not done, not given up on, and tried fewer than MAX_TRIES times,
    unless the card has changed since."""
    out = []
    for card in cards:
        task = task_of(card["name"])
        if task is None or not (task or (card.get("desc") or "").strip()):
            continue
        before = saved.get(card["id"])
        if before and before.get("key") == card_key(card) and (
                before.get("night") == night or before.get("state") in ("done", "gave up")
                or before.get("tries", 0) >= MAX_TRIES):
            continue
        out.append(card)
    return out


def verdict(text):
    """The job's last word on itself: ("done", ""), ("not done", reason), or (None, "") if it
    didn't say."""
    found = VERDICT.findall(text or "")
    if not found:
        return None, ""
    word, reason = found[-1]
    return ("done", "") if word.upper() == "DONE" else ("not done", reason.strip())


def summary(text):
    """The job's final message without its AUTO-TODO line."""
    return VERDICT.sub("", text or "").strip()


def list_name():
    """The list auto todos are on: AUTO_TODO_LIST, else one of LIST_FALLBACKS."""
    names = [l["name"] for l in trello._board("")["lists"]]
    for want in (config.AUTO_TODO_LIST, *LIST_FALLBACKS):
        if any(n.strip().lower() == want.strip().lower() for n in names):
            return want
    raise ValueError(f"No list called {config.AUTO_TODO_LIST!r} on the Trello board")


def _load():
    try:
        data = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        data = {}
    data.setdefault("cards", {})  # card id -> {"key", "title", "night", "tries", "state", "session_id"}
    data.setdefault("stopped", {})  # {"night", "why"}: nothing more that night
    return data


def _save(data):
    STATE_FILE.parent.mkdir(exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(STATE_FILE)


# --- running a job -------------------------------------------------------------------------

def instructions(until, minutes, list_title):
    return (AUTO_RULES.format(list=list_title, until=f"{until:%-I:%M %p}", minutes=minutes)
            + "\n\n" + local_task.instructions())


def prompt(card, list_title):
    task, desc = task_of(card["name"]), (card.get("desc") or "").strip()
    text = f"Auto todo, from the owner's Trello list \"{list_title}\":\n\n{task or '(see below)'}"
    return text + (f"\n\nThe card's description:\n{desc}" if desc else "")


def command(session_id, name, rules):
    """`claude -p` for one job; the prompt goes in on stdin."""
    return [plan_usage._claude(), "-p", "--output-format", "stream-json", "--verbose",
            "--session-id", session_id, "--name", f"Auto todo: {name}",
            "--permission-mode", "auto", "--permission-prompts", "none",
            "--append-system-prompt", rules, "--disallowedTools", *DENIED]


def _stop(proc):
    """Stop a job's Claude Code and whatever it started (its own process group)."""
    for sig, wait in ((signal.SIGTERM, 15), (signal.SIGKILL, 5)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _watch(proc, title, deadline, stopped, done):
    """While a job runs: stop it at its deadline, or when the weekly usage reaches the cap;
    say every PROGRESS_EVERY that it's still going."""
    started = next_usage = next_progress = time.monotonic()
    next_usage += USAGE_EVERY
    next_progress += PROGRESS_EVERY
    while not done.wait(20):
        now = datetime.now(TZ)
        if now >= deadline:
            stopped["why"] = "time"
            _stop(proc)
            return
        if time.monotonic() < next_usage:
            continue
        next_usage = time.monotonic() + USAGE_EVERY
        try:
            over, weekly, cap = over_cap(plan_usage.read(), now)
        except RuntimeError as e:
            log.warning("auto todo %r: no usage reading (%s)", title, e)
            continue
        if over:
            stopped.update(why="usage", weekly=weekly, cap=cap)
            _stop(proc)
            return
        if time.monotonic() >= next_progress:
            next_progress = time.monotonic() + PROGRESS_EVERY
            notify.post(f"⏳ Auto todo still going: **{title}**, "
                        f"{(time.monotonic() - started) / 60:.0f} minutes in (weekly usage "
                        f"{weekly:.0f}%, tonight's cap {cap:.0f}%).")


def run(card, deadline, session_id, list_title):
    """One job, blocking until it ends. Returns {"how": "finished", "usage", "time" or
    "failed", "text": its final message, "error", and "weekly"/"cap" when usage stopped it}."""
    task = task_of(card["name"]) or card.get("desc") or "task"
    minutes = max(1, round((deadline - datetime.now(TZ)).total_seconds() / 60))
    argv = command(session_id, local_task.short_name(task),
                   instructions(deadline, minutes, list_title))
    proc = subprocess.Popen(argv, cwd=local_task.FOLDER, env=prewarm.child_env(os.environ),
                            text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    stopped, done = {}, threading.Event()
    threading.Thread(target=_watch, args=(proc, task, deadline, stopped, done),
                     name="auto-todo-watch", daemon=True).start()
    text = error = ""
    try:
        proc.stdin.write(prompt(card, list_title))
        proc.stdin.close()
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                log.warning("auto todo %r: %s", task, line.rstrip())
                continue
            if event.get("type") == "assistant":
                said = "".join(b.get("text", "") for b in event["message"]["content"]
                               if b.get("type") == "text").strip()
                text = said or text
            elif event.get("type") == "result":
                log.info("auto todo %r: %d turns, %.0fs, ~$%.2f at API prices", task,
                         event.get("num_turns", 0), event.get("duration_ms", 0) / 1000,
                         event.get("total_cost_usd") or 0)
                if event.get("is_error"):
                    error = str(event.get("result") or event.get("subtype") or "it failed")
                elif event.get("result"):
                    text = event["result"]
    except OSError as e:
        error = str(e)
    finally:
        done.set()
        code = proc.wait()
    if stopped.get("why"):
        return {**stopped, "how": stopped["why"], "text": text, "error": ""}
    if code and not error:
        error = f"Claude Code exited with code {code}"
    return {"how": "failed" if error else "finished", "text": text, "error": error}


# --- the night -----------------------------------------------------------------------------

def _clip(text, limit):
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + " …"


def _comment(card, text):
    try:
        trello.comment(card["id"], text)
    except Exception as e:
        log.exception("auto todo: couldn't comment on %r", card["name"])
        notify.post(f"⚠️ Couldn't comment on the Trello card {card['name']!r}: {e}")


def _stop_night(night, why):
    data = _load()
    data["stopped"] = {"night": night, "why": why}
    _save(data)
    log.info("auto todos: no more tonight: %s", why)
    notify.post(f"🌙 No more auto todos tonight: {why}.")


def _settle(night):
    """A job left "running" by a Benji that stopped partway: say so on its card."""
    data = _load()
    for card_id, entry in data["cards"].items():
        if entry.get("state") != "running":
            continue
        entry["state"] = "stopped"
        _comment({"id": card_id, "name": entry.get("title", "?")},
                 "🌙 Benji's overnight run of this was cut short when Benji restarted. What it "
                 f"did is in session {entry.get('session_id')} (`benji -r {entry.get('session_id')}` "
                 "from the home folder)." + _again(entry))
    _save(data)


def _again(entry):
    if entry.get("tries", 0) >= MAX_TRIES:
        return (f" That was try {entry['tries']} of {MAX_TRIES}: it won't be tried again unless "
                "the card changes.")
    return " It'll be tried again another night."


def do(card, deadline, weekly, cap, night, list_title):
    """Run one card's job and deal with how it went. Returns run()'s result."""
    task = task_of(card["name"]) or _clip(card.get("desc", ""), 80)
    data = _load()
    before = data["cards"].get(card["id"]) or {}
    tries = before.get("tries", 0) + 1 if before.get("key") == card_key(card) else 1
    session_id = str(uuid.uuid4())
    entry = {"key": card_key(card), "title": card["name"], "night": night, "tries": tries,
             "state": "running", "session_id": session_id}
    data["cards"][card["id"]] = entry
    _save(data)
    notify.post(f"🌙 Auto todo: starting **{task}** (weekly usage {weekly:.0f}%, tonight's cap "
                f"{cap:.0f}%; it stops by {deadline:%-I:%M %p} at the latest).")
    try:
        result = run(card, deadline, session_id, list_title)
    except Exception as e:
        log.exception("auto todo %r failed", task)
        result = {"how": "failed", "text": "", "error": str(e)}
    reopen = f"Session: `benji -r {session_id}` from the home folder."
    said = summary(result["text"])
    how = result["how"]
    if how == "finished":
        word, reason = verdict(result["text"])
        if word == "done":
            entry["state"] = "done"
            _comment(card, f"✅ Done by Benji overnight (auto todo).\n\n{said}\n\n{reopen}")
            try:
                trello.move_to_done("", card["id"])
                moved = "moved to Done"
            except Exception as e:
                log.exception("auto todo: couldn't move %r to Done", card["name"])
                moved = f"couldn't move it to Done ({e})"
            notify.post(f"✅ Auto todo done ({moved}): **{task}**\n{_clip(said, 1400)}\n{reopen}")
        else:
            entry["state"] = "gave up"
            why = reason or "it finished without saying whether the job is done"
            _comment(card, f"🌙 Benji worked on this overnight but it isn't done: {why}. It won't "
                     f"be tried again unless the card changes.\n\n{said}\n\n{reopen}")
            notify.post(f"⚠️ Auto todo not done: **{task}**: {why}.\n{_clip(said, 1200)}\n{reopen}")
    else:
        entry["state"] = "stopped"
        why = {"usage": f"the plan's weekly usage reached {result.get('weekly', 0):.0f}% "
                        f"(tonight's cap was {result.get('cap', 0):.0f}%)",
               "time": f"it ran out of time ({deadline:%-I:%M %p})",
               }.get(how, f"Claude Code failed: {_clip(result.get('error') or '', 300)}")
        _comment(card, f"🌙 Benji's overnight run of this stopped partway: {why}."
                 + _again(entry) + (f"\n\nWhere it got to:\n{said}" if said else "")
                 + f"\n\n{reopen}")
        notify.post(f"⚠️ Auto todo stopped: **{task}**: {why}.{_again(entry)}\n{reopen}")
    data = _load()
    data["cards"][card["id"]] = entry
    _save(data)
    return result


def night(opened, closes):
    """Do tonight's auto todos one at a time, until none are left, the usage cap is reached or
    the window is about to close."""
    tag = opened.date().isoformat()
    _settle(tag)
    while True:
        now = datetime.now(TZ)
        if closes - END_MARGIN - now < MIN_JOB:
            return
        title = list_name()
        cards = eligible(trello.list_cards("", title), _load()["cards"], tag)
        if not cards:
            return
        try:
            usage = _read_usage()
        except RuntimeError as e:
            _stop_night(tag, f"I couldn't read the plan's weekly usage ({e})")
            return
        now = datetime.now(TZ)
        over, weekly, cap = over_cap(usage, now)
        if over:
            _stop_night(tag, f"the plan's weekly usage is {weekly:.0f}%, at or past tonight's "
                             f"cap of {cap:.0f}% ({days_left(now, usage['weekly']['resets']):.1f} "
                             f"days to the reset). {len(cards)} left on the list")
            return
        deadline = min(now + timedelta(minutes=config.AUTO_TODO_MINUTES), closes - END_MARGIN)
        if do(cards[0], deadline, weekly, cap, tag, title)["how"] == "usage":
            _stop_night(tag, "the weekly usage cap was reached")
            return


def _tonight(now):
    """(opened, closes) of the window now is in, if it's a night auto todos may run; else
    (None, why not)."""
    if not config.AUTO_TODOS:
        return None, "auto todos are off (AUTO_TODOS)"
    start, end = window(config.AUTO_TODO_WINDOW)
    opened = window_start(now, start, end)
    if opened is None:
        return None, f"it's outside the window ({config.AUTO_TODO_WINDOW})"
    said = last_goodnight()
    if not goodnight_counts(said, opened):
        return None, ("there's been no goodnight for tonight (last: "
                      + (f"{said:%a %b %d %-I:%M %p})" if said else "never)"))
    stopped = _load()["stopped"]
    if stopped.get("night") == opened.date().isoformat():
        return None, f"stopped for tonight: {stopped.get('why')}"
    return (opened, window_end(opened, start, end)), ""


def busy():
    return _worker is not None and _worker.is_alive()


def check(state=None, now=None):
    """proactive's loop: start tonight's auto todos if it's time and they aren't going."""
    global _worker
    tonight, _ = _tonight(now or datetime.now(TZ))
    if tonight is None:
        return
    with _lock:
        if busy():
            return
        _worker = threading.Thread(target=_night_safely, args=tonight, name="auto-todos",
                                   daemon=True)
        _worker.start()


def _night_safely(opened, closes):
    """night(), saying in #benji (once a night) if it fails; check() tries again later."""
    try:
        night(opened, closes)
    except Exception as e:
        log.exception("auto todos failed")
        data = _load()
        if data.get("warned") != opened.date().isoformat():
            data["warned"] = opened.date().isoformat()
            _save(data)
            notify.post(f"⚠️ Auto todos ran into a problem (I'll keep trying tonight): {e}")


if __name__ == "__main__":
    now = datetime.now(TZ)
    tonight, why = _tonight(now)
    print(f"Now: {now:%a %b %d %-I:%M %p}. " + (f"It's a night for auto todos, until "
          f"{tonight[1]:%-I:%M %p}." if tonight else f"Not now: {why}."))
    title = list_name()
    cards = trello.list_cards("", title)
    night_tag = (tonight[0] if tonight else now).date().isoformat()
    todo = eligible(cards, _load()["cards"], night_tag)
    print(f"/auto cards on {title!r}: " + (", ".join(c["name"] for c in cards
                                                    if task_of(c["name"]) is not None) or "none"))
    print("To do: " + (", ".join(c["name"] for c in todo) or "nothing"))
    usage = plan_usage.read()
    over, weekly, cap = over_cap(usage, now)
    print(f"Weekly usage {weekly:g}%, {days_left(now, usage['weekly']['resets']):.2f} days to the "
          f"reset: cap {cap:.1f}% -> " + ("over it, nothing would start." if over else "under it."))
