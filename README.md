# Benji

A local "Hey Benji" voice assistant for this laptop. Speech recognition and the voice run on the
machine itself; only the text of what you say is sent to Claude.

| Part | What it uses |
|---|---|
| Speech-to-text | faster-whisper `large-v3-turbo` on the RTX 3060 (CUDA, float16) |
| Text-to-speech | Piper, `en_GB-alan-medium` voice; `zh_CN-chaowen-medium` for Chinese words |
| Brain | Claude via the `anthropic` SDK (`claude-haiku-5-5` by default) |
| Microphone | A USB webcam mic |

## Panel

The Benji Panel is the app for setting up and improving Benji: connect each service, change
settings, report problems with audio, and see logs and stats. It runs as the `benji-panel`
service. Install and setup: [docs/setup.md](docs/setup.md); how it works: docs/panel-api.md.

### Health

The panel's Health page shows whether everything Benji depends on is up: its services and
timers, its own background loop (Discord and voice included), every set-up service's Setup-page
test, Tailscale, disk space and the machine checks, plus other Tailscale devices for
information. Benji scans every 10 minutes (`benji/health.py`) and posts in #benji when something
has been down two scans in a row, and again when it's back. Benji can't report itself being
down, so the panel watches the Benji service, its background loop and its Discord bot every 10
minutes and posts "Benji is down" / "Benji is back" in #benji without the bot. Run a scan by
hand: `.venv/bin/python -m benji.health`.

## Wake words

"Hey Benji" and bare "Benji" wake it; bare "Benji" needs a higher score. "Hey Jarvis" still works
as a fallback (openWakeWord's `hey_jarvis` model, `WAKE_THRESHOLD`). The Benji phrases are custom
openWakeWord models in `models/wakeword/` (`hey_benji.onnx`, `benji.onnx`, with each phrase's
threshold in `thresholds.json`), all run on every 80 ms block. Benji looks at those files every
few seconds, so a retrained model or a new threshold applies without a restart. While a model
file is missing, Vosk stands in for that phrase (a bare "Benji" has to start what Vosk heard
after a pause, and Whisper has to hear it too).

The panel's **Wake word** page is where they're improved: pick a phrase (Hey Benji, Benji, or
Not the wake word for near-misses like "Benjamin" and normal talk), press Record and say it once;
it records from Benji's own mic (the voice process's), stops when you stop talking, trims the
clip and saves it to `data/wake-clips/<phrase>/`. Nothing said while recording wakes Benji.
Clips can be played back and deleted there, each phrase's threshold has a slider (written to
`thresholds.json`), and Retrain runs `~/benji-wakeword/retrain --phrase <phrase>` (one at a time),
streaming its output and showing its report. Aim for about 50 Hey Benji, 30 Benji and 30
not-wake clips, varying distance from the mic, loudness, tone and speed.

## Speed

From you going quiet to Benji's voice takes about 1.4-1.8 s for a plain question and 2.5-3 s
when Claude needs a tool (measured on this laptop). What keeps it there, in the order it happens:

- **A short pause when you're done.** A request that sounds finished (Whisper ends it with `.`,
  `?` or `!`, and not on a word like "to", "and" or "um", though a question may end on "like")
  ends after 0.5 s of quiet (`QUICK_SILENCE_SECONDS`); anything else waits 0.8 s
  (`SILENCE_SECONDS`).
- **Transcription during that pause.** Whisper starts 0.24 s into any pause, so the text is ready
  when the pause turns out to be the end: its 0.27 s (nearly the same for any length, as it
  always encodes a 30 s window) usually adds nothing. It is warmed up at startup, since its
  first run is 0.2 s slower.
- **Prompt caching.** The system prompt and tools never change (the time goes in a system message
  after your words), so they're cached, and each request caches the conversation for the next.
  On "Hey Benji" a `max_tokens=0` request loads the conversation so far into the cache while
  you're still talking: Claude's first word comes 0.65-0.9 s after the request instead of about
  0.95 s (up to 1.35 s). The cache lasts an hour rather than 5 minutes, since talking to Benji
  comes in bursts. Conversations are kept whole until they pass `HISTORY_CHARS`, then the oldest
  quarter goes at once: dropping one turn every time changed the start of the conversation, so
  none of it could be read from the cache, which costs about 0.25 s on a 20k-token conversation.
- **Two requests at once.** Now and then the API takes 1.3-3 s rather than 0.6-0.8 s to start a
  reply, and it happens to one request at a time, so each request goes out twice and Benji
  follows whichever starts first (`CLAUDE_RACE`; it costs a little more).
- **A connection kept open.** Idle connections to the API are kept for 60 s rather than 5, so the
  request reuses the one the pre-warm opened.
