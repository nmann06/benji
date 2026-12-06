# How Benji works

Ten flowcharts, from the whole system down to the parts. Each box names the file that does it
where that helps. Viewable on GitHub (it draws Mermaid) or in the Panel at `/how-benji-works.html`.

1. [The whole system](#1-the-whole-system)
2. [A voice turn](#2-a-voice-turn)
3. [The brain and its tools](#3-the-brain-and-its-tools)
4. [Other ways in: Discord, Claude apps, Claude Code alerts](#4-other-ways-in-discord-claude-apps-claude-code-alerts)
5. [Speaking or posting: notify](#5-speaking-or-posting-notify)
6. [The proactive loop](#6-the-proactive-loop)
7. [A day: alarm, good morning, goodnight](#7-a-day-alarm-good-morning-goodnight)
8. [Bigger jobs: project mode and local tasks](#8-bigger-jobs-project-mode-and-local-tasks)
9. [Making Benji better: Panel, learning mode, wake words](#9-making-benji-better-panel-learning-mode-wake-words)
10. [The Benji window](#10-the-benji-window)

## 1. The whole system

Everything Benji does runs on hyde. One process (`benji.service`) holds the voice loop, the
Discord bot, the MCP server and the background checks; they all share one brain and one set of
tools.

```mermaid
flowchart TB
  subgraph YOU["You"]
    direction LR
    mic["Your voice<br/>(Brio webcam mic)"]
    dc["Discord<br/>DMs and the benji channel"]
    apps["Claude apps<br/>claude.ai, phone, Claude Code"]
    browser["Panel in a browser<br/>(over Tailscale)"]
    term["benji command<br/>(hyde, or Windows over ssh)"]
  end

  subgraph HYDE["hyde"]
    subgraph MAIN["benji.service: one Python process (main.py)"]
      voice["Voice loop<br/>voice.py"]
      bot["Discord bot<br/>discord_bot.py"]
      mcp["MCP server :8766<br/>mcp_server.py"]
      local["Local handlers, no AI<br/>alarms, eyesight, lights,<br/>DND, goodnight / morning"]
      brain["Brain<br/>llm.py"]
      tools["Tools<br/>benji/tools/"]
      pro["Proactive loop<br/>reminders, intake, briefing"]
      alerts["Alerts socket<br/>alerts.py"]
      notify["notify.py<br/>speak or post"]
    end
    panel["benji-panel.service<br/>web app :8767"]
    wrapper["Benji window<br/>~/benji-wrapper"]
    solo["soloist.service<br/>Spotify device 'Benji'"]
  end

  speaker["Speaker"]

  subgraph NET["Online"]
    direction LR
    api["Anthropic API<br/>(Haiku, pay per use)"]
    svc["Calendar, Gmail, Zoho, OnQ,<br/>Trello, Drive, OneDrive,<br/>Spotify, Kasa, weather"]
    plan["Claude Pro plan<br/>(Claude Code)"]
  end

  mic --> voice
  dc --> bot
  apps -- "Tailscale Funnel" --> mcp
  browser --> panel
  term --> wrapper

  voice --> local
  bot --> local
  voice --> brain
  bot --> brain
  mcp --> brain
  brain --> tools
  pro --> tools
  brain <--> api
  tools <--> svc

  wrapper <--> plan
  wrapper -- "Claude Code hooks" --> alerts
  local --> notify
  pro --> notify
  alerts --> notify
  notify -- "posts through" --> bot
  voice -- "speaks" --> speaker
  notify -- "speaks" --> speaker
  solo -- "music" --> speaker
  panel -. "status, settings, logs" .-> MAIN
```

## 2. A voice turn

From "Hey Benji" to the answer, and the five-second follow-up after it. About 1.4-1.8 s from you
going quiet to Benji's voice for a plain question, 2.5-3 s with a tool.

```mermaid
flowchart TD
  idle(["Listening to the mic in 80 ms blocks"]) --> wake{"Wake word?<br/>openWakeWord: hey_benji, benji, hey_jarvis<br/>(wakeword.py)"}
  wake -- no --> idle
  wake -- yes --> chime["Chime<br/>Spotify ducks to 20%<br/>Claude cache pre-warmed while you talk"]
  chime --> rec["Record what you say<br/>Silero VAD finds speech (audio.py)"]
  rec --> pause{"Pause: does it sound finished?<br/>ends in . ? or !"}
  pause -- yes --> short["End after 0.5 s quiet"]
  pause -- no --> long["End after 0.8 s quiet"]
  rec -. "0.24 s into any pause" .-> stt
  short --> stt["Whisper large-v3-turbo on the GPU<br/>plus transcript fixes (stt.py)"]
  long --> stt
  stt --> route{"Can it be answered<br/>without Claude?"}

  route -- "stop, cancel, never mind" --> quiet["Stop and say nothing"]
  route -- "problem report<br/>('false wake')" --> report["Save report with audio<br/>'Noted.'"]
  route -- "alarm, eyesight,<br/>lights, DND, time" --> localr["Local reply<br/>alarms.py, eyesight.py, kasa.py, dnd.py"]
  route -- "say that again" --> repeat["Replay last reply"]
  route -- "goodnight / good morning" --> routine["Routine<br/>routines.py (chart 7)"]
  route -- "yes to 'Local task, sir?'" --> lt["Local task (chart 8)"]
  route -- "end project" --> endp["Close the project"]
  route -- "anything else" --> brain["Brain: Claude with tools<br/>(chart 3)"]

  brain --> sent["Reply streamed sentence by sentence"]
  sent --> tts["Piper TTS, British voice<br/>Chinese words in a Mandarin voice (tts.py)"]
  localr --> tts
  repeat --> tts
  tts --> out["Speaker"]
  out -. "while speaking" .-> barge{"You say 'stop'?<br/>Vosk listens, echo-cancel<br/>keeps Benji's own voice out"}
  barge -- yes --> cut["Cut off"]
  out --> fu{"Speech in the<br/>5 s follow-up window?"}
  cut --> fu
  fu -- yes --> rec
  fu -- no --> done["Falling chime<br/>music back up<br/>latency logged (latency.py)"]
  done --> idle
```

## 3. The brain and its tools

Every channel (voice, Discord, Claude apps, the terminal) asks the same `Brain`. Claude decides
which tools to call; Benji runs them and hands back the results until Claude has its answer.

```mermaid
flowchart TD
  in["Your words + which channel<br/>(voice, Discord, MCP, terminal)"] --> build["Build the request (llm.py)"]
  sys["System prompt and tool list<br/>(cached, never change)"] --> build
  lessons["Lessons from learning mode<br/>data/lessons.json"] --> build
  hist["Conversation so far<br/>(up to HISTORY_CHARS)"] --> build
  now["Time and date"] --> build
  build --> race["Sent twice at once (CLAUDE_RACE)<br/>use whichever starts first"]
  race --> claude["Claude Haiku<br/>Anthropic API"]
  claude --> stop{"Does Claude<br/>want tools?"}
  stop -- "yes" --> run["Run the tools<br/>different services in parallel"]
  run --> reg

  subgraph reg["Tool registry: @tool functions in benji/tools/"]
    direction LR
    school["School<br/>OnQ, Smith Learning,<br/>syllabus scan"]
    cal["Plans<br/>iCloud calendar, Trello,<br/>timers, tests"]
    mail["Mail<br/>Gmail, Zoho<br/>(drafts only)"]
    files["Notes and files<br/>Drive notes, OneDrive,<br/>job sheet"]
    home["Home<br/>Kasa lights, Spotify,<br/>volume, weather, status"]
    self["Benji itself<br/>projects, local task,<br/>DND, habit tracker"]
    priv["private/ extras<br/>(gitignored)"]
  end

  reg --> results["Results back to Claude"]
  results --> claude
  stop -- "no: final text" --> post["Tidy up<br/>(pinyin removed when spoken)"]
  post --> reply["Reply to the channel it came from"]
  post --> log[("data/exchanges.jsonl<br/>for learning mode")]
```

## 4. Other ways in: Discord, Claude apps, Claude Code alerts

```mermaid
flowchart TD
  subgraph DISCORD["Discord"]
    msg["DM, @mention, reply,<br/>or the benji channel"] --> owner{"From the owner?"}
    owner -- no --> ignore["Ignored"]
    owner -- yes --> dlocal{"Alarm, eyesight,<br/>DND, routine, /local?"}
    dlocal -- yes --> dl["Local handler"]
    dlocal -- no --> db["Brain (chart 3)"]
    dl --> dreply["Reply in Discord"]
    db --> dreply
  end
```

```mermaid
flowchart TD
  subgraph MCP["Claude apps (claude.ai, phone, Claude Code)"]
    app["A Claude chat with the<br/>Benji connector on"] --> funnel["Tailscale Funnel<br/>https://hyde.../mcp/secret"]
    funnel --> server["mcp_server.py :8766"]
    server --> direct["Benji tools directly<br/>(free: no Benji Claude call)"]
    server --> ask["ask_benji<br/>Benji's own Claude answers"]
    server --> tell["tell_owner"]
    ask --> mb["Brain (chart 3)"]
    tell --> n1["notify (chart 5)"]
  end
```

```mermaid
flowchart TD
  subgraph CC["Claude Code sessions on hyde"]
    ev["Stop, permission prompt,<br/>question, plan"] --> hook["deploy/claude-hook.py"]
    hook --> sock["benji.sock (alerts.py)"]
    sock --> age{"Over 30 s since your<br/>last message there?"}
    age -- no --> skip["Not said<br/>(you're probably watching)"]
    age -- yes --> line["'I'm finished in benji.'<br/>or the window's own say line"]
    line --> n2["notify (chart 5)"]
  end
```

## 5. Speaking or posting: notify

Alerts Benji starts by itself (timers, Claude Code alerts, reminders, project updates) all go
through `notify.py`, which decides whether you hear them or read them.

```mermaid
flowchart TD
  a["An alert<br/>timer, reminder, 'I'm finished in ...',<br/>tell_owner, project update"] --> dnd{"Do not disturb on?<br/>data/dnd.json"}
  dnd -- yes --> post1["Posted in Discord with a muted bell"]
  dnd -- no --> where{"Where should it go?<br/>(set where it came from)"}
  where -- "Discord only<br/>(briefing text, intake, job drafts)" --> post2["Posted in Discord"]
  where -- "voice" --> busy{"In a conversation?"}
  busy -- yes --> waitc["Waits for it to end"] --> speak
  busy -- no --> speak["Spoken aloud"]
  where -- "voice is off" --> post3["Posted in Discord instead"]
  alarm["Alarms"] --> ring["Always ring, even in DND"]
```

## 6. The proactive loop

`proactive.py` runs once a minute after the Discord bot connects. Each check has its own
interval and remembers what it already sent in `data/proactive.json`, so nothing repeats.

```mermaid
flowchart TD
  start(["Every minute, once the Discord bot is connected"]) --> due{"Which checks<br/>are due?"}
  due --> m1["Every minute<br/>delayed projects, briefing time, power,<br/>OnQ last-minute alerts, habit tracker"]
  due --> m5["Every 5 min<br/>calendar reminders, Trello todos"]
  due --> m10["Every 10 min<br/>OnQ due work, email, job emails"]
  due --> m20["Every 20 min<br/>intake"]
  due --> h6["Every 6 h<br/>syllabus scan, Soloist expiry"]
  m1 --> new{"Anything new?<br/>(against data/proactive.json)"}
  m5 --> new
  m10 --> new
  m20 --> new
  h6 --> new
  new -- no --> start
  new -- "reminder or alert" --> r1["notify (chart 5)"]
  new -- "intake" --> r2["Claude reads new OnQ work, announcements,<br/>email and texts: adds Trello cards and<br/>calendar events, moves done cards to Done"]
  new -- "job email" --> r3["Claude writes a reply,<br/>saved in Zoho Drafts, never sent"]
  new -- "new course" --> r4["Claude reads the syllabus:<br/>graded work to Trello,<br/>tests to the Midterms calendar"]
  r2 --> post["Posted in Discord"]
  r3 --> post
  r4 --> post
```

## 7. A day: alarm, good morning, goodnight

Alarms never go through Claude: regexes catch them first, so an alarm can't be "set" by mistake.

```mermaid
flowchart TD
  set["'Set an alarm for 7:30'<br/>(voice or Discord)"] --> parse["alarms.py regexes<br/>(before Claude sees it)"]
  parse --> heads{"Less than 30 min before<br/>the day's first event?"}
  heads -- yes --> warn["Heads-up added to the reply"]
  heads -- no --> saved
  warn --> saved[("data/alarms.json")]
  saved --> prewarm["90 min before: tiny Claude Code<br/>prompt starts the 5-hour plan window<br/>(prewarm.py)"]
  saved --> brief["15 min before (or 7:45):<br/>briefing built, posted in Discord,<br/>spoken version kept"]
  prewarm --> ring
  brief --> ring["Alarm rings<br/>10% to full volume over 15 min"]
  ring --> listen{"You say stop, I'm up,<br/>or snooze? (no wake word:<br/>Vosk hears, Whisper confirms)"}
  listen -- snooze --> snooze["Rings again in 9 min"] --> ring
  listen -- "nothing for 15 min" --> missed["Posted in Discord:<br/>nobody turned it off"]
  listen -- stop --> gm

  gm["Good morning (routines.py)<br/>also: 'Hey Benji, good morning'"] --> gm1["DND off, lights on one by one"]
  gm1 --> gm2["Time, then the briefing: weather and<br/>what to wear, first class, labs,<br/>tests this week, work due, email"]

  night["'Hey Benji, goodnight'"] --> due{"OnQ work due before 4 am<br/>and not handed in?"}
  due -- yes --> nag["Only says so: lights stay on.<br/>Say goodnight again to turn in."]
  due -- no --> n1["Lights off"]
  n1 --> n2["Says when the alarm is<br/>(or tomorrow's first event if none)"]
  n2 --> n3["DND on until morning"]
```

## 8. Bigger jobs: project mode and local tasks

Both run Claude Code on the Pro plan, never the API.

```mermaid
flowchart TD
  subgraph PROJ["Project mode (project.py)"]
    np["'Benji, new project'"] --> name["'What are you working on?'<br/>OneDrive folder made"]
    name --> how["'How shall I start?'"]
    how --> run["claude -p in data/projects/name<br/>web + Benji tools over MCP,<br/>no shell, OneDrive add-only"]
    run --> say["Only lines in say tags are spoken:<br/>start, ~1/min updates, summary"]
    run --> thread["Everything in a Discord thread"]
    say --> open{"Project still open?"}
    open -- "question about the work" --> run
    open -- "anything else" --> benji["Benji answers itself"]
    open -- "'end project'" --> closed["Closed"]

    later["'Start a project at 3am: ...'"] --> sched[("data/scheduled-projects.json")]
    sched --> loop["Proactive loop starts it on time<br/>Discord only, works without asking"]
    loop --> news["Told at your next voice turn<br/>or at good morning"]
  end
```

```mermaid
flowchart TD
  subgraph LOCAL["Local task (local_task.py)"]
    ask["You ask for real work<br/>(homework, a report, code)"] --> offer["'Local task, sir?'"]
    offer -- yes --> win["Benji window opens on hyde's screen<br/>(tmux if nobody is logged in)"]
    direct["'Local task: ...' or /local"] --> win
    win --> auto["Auto mode, unattended:<br/>no questions, unanswered prompts refused"]
    auto --> fin["'The ... local task is finished.'<br/>through the Claude Code alerts"]
    win -. "type in it" .-> take["You take over"]
  end
```

## 9. Making Benji better: Panel, learning mode, wake words

The Panel (`benji-panel.service`, port 8767, token login) has pages for Home (status and a live
light), Setup (connect each service), Settings (`.env`), Improve (reports), Logs, Stats, Power and
Wake word. It hears from the voice process over an events socket.

Wake words:

```mermaid
flowchart LR
  rec["Wake word page:<br/>press Record, say the phrase"] --> clips[("data/wake-clips/phrase/")]
  clips --> retrain["Retrain button:<br/>~/benji-wakeword/retrain"]
  retrain --> models[("models/wakeword/*.onnx<br/>thresholds.json")]
  slider["Threshold slider"] --> models
  models -- "picked up within seconds,<br/>no restart" --> voice["Voice loop"]
```

Reports:

```mermaid
flowchart LR
  said["'Hey Benji, false wake'<br/>or a report button"] --> save["Report saved with the<br/>last 30 s of mic audio"]
  save --> improve["Improve page:<br/>listen, see a suggested change"]
  improve -- "you press Apply" --> env[(".env setting")]
  env --> restart["Restart benji to apply"]
```

Learning mode (`python -m benji.learn`):

```mermaid
flowchart LR
  ex[("data/exchanges.jsonl<br/>every reply")] --> fb["You type the reply you wanted<br/>or a note ('too long')"]
  fb --> lesson["Claude turns it into<br/>a one-line lesson"]
  lesson --> les[("data/lessons.json")]
  les --> brain["Brain's system prompt,<br/>from the next reply on"]
```

## 10. The Benji window

The `benji` command: real Claude Code (headless) with Benji's screen and persona on top.

```mermaid
flowchart TD
  cmd["benji (on hyde, or from Windows over ssh)"] --> tmux["Own tmux session over ssh<br/>(/tmux detaches, benji attach returns)"]
  tmux --> app["Textual app (benji_code/app.py)"]
  app <-- "stream-json both ways" --> cc["claude -p<br/>on the Pro login"]
  cc --> tools["Claude Code's own tools, MCP servers<br/>(Benji included), skills, hooks"]
  app --> draw["Draws replies, diffs, dialogs,<br/>plan usage in the footer"]

  app --> mgr{"/manager on?"}
  mgr -- yes --> coord["Coordinator"]
  coord --> t1["Worker thread"]
  coord --> t2["Worker thread"]
  coord --> t3["..."]
  t1 --> cc2["each its own claude -p"]

  app --> limits["/budget and /stop-at<br/>stop everything at a share<br/>of the 5-hour window"]
  cc --> hk["Hooks on finish / need you"] --> alerts["Benji says it aloud<br/>(chart 4)"]
  cc --> sayl["mcp__window__say<br/>picks the spoken line"] --> alerts

  reboot["nightly-reboot.timer<br/>3-5 am, only when idle"] --> saveWin["Saves open windows"]
  saveWin --> reopen["benji-reopen.service<br/>reopens them after boot"]
```