- **Speaking while Claude writes.** Speech starts with the first sentence (Piper takes 0.03-0.23 s
  for it) while Claude writes the rest, and words said before a tool call ("Checking your
  calendar.") are spoken as soon as the call starts. If Claude thinks out loud there instead
  ("I need tomorrow's date, so I'll check..."), Benji says "One moment." in its place.
- **Faster tools.** Tools for different services in one reply (OnQ and the calendar, say) run at
  the same time. Email search fetches the messages in one batched request (2.5 s -> 0.6 s for
  ten), OnQ due work asks for every course at once (1.5-2.5 s -> 0.3-0.4 s), calendar queries go
  to every calendar at once, and the calendar no longer tries HTTP/3 first, which iCloud
  advertises but doesn't answer (a query after a few idle minutes: 1.4 s -> 0.45 s).
- **No wasted round trips.** A long tool call (a note, an email draft, six calendar events) is no
  longer cut off at the spoken-reply limit and asked for again. "Hey Benji" said again in the
  follow-up window gets the chime, as a wake does, rather than a trip to Claude for "Yes, sir?".
  Asking just the time or the date ("what time is it?", "what's the date?") right after the wake
  word is answered from the clock (Claude would look the time up with a tool first: two round
  trips, about 1.5 s); anything more, like "what time is my class?", still goes to Claude.

### Where the time goes

Every voice turn logs one line whose parts add up to the total, and `data/latency.jsonl` gets
the full record (each Claude request with its token counts, each tool, what was heard and said):

```
latency 2.82s: pause 0.56 + stt 0.00 + claude#1 0.74 + get_weather 0.47 + claude#2 0.66
  + sentence 0.18 + voice 0.17 + audio 0.04 [answered; quick end; stt 0.28s, all in the pause;
  claude#1 5080 cached + 56 new in, 27 out; claude#2 5134 cached + 125 new in, 61 out]
```

`pause` is making sure you'd finished, `stt` transcription not already done during the pause,
`claude` a request from sending it to the first word (`claude#1`, `claude#2` when tools are
involved, with each tool's time between), `sentence` Claude finishing the first sentence,
`voice` Piper and `audio` the sound card. `.venv/bin/python -m benji.latency 30` prints the last
30 turns and the median of each part.

## Setup

```
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install --no-deps openwakeword==0.6.0   # see Notes
cp .env.example .env && chmod 600 .env   # then put your ANTHROPIC_API_KEY in .env
```

The Piper voice goes in `models/piper/` (`en_GB-alan-medium.onnx` plus its `.onnx.json`).
Whisper models download to `~/.cache/huggingface` on first use.

**Chinese words.** `benji/tts.py` splits each text into English and Chinese runs: the British
voice says the English and a Mandarin Piper voice (`models/piper/zh_CN-chaowen-medium.onnx`) says
the characters, at `TTS_ZH_LENGTH_SCALE` times slower, matched in loudness, with the dead air at the
joins trimmed. Pronunciation comes from g2pW (`models/g2pW`, run on onnxruntime, no torch, nothing
downloaded at run time) with the tone changes of 一, 不 and runs of third tones applied. The voice
loads in the background after the English one; if it is missing or fails, Chinese is left out and
English speaks as before. Spoken replies use characters only (the voice prompt says so, and
`benji/mandarin.py` removes pinyin or "pronounced ..." the model adds after them); Discord and the
terminal get pinyin with tone marks beside the characters. `deploy/install.sh` fetches the voice,
g2pW and its BERT tokenizer (~220 MB); `G2PW_DIR` and `PIPER_VOICE_ZH` move them. Samples of
whole replies are in `data/mandarin-samples/`. Tests: `.venv/bin/python -m unittest tests.test_mandarin`.

## Run

Benji runs as a systemd user service that starts on boot (lingering is on, so no login is
needed) and restarts if it crashes. It runs the voice loop and, when `DISCORD_TOKEN` is set,
the Discord bot; both share the same tools.

```
systemctl --user status benji          # is it running?
journalctl --user -u benji -f          # live logs, including per-turn latency
.venv/bin/python -m benji.latency 30   # last 30 voice turns: where the time went, and medians
systemctl --user restart benji         # after changing .env or code
systemctl --user stop benji            # stop it (e.g. to run a test that needs the mic)
```

To run it in the foreground instead: stop the service, then `.venv/bin/python -m benji.main`.
The unit file is `deploy/benji.service`, linked into `~/.config/systemd/user/`.

Voice: say "Hey Benji", wait for the chime, then speak. After each reply it listens for 5 s for
a follow-up without the wake word. Claude is told the follow-up came without the wake word and
ignores it if it sounds like you're talking to someone else; starting with "Benji, ..." means
it's always answered, and "Hey Benji" on its own gets the chime again. A falling chime means it has gone
back to waiting for "Hey Benji". "Say that again", "sorry?", "what did you say?" and similar
replay the last reply word for word without asking Claude.

Discord: DM the bot, @mention it in a server, reply to one of its messages, or write in a
`#benji` channel (`DISCORD_CHANNEL`). It answers only `DISCORD_OWNER_ID`. Timers announce themselves where they
were set: spoken, or posted in `#benji` (with an @mention unless `DISCORD_MENTION=off`), where
calendar records also go.

### Learning mode

Every reply Benji gives (spoken, in Discord or to a Claude session) is logged to
`data/exchanges.jsonl`. To teach it, run this in a terminal:

```
.venv/bin/python -m benji.learn
```

It shows the last reply, then each new one as it happens. Type the reply you wanted ("Your first
class is at eight thirty in Kingston Hall.") or a note about it ("too long", "you should have
checked OnQ"); start with `=` to mark it as the exact wording. Enter skips. Claude turns each
piece of feedback into a one-line lesson and shows it; `undo` drops it. Lessons are kept in
`data/lessons.json` and Benji follows them from its next reply on, either for that channel
(how it sounds when speaking, how it formats Discord messages) or everywhere. The newest 40 are
used, plus the last 8 replies you rewrote as examples.

```
.venv/bin/python -m benji.learn recent 5    # feedback on the last 5 replies
.venv/bin/python -m benji.learn lessons     # what it has learned
.venv/bin/python -m benji.learn forget 3    # drop lesson #3
.venv/bin/python -m benji.learn add "Never read out email addresses."
```

### Apple Calendar setup

account.apple.com -> Sign-In and Security -> App-Specific Passwords -> create one, then put your
Apple ID email and that password in `.env` as `ICLOUD_USER` / `ICLOUD_APP_PASSWORD`. New events go
in `ICLOUD_CALENDAR` (default Benji) unless Claude picks a better fit (Work, Classes, ...).

### Google setup (Gmail, Sheets, Drive notes)

Benji reads your Gmail inbox (forward your other accounts into it, or add Zoho below) and can
save drafts, never send. It also reads and edits one Google Sheet (`GOOGLE_SHEET_ID`), and saves notes as Google Docs in a
"Benji Notes" Drive folder (it can only see files it created there).

1. console.cloud.google.com -> create a project (e.g. "Benji").
2. APIs & Services -> Library: enable **Gmail API**, **Google Sheets API** and **Google Drive API**.
3. Google Auth Platform (OAuth consent screen): External, app name Benji, your email as support
   and contact. Under Audience add yourself as a test user, then press **Publish app** (stays
   unverified, which is fine for yourself; in Testing mode the sign-in expires every 7 days).
4. Clients -> Create client -> **Desktop app** -> download the JSON and save it on this laptop as
   `~/benji/google_client.json`.
5. Sign in once. From another computer over SSH, forward the login port first:
   `ssh -L 8765:localhost:8765 <this laptop>`, then run
   `.venv/bin/python -m benji.google_auth`, open the link it prints, and accept the warning
   ("Google hasn't verified this app" -> Advanced -> Go to Benji). The token is saved to
   `.google_token.json` and renews itself.
6. Put the sheet's ID (the part of its URL between `/d/` and `/edit`) in `.env` as
   `GOOGLE_SHEET_ID`, then `systemctl --user restart benji`.

### Zoho setup (second inbox)

Your Zoho Mail address is read over IMAP beside Gmail: `search_email` looks in both (newest first;
`account:zoho` or `account:gmail` in the query picks one). New drafts are saved in Zoho, from your
own address, unless you ask for Gmail; a reply is drafted in the account the email came to. Gmail-style queries are turned into IMAP searches (`is:unread`,
`newer_than:2d`, `from:`, `to:`, `subject:`, `in:sent`, plain words); Gmail-only terms such as
`category:` are ignored for Zoho.

1. Zoho Mail -> Settings -> Mail Accounts -> your address -> IMAP Access: turn it on.
2. accounts.zohocloud.ca (or accounts.zoho.com, by data centre) -> Security -> App Passwords ->
   generate one called Benji. Zoho needs it whenever two-factor sign-in is on.
3. In `.env`: `ZOHO_USER` (the address), `ZOHO_APP_PASSWORD`, and `ZOHO_IMAP_HOST` if your account
   isn't a custom-domain one on the Canada data centre (`imappro.zohocloud.ca`; see `.env.example`).
4. `systemctl --user restart benji`. The first email check only learns what's already in Zoho,
   so old mail doesn't set off alerts.

#### Job email drafts

With Zoho set up, Benji drafts replies to job emails by itself (`benji/job_drafts.py`): every
10 minutes it looks at new inbox mail in both accounts, Claude picks the job emails that need an
answer (recruiters, interview invitations and scheduling, offers, replies to your applications),
and a short, casual reply in your voice is saved in Zoho's Drafts, threaded onto the original, with
a note in #benji. It never sends. Automated mail (application received, job alerts, rejections)
and no-reply senders are skipped; anything it doesn't know about you is left as a `[placeholder]`.
It replies to all (the sender, copying everyone else on the email, minus your own Zoho and Gmail
addresses and any in `OWNER_EMAILS`). Signed with `OWNER_NAME` (default: the name part of `ZOHO_USER`); `OWNER_AGE`, if set, helps it
sound your age. `JOB_DRAFTS=off` turns it off.
Preview without saving: `.venv/bin/python -m benji.proactive jobdrafts`.

### OnQ setup

OnQ (Brightspace) signs in through Microsoft with MFA, so a real Chromium does it once, on this
laptop's own screen (works from SSH too; the window opens on display :0):
`.venv/bin/python -m benji.tools.onq login`. Choose **Yes** at "Stay signed in". The cookies
are kept in `data/onq-cookies.json` (private) and the browser profile in `data/onq-profile`;
expired OnQ sessions are renewed headless. If Microsoft wants the password again, Benji posts
the login command in #benji. Quick check: `.venv/bin/python -m benji.tools.onq`.

Smith Learning (smithlearning.ca, the Smith School of Business Brightspace) works the same
way and the OnQ tools cover both sites. It signs in with a Smith username and a password (no MFA): put `SMITH_USER`
and `SMITH_PASSWORD` in `.env` and Benji signs in by itself, or sign in once with
`.venv/bin/python -m benji.tools.onq login smith` (asked again when the session expires).

### Spotify setup

Benji controls whatever device is playing Spotify (your phone, the desktop app, a speaker):
what's playing, play a song/album/artist/playlist by name, pause, skip, volume, shuffle, and
moving playback to another device. Controlling playback needs Spotify Premium.

1. developer.spotify.com/dashboard -> Create app. Name Benji, any description, Redirect URI
   `http://127.0.0.1:8767/callback` (exactly that), tick **Web API**, save.
2. Settings -> copy the **Client ID** into `.env` as `SPOTIFY_CLIENT_ID` (no secret needed).
   Under User Management, add your Spotify account's email if it asks.
3. `.venv/bin/python -m benji.tools.spotify login`, open the link (a phone is fine), agree, and
   paste back the `http://127.0.0.1:8767/callback?code=...` address the browser ends up on (it
   won't load; that's expected). Then `systemctl --user restart benji`.
4. Benji's own speaker as a Spotify device: Spotify Soloist (Spotify's official headless
   Connect player) runs as the user service `soloist`, shows up in Spotify as **Benji**, and
   plays through the default PipeWire sink (the echo-cancel sink, so "Hey Benji" is still heard
   over the music). It replaced spotifyd in October 2026: Spotify started refusing librespot's
   audio keys ("error audio key 0 1", every track skipped at 0:00; librespot issue #1649).
   "Play X" goes there unless you name another device (`SPOTIFY_SPEAKER` in `.env` to rename).
   While Benji listens and talks the music drops to 20% (`spotify.duck`, on the speaker's stream
   only), and comes back up after the end chime.
   Music is louder than Benji's voice: `echo-cancel-sink` is at 100%, and Benji's own stream
   ("PipeWire ALSA [python3.12]") at 65% (-11 dB), which WirePlumber remembers
   (~/.local/state/wireplumber/restore-stream) and applies to every new Benji stream.
   Soloist builds expire 90 days after their build date; Benji warns in Discord 14 and 3 days
   before, and `deploy/update-soloist.sh` installs the latest build and restarts the service.
   ```
   # API key: developer.spotify.com -> Soloist API Key page -> generate (needs Premium)
   mkdir -p ~/.config/soloist && (umask 077; echo 'SOLOIST_API_KEY=<key>' > ~/.config/soloist/soloist.env)
   ~/benji/deploy/update-soloist.sh   # downloads to ~/.local/opt/soloist-<version>, links ~/.local/bin/soloist
   cp ~/benji/deploy/soloist.service ~/.config/systemd/user/
   systemctl --user daemon-reload && systemctl --user enable --now soloist
   # once: pick "Benji" in the Spotify app's device list (same network) so it signs in
   ```

### OneDrive setup

Benji can list, search and read OneDrive files (Word, PDF, text), make folders and save new
files (Word documents or text). It never deletes, moves or overwrites: a taken name gets a
number added.

1. entra.microsoft.com (or portal.azure.com -> Microsoft Entra ID) -> App registrations -> New
   registration. Name Benji; account types: **Accounts in any organizational directory and
   personal Microsoft accounts**; Redirect URI: platform **Public client/native**, value
   `https://login.microsoftonline.com/common/oauth2/nativeclient`. Register.
2. Authentication -> Advanced settings -> **Allow public client flows: Yes** -> Save.
3. API permissions -> Add -> Microsoft Graph -> Delegated: `Files.ReadWrite`, `offline_access`,
   `User.Read`.
4. Copy the **Application (client) ID** into `.env` as `ONEDRIVE_CLIENT_ID`. For a personal
   OneDrive leave `ONEDRIVE_TENANT=common`; for the Queen's one, `ONEDRIVE_TENANT=queensu.ca`.
5. `.venv/bin/python -m benji.tools.onedrive login` prints a code: enter it at
   microsoft.com/devicelogin (a phone is fine) and sign in. Then `systemctl --user restart benji`.

A school account may say the app **needs admin approval**: Queen's then has to approve it, or
use a personal OneDrive. Your own account usually can't register apps in the school's directory,
which is why step 1 can be done with a personal Microsoft account at portal.azure.com.

### Kasa switches

`lights` turns the Kasa smart switches on and off and says which are on, by the names they
have in the Kasa app. It goes through TP-Link's cloud, not the LAN: the building's Wi-Fi keeps
devices from seeing each other, so hyde can't reach them directly (about a second a command).

1. `.venv/bin/python -m benji.tools.kasa login`: Kasa account email, password, and the emailed
   code if it asks. Only the tokens are kept, in `data/kasa-token.json`; they renew themselves.
2. Optional: `KASA_USER`/`KASA_PASSWORD` in `.env`, so it can log in again on its own if the
   saved login ever stops renewing.
3. `systemctl --user restart benji`.

`.venv/bin/python -m benji.tools.kasa` lists the switches it can see.

### Discord setup

1. discord.com/developers/applications -> New Application -> Bot -> Reset Token; put it in `.env`
   as `DISCORD_TOKEN`. On the same page, turn on **Message Content Intent**.
2. OAuth2 -> URL Generator: scope `bot`; open the URL and add the bot to any server you're in
   (needed so it can DM you).
3. Discord settings -> Advanced -> Developer Mode on; right-click your name -> Copy User ID; put it
   in `.env` as `DISCORD_OWNER_ID`.
4. `systemctl --user restart benji`, then DM the bot.

### Claude Code alerts

Benji says when a Claude Code session on this laptop is done ("I'm finished in benji.") or
needs you to check something ("I need your permission in benji.", "I need an answer from you
in ...", "I need you to check a plan in ..."), always in those two forms. Only
things more than 30 s after your last message to that session are said
(`BENJI_CLAUDE_MIN_SECONDS`), since before that you're probably still watching. It goes through
a socket Benji listens on (`$XDG_RUNTIME_DIR/benji.sock`, `benji/alerts.py`; project-mode runs,
which announce themselves, are skipped), spoken, or
posted in #benji if voice is off. Any program can send it `{"text": "..."}` on one line.
`/mute` in a Benji window (`~/benji-wrapper`) stops "I'm finished" for that window and its
/manager threads until `/mute` again or the window closes; what needs you is still said.
A window's Claude can pick the line itself (`mcp__window__say`): one plain sentence, 12 words and
80 characters at most, left in `$XDG_RUNTIME_DIR/benji-claude/say/<session>.done` (or `.need`) and
said once in place of the usual line; too long, odd (code, paths, secrets), stale or missing falls
back to the usual one. Local tasks and plain sessions never use it.

The hook is `deploy/claude-hook.py`, set up in `~/.claude/settings.json` for all sessions
(`|| true` so a missing script can never hold Claude up):

```json
"hooks": {
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python3 ~/benji/deploy/claude-hook.py || true"}]}],
  "Stop": [{"hooks": [{"type": "command", "command": "python3 ~/benji/deploy/claude-hook.py || true"}]}],
  "Notification": [{"matcher": "permission_prompt|elicitation_dialog",
                    "hooks": [{"type": "command", "command": "python3 ~/benji/deploy/claude-hook.py || true"}]}],
  "PreToolUse": [{"matcher": "AskUserQuestion|ExitPlanMode",
                  "hooks": [{"type": "command", "command": "python3 ~/benji/deploy/claude-hook.py || true"}]}]
}
```

### Claude sessions talking to Benji (any device)

Benji is also an MCP server (`benji/mcp_server.py`), so Claude on any device (claude.ai on
the web, the desktop and phone apps, and Claude Code wherever you're signed in) can use it. It
offers `ask_benji` (a message to Benji, answered by its own Claude with all its tools; it
remembers the conversation with Claude sessions), `tell_owner` (spoken aloud
here, or posted in #benji) and every Benji tool directly.

It listens on `127.0.0.1:MCP_PORT` (8766) only; Tailscale Funnel gives it a public HTTPS
address. The secret in the URL is its only key, so keep the URL private.

1. Put a secret in `.env`: `echo "MCP_TOKEN=$(openssl rand -hex 32)" >> .env`, then
   `systemctl --user restart benji` (the log says `mcp server on 127.0.0.1:8766`).
2. `tailscale funnel --bg 8766` (the first time it may print a link to turn Funnel on for the
   tailnet; if it says access denied, run `sudo tailscale set --operator=$USER` first).
   `tailscale funnel status` shows the address, e.g. `https://hyde.tail3c1c60.ts.net`.
3. claude.ai -> Settings -> Connectors -> Add custom connector: name Benji, URL
   `https://hyde.tail3c1c60.ts.net/mcp/<MCP_TOKEN>`. It then appears in every Claude app and in
   Claude Code (`/mcp` lists it as `claude.ai Benji`). Turn it on per chat in the apps.

Without claude.ai, a Claude Code install can add it by itself:
`claude mcp add --scope user --transport http benji https://hyde.tail3c1c60.ts.net/mcp/<MCP_TOKEN>`.
To shut it off: `tailscale funnel --bg 8766 off`; to change the key, change `MCP_TOKEN`,
restart Benji, and update the connector's URL.

### The Benji window (Claude Code, in blue)

(`jarvis`, the old name, still works for all of these.)
`benji` with nothing after it opens the Benji window in the current folder: Claude Code with a
screen of its own, BENJI in blue where Claude Code has its orange mascot, and blue wherever
Claude Code is orange (the spinner, thinking, modes, dialogs). `benji -c` continues the last
conversation in that folder, `benji -r` picks one (`benji -r <id>` resumes that one). It starts
in auto mode (`--mode default`, or `BENJI_MODE`, for another). On the Windows laptop, `benji`
from the home folder opens it on hyde over ssh; from any other folder it runs on the laptop,
copied from hyde by `benji --update` (`--hyde` / `--here` choose either way; docs/terminal.md).

The answers are Claude Code's own: the window runs the real `claude` headless (`claude -p`,
stream-json both ways, on the Pro login), so every tool, MCP server (the Benji one included),
skill, hook, CLAUDE.md, auto mode and saved session is Claude Code's, and conversations are
shared with it (`/resume` sees both). Claude Code also takes on Benji's persona in this window
(calm, dry, the odd "sir"); `benji --plain` leaves it out. The terminal tab is titled with what the
conversation is about: its saved title, or one Haiku writes from the first prompt (headless
Claude Code doesn't title conversations), saved the way Claude Code saves its own so `/resume`
shows it in both.

The window draws the rest the way Claude Code does: streamed replies, thinking (one line,
ctrl+o shows it), tool calls with diffs and folded output, permission dialogs, AskUserQuestion,
plan approval, the task list, subagents, queued prompts and the context left; the footer also
always shows plan usage (5-hour, with when it resets, and weekly), the model and effort. The keys are
Claude Code's: shift+tab switches mode (default, accept edits, plan, auto), esc interrupts,
shift+enter (in Windows Terminal, once set up as in docs/terminal.md), `\`+enter or ctrl+j
adds a line, ctrl+x s sends now (stopping the turn in progress instead of queueing), up and
down go through past prompts (shared with Claude Code), left on an empty prompt lists every saved conversation from every folder (resuming one moves the window to its
folder),
`/` lists commands, `@` files, `!` runs a shell command, ctrl+c twice quits. Commands Claude Code
runs headless (`/compact`, `/context`, `/model`, `/effort`, `/clear`, skills) go straight to it.
Claude Code's interactive menus are rebuilt here: `/usage`, `/status`, `/config` and `/stats`
open its Settings panel on that tab (←/→ between them: plan limits with reset times and what's
using them, `f` to put the suggested fix in the prompt; every setting, searchable, changed with
Enter; the activity heatmap and tokens per model, `r` for the date range), and `/mcp` lists the
MCP servers with their tools, to reconnect, disable or sign out of one. They ask Claude Code
for their data and change settings in a separate `claude -p`, so nothing lands in the
conversation. `/resume`, `/copy`, `/export` and `/help` are the window's own too; and `/claude`
opens the same conversation in plain Claude Code (for its own screens like `/plugin` or
`/login`), coming back when you exit it. Permission dialogs also run the `Notification` hooks,
which headless Claude Code skips, so the alerts above still say when it's waiting on you.

`/benji settings` opens Benji's own settings (this repo's `.env`, and do not disturb) on a
page of their own: categories along the top (←/→), typing searches all of them, Enter changes
one, Delete puts it back to its default, and ctrl+r (or Enter when asked on leaving) restarts
Benji to apply them. On the Windows laptop it reaches hyde over ssh (`BENJI_HYDE`, set by
`benji`). Links in replies open in the browser, or over ssh, where nothing can open on your
screen, are copied to the clipboard with a note in the footer. `/btw` asks a side question
about the conversation without adding to it, as in Claude Code.

`/colour` (or `/colour red`) turns the whole window another colour: blue, cyan, teal, green,
yellow, orange, red, pink, purple or grey, saved for new windows too; errors, diffs and warnings
keep their red, green and amber. `benji --colour NAME` opens one window in a colour without
saving it, `benji --compact` puts a one-line BENJI on top instead of the big letters,
and `benji-grey` is both: grey and compact. `/rename` renames the conversation and the terminal
tab's title with it. Outside `/manager`, Benji turns project manager mode on by itself when a
task would clearly go faster split among threads (`/manager auto off` stops that, `/manager
auto on` brings it back).

`/budget 20%` gives a task a share of the 5-hour plan window (`/budget 20% <task>` sends the task
with it): the window's turns and every `/manager` thread's count together, and once they reach it
Benji and every thread stop, queued prompts come back out, and nothing carries on by itself
(`/keepitgoin` included) until you send something. The task runs from the first turn after it's
set until Benji and every thread have finished; `/budget` shows how much is used and `/budget
off` clears it, and the footer shows it while it runs. Claude Code's plan % is account-wide, so
the task's share is counted from its own tokens priced at API rates, at about $0.21 of them per
1% of the 5-hour window (what hyde spent in the windows it used up by itself), refined after each
budgeted task from how far the plan % moved against what hyde's Claude Codes spent meanwhile.

`/stop-at` stops Benji when the plan itself (every window and claude.ai together) reaches a
share of a window: 95% of the 5-hour one and 100% of the weekly one unless changed (`/stop-at 5h
90`, `/stop-at week off`, `/stop-at 5h default`; saved for new windows). `/stop-at once 100` is for
the current 5-hour window only, and the usual one is back once it resets, so overnight with
`/keepitgoin` on it uses all of the first window, then 95% of each after it. At a threshold
Benji and every working thread stop (queued prompts come back out), and with `/keepitgoin` on
they carry on by themselves when that window resets; without it, they wait for you. Between the
plan's readings (once a minute) the 5-hour % is estimated from this window's own spend, at
`/budget`'s rate, so it stops close to the threshold. Anything you send yourself while past a
threshold goes ahead, and that threshold waits until its window resets. `/stop-at` shows what's
set; the footer shows a one-time stop while it's armed and a stop while it waits. A `/budget`
can run alongside: whichever is reached first stops things, and a budget stop still keeps
anything from carrying on by itself.

It lives in its own repo, [benji-wrapper](https://github.com/nmann06/benji-wrapper), cloned
to `~/benji-wrapper` on hyde (its README has the setup and tests).

## Checks

```
.venv/bin/python -m tests.claude_hello                     # Claude replies, prints token usage
.venv/bin/python -m benji.tts "Good evening, sir."        # speaks aloud
.venv/bin/python -m benji.stt 5                           # records 5 s, prints the transcript
.venv/bin/python -m tests.bench_stt                        # compares Whisper models (add @cpu to run one on CPU)
.venv/bin/python -m benji.llm "What time is it?"       # ask Claude by text, with tools
.venv/bin/python -m tests.discord_ping                      # DMs you a test notification
.venv/bin/python -m benji.wakeword                        # prints WAKE + what you said, Ctrl+C to stop
```

## Settings (`.env`)

The Benji window's `/benji settings` page lists these by category, with search, and changes
them (then restarts Benji on `r`); it goes through `python -m benji.settings` (`list`, `set
KEY VALUE`, `restart`), which never shows a secret's value. Do not disturb is there too.

| Setting | Default | Notes |
|---|---|---|
| `CLAUDE_MODEL` | `claude-haiku-5-5` | Any current Claude model id |
| `CLAUDE_THINKING` | `off` | `on` lets Claude think first: slower, rarely better for this |
| `CLAUDE_EFFORT` | `low` | `low` / `medium` / `high` |
| `HISTORY_CHARS` | `480000` | Conversations are kept whole, with no limit on replies or their length; past this many characters (about 120k tokens) the oldest quarter is dropped to stay inside the context window |
| `CLAUDE_RACE` | `on` | Send each Claude request twice at once and use whichever starts answering first |
| `CLAUDE_PREWARM` / `CLAUDE_PREWARM_MINUTES` | `on` / `90` | Before every alarm, start the Claude plan's usage window with one tiny Claude Code prompt (see Alarms) |
| `EYESIGHT_MINUTES` | `20` | How often eyesight mode says "Eyesight." (see Eyesight mode) |
| `PROJECT_MODEL` | `sonnet` | Claude Code model for project mode (`opus` uses up the plan faster) |
| `AUTO_TODOS`, `AUTO_TODO_LIST`, `AUTO_TODO_WINDOW`, `AUTO_TODO_DAILY_RESERVE`, `AUTO_TODO_MINUTES` | `on`, `Jarvis todo`, `0:00-5:00`, `12`, `90` | Overnight `/auto` Trello cards (see Auto todos) |
| `WHISPER_MODEL` | `large-v3-turbo` | `tiny.en` / `base.en` / `small.en` for CPU |
| `WHISPER_DEVICE` | `cuda` | `cpu` uses int8 and `WHISPER_THREADS` |
| `PIPER_VOICE` | `models/piper/en_GB-alan-medium.onnx` | |
| `PIPER_VOICE_ZH`, `TTS_ZH_LENGTH_SCALE` | `models/piper/zh_CN-chaowen-medium.onnx`, `1.2` | Mandarin voice for Chinese characters in replies, and how much slower it speaks (see Chinese words) |
| `TTS_LENGTH_SCALE`, `TTS_VOLUME` | `1.0` | Speech speed (>1 is slower) and loudness |
| `THINKING_SOUND` | `on` | Soft blips while waiting on Claude or a tool (`off` for silence) |
| `WAKE_THRESHOLD` | `0.5` | "Hey Jarvis" (the fallback): raise if it wakes by itself, lower if it misses you |
| `WAKE_THRESHOLD_HEY_BENJI`, `WAKE_THRESHOLD_BENJI` | unset | Pin those thresholds; unset, they come from `models/wakeword/thresholds.json` (the Wake word page) |
| `SILENCE_SECONDS` | `0.8` | Pause that ends what you're saying |
| `QUICK_SILENCE_SECONDS` | `0.5` | Shorter pause that ends it when it's already a finished sentence ("What time is it?"); set to `SILENCE_SECONDS` to always wait the full pause |
| `FOLLOW_UP_SECONDS` | `5` | How long it listens for a follow-up after replying |
| `INPUT_DEVICE`, `OUTPUT_DEVICE` | system default | Index or name substring; list with `python -m sounddevice` |

## Status

Done: TTS, STT (GPU), Claude with tools, wake word + end-of-speech detection, full pipeline,
systemd service, Discord bot, Apple Calendar, Gmail, the job-search sheet, Trello, OnQ and Smith
Learning, briefings and reminders, intake (todos and events from OnQ, email and texts), Claude
Code alerts, the MCP server, learning mode, project mode. Ready but waiting for your sign-in:
Spotify, OneDrive, Zoho Mail. Ideas for the Windows laptop (seeing its screen,
editing and running work there): docs/other-laptop.md.

## Project mode

For longer jobs (schoolwork, researching people or companies, a long discussion) Benji hands
the work to Claude Code (`claude -p`) on the Claude plan it's signed in with (Pro), not the API:
Benji removes the API key from its environment, so it can't bill the API. Say **"Benji, new
project"**:

> **You:** Benji, new project. **Benji:** What are you working on?
> **You:** 324 lab. **Benji:** Making a Lab 4 folder in your ELEC 324 folder in OneDrive... Done. How shall I start?
> **You:** Do the prelab. **Benji:** Starting the project. Anything you say now goes to it until you say "end project".

(or "start a project: ...", or ask in Discord). It runs in `data/projects/<name>/` with one
Claude Code session per project.

- **What it can use:** web search and fetch, and Benji's own tools through its MCP server:
  OnQ (content, syllabi, due dates), the calendar, notes, and OneDrive, where it can make
  folders and save new files (Word documents for written work) but never change or delete
  anything. No shell and no local file edits. If OneDrive isn't set up, it says so and the
  project runs without a folder.
- **What you hear:** Claude Code is told only text inside `<say>...</say>` is read aloud: a line
  when it starts, an update about once a minute or when it finds something, and a short summary
  at the end. Benji says those between conversations, and "still working on it" after two
  quiet minutes. Everything it writes goes to a thread in #benji.
- **Talking to it:** while a project is open, ask Benji anything as usual. Questions and
  instructions about the project's work ("what does question two ask?", "check my code for
  part three", "is my answer to question three right?") are passed to Claude Code, which reads
  your files (OneDrive, OnQ) and answers aloud; anything else (the time, weather, calendar,
  email, general questions) Benji answers itself. "End project" closes it (and stops a run in
  progress). Messages sent mid-run wait for it to finish. Writing in the project's Discord
  thread sends to it too. "Resume the ... project" reopens one; "what projects do I have"
  lists them.
- **Starting later:** "start a project at 3am: do my prelab" (by voice, in Discord, or through
  the MCP server: `start_project`'s `start_at`). Benji makes the OneDrive folder there and
  then and confirms the time ("I'll start the prelab project at three o'clock"); a time already
  past today means tomorrow. It waits in `data/scheduled-projects.json`, so a restart or reboot
  doesn't lose it, and proactive's once-a-minute check starts it; one whose time passed while
  Benji was off starts as soon as it's back, saying so in its thread. A delayed project works
  in Discord only: nothing is said aloud, and Claude Code is told nobody can answer, so it makes
  its own choices and notes them. The next time you talk to Benji by voice, or at good
  morning, it tells you in a sentence that the project finished (or is still going) and the
  write-up is in Discord; ask about it as usual. "What projects do I have" lists the waiting
  ones too; "cancel the prelab project" (`cancel_delayed_project`) drops one before it starts.
  The laptop has to be awake at that time: if it's asleep, the project starts when it wakes.

It shares the Pro plan's usage limits with your own Claude Code use (Sonnet by default,
`PROJECT_MODEL`). Needs `MCP_TOKEN` set for the Benji tools (it is).

## Local tasks

A job you'd rather watch (or not) in a real Claude Code session: Benji opens a Benji window
(`benji-code`, below) on hyde's screen with your request, and it works through it by itself.
Fire-and-forget: nothing is said while it works, and the usual "finished" alert (Claude Code
alerts, below; quiet in do not disturb) says "The 353 prelab local task is finished."

> **You:** Hey Benji, do my 353 prelab. **Benji:** Local task, sir?
> **You:** Yes. **Benji:** Starting it now, sir.

- **Asking:** Claude offers one (`offer_local_task`) for real work: homework, a report, coding,
  working on files; not for questions it can answer itself, and not when you say "project"
  (project mode, above). The yes ("yes", "yeah", "do it", "go ahead"; "yes, put it in Google
  Drive" adds that to the request) is heard by the voice loop itself within two minutes;
  anything else drops the offer and is answered as usual. "Local task: ...", "run a local task
  to ..." or "... as a local task" skips the question, by voice, in Discord, or from the terminal
  (`benji local task: ...`). In Discord, `/local <job>` starts one straight away. Claude
  sessions (the MCP server) can't start one.
- **What it's told:** your request as its first message, and standing instructions added to its
  system prompt: work alone and never ask you anything, finish the whole job, find course
  material on OnQ and in OneDrive, save class work in that class's OneDrive folder (following
  the folders already there) and everything else in Google Drive unless you said otherwise, and
  end with a summary of what it did, where the files are, and its assumptions. They're
  `LOCAL_TASK_INSTRUCTIONS` in `benji/local_task.py`; put your own in
  `data/local-task-instructions.md` to override them. It has the claude.ai connectors the
  window has: Benji (OnQ, OneDrive, ...) and Google Drive.
- **Permissions:** Claude Code's auto mode (a classifier approves routine actions and blocks
  risky ones), and the window runs `--unattended`: AskUserQuestion is switched off, and a
  permission prompt nobody answers in two minutes is refused, so it never stalls. Type anything
  in the window to take over; from then on it waits for you as usual.
- **Finding it later:** the window and conversation are named "Local task: <name>" (in `/resume`
  and `benji -r`). Each one is logged in `data/local-tasks.jsonl` (time, request, session id);
  `benji -r <session id>` reopens it. It runs in the home folder, keeping working files in
  `~/local-tasks/`.
- **No desktop:** if there's no graphical session (no one logged in), it runs in a tmux session
  instead (`tmux attach -t local-...`), and Benji says so. The window (or tmux) is in a systemd
  scope of its own, so restarting Benji doesn't close it.

It uses the Pro plan's usage like any other Benji window. `LOCAL_TASK_WINDOW` (default
`~/benji-wrapper/benji-code`) and `LOCAL_TASK_FOLDER` (default `~`) change where it runs.

## Auto todos

Cards on the "Jarvis todo" Trello list (main board) whose title starts with `/auto` are jobs
Benji does by itself overnight (`benji/auto_todo.py`): "/auto make the wrapper remember its
scroll position", with any detail in the card's description.

- **When:** from midnight to 5 am, and only on a night you've said goodnight to Benji (the
  goodnight routine ran, so not one held back for homework; any goodnight from noon on counts
  for that night). It's remembered in `data/goodnight.json`, so a restart doesn't forget it.
- **Usage cap:** before each job, and every 5 minutes while one runs, Benji reads the plan's
  weekly usage the way the Benji window does (Claude Code's own `get_usage`, free:
  `python -m benji.plan_usage` prints it). It must stay under 100 − 12 × the days left until
  the weekly reset, counted to the minute rather than in whole days (3 days left: 64%; 3½: 58%).
  At or over it, a job running is stopped and nothing more starts that night.
- **How:** one at a time, top of the list first: `claude -p` on your plan (never the API key),
  in the home folder, in auto permission mode with nobody to answer (anything that would ask
  is refused), with the local task instructions (above) plus rules of its own: nothing
  outward-facing (no sending email, texts or messages, no git commit or push, no purchases or
  sign-ups; drafts only), nothing that makes a sound or turns on a light, and Benji left
  running. The worst of those tools are refused outright too. Each job gets 90 minutes at most,
  and is stopped 5 minutes before 5 am. A running job keeps the nightly restart off.
- **Results:** in #benji when each starts, every half hour while it works, and when it ends;
  the result is also commented on the card. Done: the card moves to Done. Not done: the card
  stays, with a comment saying why. Each job's session is kept: `benji -r <id>` from the home
  folder (the id is in the comment) reopens it. A card is tried once a night; one that was
  stopped (usage, time, a failure, a restart) is tried again on later nights, three tries in
  all, and one the job said it couldn't do waits until you change the card.
- **Settings** (Auto todos, on the settings page): `AUTO_TODOS` (on), `AUTO_TODO_LIST`
  ("Jarvis todo"; "Benji todo" is found too), `AUTO_TODO_WINDOW` (0:00-5:00),
  `AUTO_TODO_DAILY_RESERVE` (12, the % kept per day left) and `AUTO_TODO_MINUTES` (90).
  `python -m benji.auto_todo` says what it would do now, and why, without starting anything.
  What it has tried is kept in `data/auto-todos.json`.

## Alarms

Handled entirely by `benji/alarms.py`, never by Claude, so it can't claim an alarm is set when
it isn't: requests that mention an alarm (or "wake me ...") are matched with regexes in the
voice loop and the Discord bot before Claude sees them, and anything about alarms it doesn't
understand gets a fixed reply. Claude's system prompt tells it alarms aren't its job.

- "Set an alarm for 7:30" / "wake me up at six tomorrow" / "alarm in 20 minutes" / "set an alarm
  for 7 on Monday with birds". A bare "7" is whichever of 7 am or 7 pm comes first; the reply
  says "tomorrow" or "tonight". "Set an alarm" alone asks for the time.
- "What alarms do I have?", "cancel my 7:30 alarm", "cancel the first alarm", "cancel all alarms".
- **Changing one**: "change my alarm to 8:40", "move my 8:30 alarm to 9", "from 8:30 to 8:40",
  "make it 8:40", "set it for 9 instead", "cancel my alarm and set one for 8:40", "push my alarm
  back ten minutes", "move it half an hour earlier". The new one is set before the old one is
  removed, keeps its sound, and gets the same day handling and first-event heads-up as setting
  ("Alarm moved from eight thirty to eight forty today."). With several alarms it replaces the
  one you name (a time, first, second, last), or asks which and remembers the new time for your
  answer. With none it just sets one and says so. A time it can't understand, a time that's
  already taken, or one in the past changes nothing (`python -m unittest tests.test_alarm_change`).
- Sounds: classic, digital, chimes, marimba, birds (synthesized, no files), or random. "What
  alarm sounds are there?", "play the birds alarm sound", "change my alarm sound to chimes".
- Ringing: starts at `ALARM_START_VOLUME` (10%) and climbs evenly in decibels to full over
  `ALARM_RAMP_MINUTES` (15), for at most `ALARM_RING_MINUTES` (15), then posts in Discord that
  nobody turned it off. The speaker is unmuted and raised to at least `ALARM_MIN_VOLUME` (60%)
  while it rings. No wake word needed to stop it: "stop", "turn it off", "I'm up", "snooze"
  (`ALARM_SNOOZE_MINUTES`, 9). Vosk listens for those and Whisper confirms the word, so a
  beep can't switch it off; if Whisper can't make it out, a second "stop" within 20 s counts.
  "Hey Benji, ..." turns the alarm right down while you talk. In Discord, "stop" or "snooze"
  works too.
- Kept in `data/alarms.json`, so they survive a restart; one missed by more than 15 minutes
  (Benji not running) is reported in Discord instead.
- **First event check**: when you set a morning alarm (4 am to noon, more than an hour away)
  that is the day's earliest and less than `ALARM_BEFORE_FIRST_EVENT` (30) minutes before the
  day's first event, the same reply adds a heads-up naming the event and its start time ("Alarm
  set for seven forty five tomorrow. Heads up, sir: your ELEC three fifty three lab starts at
  eight o'clock, so that's less than half an hour before it."). Lectures and tutorials (Classes
  other than labs), all-day events and due-work entries ("Lab report due") don't count; labs,
  tests and everything else do. The calendar is asked for at most 3 seconds; if it fails or is
  slow, nothing is said (`python -m unittest tests.test_alarm_events`).
- **Usage window**: `CLAUDE_PREWARM_MINUTES` (90) before every alarm (`CLAUDE_PREWARM`, on),
  `benji/prewarm.py` sends Claude Code one tiny prompt, so your Claude plan's 5-hour usage window
  is already running when you get up. It uses the official CLI with its own login (never the API:
  `ANTHROPIC_API_KEY` and every other `ANTHROPIC_*`/`CLAUDE*` variable are removed from its
  environment), haiku, no tools, MCP servers or session saved, in an empty folder. It follows the
  alarm list (a moved or cancelled alarm moves or drops it; a snooze or an alarm set less than 90
  minutes ahead gets none), goes once per alarm time (`data/prewarm.json`), is caught up for 30
  minutes if Benji was off, is retried a few times (no network after boot), and says nothing aloud,
  only logging "prewarm: ..." (`python -m unittest tests.test_prewarm`; `python -m benji.prewarm`
  lists what's due).
- `python -m benji.alarms "set an alarm for 7:30 tomorrow"` shows what a phrase parses to;
  `python -m benji.alarms --play` plays each sound.

## Eyesight mode

The 20-20-20 rule: every 20 minutes, look at something far away. Handled by `benji/eyesight.py`,
never by Claude, matched in the voice loop and the Discord bot like the alarm requests.

- On: "Hey Benji, eyesight", "eyesight mode", "20 20 20" (also "twenty twenty twenty",
  "20-20-20", "turn on / start / enable eyesight mode"). Off: "eyesight off", "stop eyesight",
  "turn off eyesight mode", "disable 20 20 20". A bare phrase toggles. "Is eyesight mode on?"
  gets a status answer; a sentence that only mentions it ("my eyesight is bad") goes to Claude.
- Every `EYESIGHT_MINUTES` (20) from when it was turned on, Benji says "Eyesight." out loud,
  the way it says timer alerts: after a conversation in progress, "stop" cuts it off, and no
  follow-up window opens. It is never posted to Discord.
- Do not disturb turns it off (goodnight does), and it stays off afterwards. A reminder that
  falls while an alarm rings is skipped, not queued.
- Kept in `data/eyesight.json`, so a restart carries on with the same rhythm (a reminder missed
  by more than a minute while Benji was off is skipped). `python -m unittest tests.test_eyesight`.

## Lights

"Lights on" and "lights off" (and "turn off the lights", "lights out", "kill the lights") switch
every light, answered without Claude, and a bare "Hey Benji, lights" toggles them (all off if
any is on, else all on); anything that names a switch or asks about them goes to Claude as before.

## Goodnight and good morning

`benji/routines.py`, answered without Claude (in Discord too, without the talking):

- **"Hey Benji, goodnight"** (or "I'm going to bed"): the lights go off, Benji says goodnight
  and when your alarm is (or that none is set), then do not disturb goes on until the morning.
  With no morning alarm it also says what tomorrow's first event is and when it starts, so you
  know what to set; with an alarm that's too close to it, it gives the same heads-up as
  setting one (see Alarms; before 4 am "tomorrow" means today). If an OnQ assignment or quiz
  is due later tonight (before 4 am) and isn't handed in (asked of OnQ again then), the first
  goodnight only says so: the lights stay on and do not disturb stays off. Say goodnight again
  to turn in anyway. If OnQ doesn't answer within 8 seconds, goodnight goes ahead as usual.
- **Good morning** starts when you turn off a morning alarm (4 am to noon, once a day; a snooze
  or an alarm that rings out doesn't count), or whenever you say "Hey Benji, good morning":
  do not disturb goes off, the lights come on one by one, Benji says good morning and the time,
  then reads out the briefing: the weather and what to wear, your first class, whether there's
  a lab today and when (the three-hour classes in Beamish-Munro), other events, tests in the
  next week and work due in the next three days, and important email. "Stop" cuts it short.
- **The briefing** is put together once a day, at `BRIEFING_TIME` (7:45) or
  `BRIEFING_BEFORE_ALARM` (15) minutes before the first alarm from 4 am on, whichever is
  earlier. The written one is posted in #benji right away; the spoken one (written by Sonnet,
  which keeps to what's there) is kept with it in `data/briefing.json` for when the alarm goes
  off, so nothing is looked up twice. If there's none yet when you say good morning, it's put
  together (and posted) then. `python -m benji.proactive briefing` prints both without
  posting.

## Do not disturb

"Hey Benji, do not disturb" (or "DND on", in Discord too) and Benji stops giving you
notifications until "do not disturb off" / "you can talk again": alerts it starts itself
(timers, "I'm finished in ...", `tell_owner`, project updates) are posted in #benji with a 🔕
instead of spoken, and a request never gets "Say please.". Alarms still ring, and whatever you
ask is still answered as usual: "Hey Benji" out loud, chimes, replies, follow-ups and all,
Discord in Discord, and the terminal (spoken too with `benji -a`). Claude can also turn it
on for a while with the `do_not_disturb` tool ("no notifications for an hour"). The state is in
`data/dnd.json`, so it lasts through a restart.

## @benji in email

Write `@benji` and a request in an email of your own (to anyone, to yourself, or above a
forward) and Benji does it, with that email in front of it: "@benji put this on my calendar",
"@benji save the attachment", "@benji draft a reply saying I'll be there". What it did is
posted in #benji; it doesn't email anyone. Only your own emails count (sent from your Gmail or
Zoho, or from one of your addresses and verified by the receiving server), and only when @benji
is in what you wrote, not in the quoted part. It looks every minute, at emails up to two hours
old (`benji/summons.py`; others can add more places to write @benji, through `answer()`).

## Intake

`benji/intake.py`, run every 20 minutes from the proactive loop, adds todos and calendar events
by itself. It gathers what's new since it last looked: OnQ and Smith Learning work due in the
next 3 weeks that isn't submitted, new course announcements, inbox email from the last two days
(promotions, social and forums left out), and texts if a source for them is set up. Claude
reads that next to the Trello cards, the next 60 days of calendar (Classes left out) and what
intake added before, and picks:

- todos, added to the `todo` list on the main Trello board: coursework due, forms, things you
  agreed or were asked to do ("Send Zoom invite to Kelly Saunders" rather than "Respond to
  Kelly Saunders" when that's what's asked), and "Respond to <name>" for messages that need a
  real answer. Anything that has to be done by a certain time gets a due date, so the todo
  reminders (below) pick it up: coursework when it's due or closes, and something to do before
  a meeting or event comfortably before it (the evening before a morning meeting, a few hours
  before a later one), never at the event's own time;
- events, added to Apple Calendar: interviews, appointments, plans you agreed to and in-person
  tests (those go in Midterms, so the test reminders pick them up). Coursework stays on Trello,
  so it isn't reminded twice;
- due dates for cards already on the list with none that clearly need one (say a card of
  yours for a meeting that's on the calendar), at most 5 per run, posted in #benji with why;
- done cards, moved to Done straight away: a "Respond to <name>" card once you've texted that
  person back, or any card your texts say you've done ("just paid it"). Only your messages
  count, never someone else saying it's done. Each is posted in #benji with why.

Anything already on Trello (any list) or the calendar is skipped, and so is anything intake
added in the last 60 days, so removing a wrong card or event keeps it gone. Each run's
additions are posted in #benji in one message, with where each came from. At most 8 per run;
calendars are limited to Benji (the default), Work, Midterms, Queen's, Ultimate and Family.
Email and texts are handed to Claude as untrusted content. What was already read is kept under
`intake` in `data/proactive.json`.

`python -m benji.proactive intake` shows how many new items each source has and what it would
add or date, without changing anything.

## Todo reminders

Open cards on the main Trello board with a due date (any list but Done, and not ticked
complete) are reminded in #benji at `TODO_REMIND_TIMES` (9:00 and 17:00) every day from the
day before they're due (two days before for coursework: labs, reports, assignments, quizzes),
plus 2 hours before a due with a time (a day-only due counts as 11:59 PM and gets none), then
at those times every day once overdue, until the card is moved to Done. Everything due at one
time goes in one message, which is also said out loud from 8 am to 10 pm unless do not disturb
is on. A card counts from when the check first sees it (or its new due date), so adding or
dating one doesn't set off a reminder straight away.

Coursework often has both an OnQ entry and a card (intake copies OnQ's due time): when the
card's title has the same course code and its due time matches, the card's reminders replace
OnQ's, say "not submitted on OnQ yet", and stop once it's submitted. `trello_set_due` lets
Claude set or clear a card's due date ("make the invite card due tonight at 9"). What was sent
is kept under `todo_reminded` in `data/proactive.json`.

`python -m benji.proactive todos` lists the open cards and when each would be reminded,
without posting.

## Last-minute OnQ alerts

OnQ and Smith Learning assignments and quizzes get an alert 1 hour, 30 minutes and 10 minutes
before they're due (or close), in #benji and out loud at any hour unless do not disturb is on.
Right before each one, OnQ is asked again whether the work is in: a submission in the folder
(a group folder's submission counts, whoever in the group made it) or, for a quiz, a finished
attempt (from the quiz's summary page, "Completed - 1"; the API's attempt list is for
instructors only). Handed-in work gets no more alerts. They come from check_onq's list
(refreshed every 10 minutes) and are looked at every minute. If Benji was off, only the
latest one is sent, and only while the work isn't due yet. What was sent is kept under
`onq_soon` in `data/proactive.json`. Tests: `python -m unittest tests.test_onq_soon`.

## Sunset

`SUNSET_ALERT_MINUTES` (15) before sunset, Benji posts "🌅 Sunset in 15 minutes, at 4:27 PM." in
#benji and says it aloud, unless do not disturb is on. When the sky is overcast, foggy or wet
(Open-Meteo), it adds that there may not be much to see. Sunset is worked out on hyde from
NOAA's solar equations (`weather.sun_times`, within a minute of Open-Meteo's), so no network is
needed for the time; `get_weather` gives sunrise and sunset too. Once a day; if Benji was off
then, there's no late alert. 0 turns it off (Settings page). Tests: `tests/test_sunset.py`.

## One Benji everywhere

Every way of talking to Benji knows what was said on the others:
- Each conversation (voice, Discord, terminal, @benji texts and emails, Claude sessions) gets the
  other channels' latest exchanges with each turn (`llm.OTHERS_NOTE`: the last 8 from 12 hours).
  The Benji window's turns are among them: the window logs each finished turn to
  `~/.claude/benji-window-turns.jsonl` (benji-wrapper's `archive.note_turn`, also for the Windows
  laptop's window when its copy reaches hyde).
- The other way round, a window on hyde sends what was said to Benji meanwhile along with your
  next prompt (benji-wrapper's `elsewhere.py`, a `<benji-elsewhere>` note it hides from the
  transcript).
- Anything older, or sent by Benji itself (reminders, alerts, the briefing), is found with the
  `search_history` tool, from any channel, and through MCP from the window or claude.ai.
- Whole window conversations: `find_conversations` / `read_conversation`.

## Syllabus scans

At the start of a semester, `benji/syllabus_scan.py` (every 6 hours from the proactive loop)
reads each new course's syllabus (a course is new the first time it shows up among this term's
courses, so a winter course counts from January). Claude (Sonnet 5.5) picks the graded
deliverables still to come: work to hand in goes on the Trello todo list with its due date, and
tests written in person go in Midterms, so the usual reminders pick them up. Anything already on
Trello, OnQ or a reminded calendar is skipped. A deliverable only in the Classes calendar still
gets added, since no reminder looks at that calendar. What has no fixed date (sign-up slots,
"exam period") or a date it had to choose is listed in #benji. A syllabus that isn't up yet is
tried again until 4 weeks after the course appeared, then mentioned once. Courses that were there
when this first ran were left alone. By hand: `python -m benji.syllabus_scan [--dry] COMM 301`,
or ask Benji (the `scan_syllabus` tool). Tests: `python -m unittest tests.test_syllabus_scan`.

## Tools

Claude can call: `get_events` / `add_event` / `change_event` / `delete_event` /
`confirm_delete_event` (Apple Calendar over iCloud CalDAV; a record of each event added, changed
or deleted is posted in #benji. Changes happen straight away. A delete only gets ready: Benji
reads the event back, and `confirm_delete_event` refuses until a later turn, after your yes. For
a repeating event, both act on that one occurrence unless you say every one. iCloud refuses
lookups by uid, so an event is found again by its time and loaded from its own URL),
`search_history` (what was said on every channel, the Benji window's turns and what Benji sent by
itself, searched by words: see "One Benji everywhere"), `get_time_and_date`, `get_time_in` (another time zone; Vancouver is pinned to UTC-7, since BC stopped changing its clocks and Ubuntu's tzdata hasn't caught up), `set_timer` / `list_timers`, `add_note` / `list_notes` / `read_note`
(Google Docs in the Benji Notes Drive folder), `get_weather` (local weather, Open-Meteo), `system_status`, Spotify (`spotify_now_playing`, `spotify_play`, `spotify_control`, `spotify_devices`), `speaker_volume` (Benji and the music together; Spotify's own volume is the music alone), `lights` (Kasa switches, above), OneDrive (`onedrive_list`, `onedrive_search`, `onedrive_read`, `onedrive_create_folder`, `onedrive_save`; never deletes or overwrites), `start_project` / `project_message` / `resume_project` / `list_projects` / `cancel_delayed_project` (project mode, above), `offer_local_task` (local tasks, above), OnQ and Smith Learning (read-only):
`onq_courses`, `onq_due` (assignments with submitted/not, quizzes, course events),
`onq_announcements`, `onq_grades`, `onq_syllabus` (plus any "deliverable guidance" document; text cached in `data/onq-syllabi/`),
`onq_content` (everything posted under Content, plus pages linked from module descriptions, as some
courses keep their material on one page of course files) and `onq_read_content` (the text of one
posted file or page, or of a file on the course site by URL).

To add one, write a function in a module under `benji/tools/` and decorate it:

```python
from benji.tools import tool

@tool("What it does, for Claude.", city={"type": "string", "description": "City name"})
def my_tool(city):
    return "result text (or a dict, sent as JSON)"
```

then add the module to the import line at the bottom of `benji/tools/__init__.py`.

Tools, silent listeners, proactive checks, intake sources, settings and Setup page entries can
also come from a gitignored `private/` package, if there is one: see `benji/extras.py`.
Without it, Benji runs as published.

## Notes

- openWakeWord 0.6.0 is installed with `--no-deps`: it lists `tflite-runtime`, which has no
  Python 3.12 build, but Benji runs it on ONNX instead.
- Conversation memory (up to `HISTORY_CHARS`) lasts until Benji restarts; notes are
  saved in Google Drive.
- `av` is pinned to 18.1.0: av 19 breaks faster-whisper 1.2.1.
- The NVIDIA driver is the DKMS `nvidia-driver-595-open`, signed with the enrolled MOK key, so it
  works with Secure Boot on. cuBLAS/cuDNN come from pip and are loaded by `benji/stt.py`.
