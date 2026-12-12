# Benji Panel: architecture and API

The Benji Panel is the desktop app for setting up, configuring and improving Benji.

## Parts

| Part | Where | What it does |
|---|---|---|
| Voice hooks | `benji/events.py`, small calls in `benji/voice.py` and `benji/wakeword.py` | Publish voice state and keep the last 30 s of mic audio in memory, inside the Benji process |
| Panel server | `benji/panel/` (aiohttp), run with `python -m benji.panel`, unit `deploy/benji-panel.service` | HTTP API and web UI. A separate process from Benji, so it works while Benji is down or unconfigured |
| Integrations | `benji/integrations.py` | Each API's setup instructions, keys and read-only connection test |
| Web UI | `app/web/` (plain HTML, CSS and JS, no build step), served by the panel server at `/` | Every page |
| Desktop app | `app/benji_panel/` (PySide6) | Linux and Windows window showing the web UI, tray icon, floating light, connection dialog |

Benji needs Linux and an NVIDIA GPU, so the panel server only runs on the Benji machine. The
Windows app is the same desktop app connecting to that machine over Tailscale.

## Network and auth

- Listens on `127.0.0.1` and the machine's Tailscale IP (if any), port `PANEL_PORT` (default 8767).
  Never `0.0.0.0`, never behind Tailscale Funnel.
- Token: `data/panel-token`, mode 600, created at first start with `secrets.token_urlsafe(32)`.
- Every route except `/login` needs the token, as either `Authorization: Bearer <token>` or the
  `panel` cookie (HttpOnly, SameSite=Strict). Otherwise 401. Compare with `hmac.compare_digest`.
- `GET /login?token=...` sets the cookie and redirects to `/`.
- State-changing requests must be POST with `Content-Type: application/json`.
- The desktop app on the Benji machine reads the token file. Elsewhere the owner pastes it once
  and it's stored in the OS user's config directory with user-only permissions.

## Errors

Failures are JSON with a non-2xx status: `{"error": "what went wrong, in plain words"}`.

## Secrets

The API never returns a secret's value, only whether it is set. Secret values are never logged,
and never included in reports or in `/api/logs` responses knowingly (log lines are passed through
a filter that masks the current values of all secret settings).

## Routes

### Status and light

`GET /api/status`

```json
{"service": "active|inactive|failed|unknown", "hooks_live": true, "hooks_reason": null,
 "state": "idle", "muted": false, "version": "git short hash", "restart_needed": false}
```

`hooks_reason` says why the hooks aren't live, and only a `needs_restart` wants a restart: `null`
(they are), `needs_restart` (the running Benji predates them), `voice_off` (`VOICE_ENABLED=off`:
a restart won't help), `starting` (started under 2 minutes ago, still loading) or `down` (the
service isn't active).

`hooks_live` is false when the running Benji has no voice hooks yet (it predates them, or it's
down). `state` is then `"unknown"`, and the UI must say that Benji needs a restart for the light
and audio capture to work, rather than showing a plain idle light.

`GET /api/events`: server-sent events, one JSON object per `data:` line:

```json
{"type": "state", "state": "idle|listening|thinking|speaking|unknown", "t": 1793500000.0}
{"type": "level", "rms": 0.03, "peak": 0.2, "wake_score": 0.01, "wake_phrase": "hey_benji", "t": 1793500000.0}
{"type": "hooks", "live": true, "t": 1793500000.0}
```

`level` arrives about 10 times a second while the hooks are live. A comment line every 15 s keeps
the connection alive.

Light meanings: `listening` is the owner talking to Benji (the light is on, amber). `speaking` is
blue, `thinking` is a slow amber pulse, `idle` is off, `unknown` is grey with a hollow centre.

### Settings

- `GET /api/settings`: `benji.settings.listing()` as is.
- `POST /api/settings` `{"key": "...", "value": "..."}`: `benji.settings.set_setting`, returns
  `{"message": "...", "restart": true}`. A ValueError is a 400.
- `POST /api/secrets` `{"key": "...", "value": "..."}`: writes one secret to `.env`, returns
  `{"message": "...", "restart": true}`. Only keys listed as secrets in `benji.settings`.

### Service

- `POST /api/service` `{"action": "start|stop|restart"}`: `systemctl --user <action> benji`.
  Returns `{"message": "..."}`. The UI confirms stop and restart first. Start and restart first
  check that Benji can load `.env`; if not, a 400 names the setting (never its value) and Benji
  is left as it is.
- `POST /api/mute` `{"muted": true}`: mic mute. Returns `{"muted": true}`, or 409 when hooks aren't
  live. Alarms still ring while muted.
- `GET /api/logs?lines=200`: `{"lines": ["..."]}` from `journalctl --user -u benji`, secrets masked.
- `GET /api/logs/stream`: server-sent events, `{"line": "..."}`.

### Setup

- `GET /api/integrations`:

```json
{"integrations": [{"id": "anthropic", "name": "Claude (Anthropic)", "required": true,
  "summary": "one line", "steps": ["markdown step", "..."],
  "fields": [{"key": "ANTHROPIC_API_KEY", "label": "API key", "secret": true, "set": true,
              "value": null, "help": "where to find it"}],
  "login": {"label": "Sign in", "command": ["python", "-m", "..."]},
  "configured": true, "testable": true}]}
```

  `login` is null when no sign-in command is needed.
- `POST /api/integrations/<id>/test`: `{"ok": true, "message": "..."}`. Read-only against the
  service, with a 15 s limit. A failed test is still 200 with `ok: false`.
- `POST /api/integrations/<id>/login`: runs the sign-in command in the background and returns
  `{"job": "id"}`.
- `GET /api/jobs/<id>`: `{"running": true, "output": "...", "exit": null}`.
- `GET /api/checks`: machine checks for the setup page:
  `{"checks": [{"id": "gpu", "name": "NVIDIA GPU", "ok": true, "detail": "...", "fix": "..."}]}`
  covering the Python venv, GPU, models, mic, speaker, echo cancel, and the systemd service.

### Improve

`POST /api/reports` `{"kind": "...", "note": "optional free text"}`, where kind is one of:

| kind | Button |
|---|---|
| `stopped_unprompted` | Benji stopped without me saying stop |
| `missed_wake` | I said Hey Benji and it didn't wake |
| `false_wake` | It woke by itself |
| `misheard` | It misheard me |
| `missed_stop` | It didn't stop when I said stop |
| `wrong_answer` | It said the wrong thing |

Takes effect the moment the button is pressed. Saves `data/reports/<id>/meta.json`, plus
`audio.wav` when the hooks are live. Returns the report. Recent context comes from the voice hooks
(last wake scores, stop-detection results, state changes), `data/exchanges.jsonl` and
`data/latency.jsonl`. `turns` holds up to the last 5 voice turns from the 15 minutes before the
report, oldest first (what was heard, Benji's reply, the outcome). `prompt` is what the owner said
for a spoken report, and null for a button press.

```json
{"id": "20261101-071502-missed_wake", "kind": "missed_wake", "t": 1793500000.0, "note": "",
 "has_audio": true, "context": {"peak_wake_score": 0.31, "threshold": 0.5,
 "states": [], "stop_events": [], "last_exchange": {},
 "turns": [{"time": "2026-11-01T07:14:58", "heard": "what's the weather", "reply": "Four degrees.",
            "outcome": "answered", "age_s": 4.0}], "prompt": null},
 "suggestion": {"text": "Your wake word scored 0.31 and needs 0.5. Lower sensitivity to 0.28?",
                "key": "WAKE_THRESHOLD", "value": "0.28"},
 "status": "open"}
```

`suggestion` is null when there's nothing to change. `key` and `value` are null for advice with
nothing to apply. A suggestion only ever changes a setting when the owner presses Apply; nothing
changes by itself.

The same reports can be made by voice (`benji.voice.report_request`): "Hey Benji, false wake",
"missed wake", "you misheard me", "you didn't stop", "I didn't say stop", "wrong answer" and
similar. Benji saves the report inside its own process, with what it heard as the note, says
"Noted." and ends the conversation. A spoken `missed_wake` leaves out the wake that finally worked.

- `GET /api/reports`: `{"reports": [...]}`, newest first.
- `GET /api/reports/<id>/audio`: the WAV.
- `POST /api/reports/<id>/apply`: applies the suggestion through `set_setting`, returns
  `{"message": "...", "restart": true}`.
- `POST /api/reports/<id>/status` `{"status": "open|fixed|dismissed"}`.
- `POST /api/reports/<id>/notes` `{"text": "..."}`: adds a note to a saved report (the owner's,
  any time after the press); returns the report, whose `notes` is `[{"t": 1793500000.0, "text": "..."}]`,
  oldest first (missing on a report with none). `note` stays what was typed or said at the press.
- `DELETE /api/reports/<id>/notes/<n>`: removes the n-th added note (from 0); returns the report.
- `DELETE /api/reports/<id>`: deletes the report and its audio.

What the owner actually said, on misheard and wrong-answer reports (`benji/panel/corrections.py`):
- `POST /api/reports/<id>/corrections` `{"turn": 1, "said": "Benji, false wake"}`: turn is the
  index in the report's `context.turns`. Returns the report, whose `corrections` is
  `[{"turn": 1, "heard": "...", "said": "...", "t": ..., "clip_seconds": 1.8}]` (or
  `"clip_problem": "why there's no clip"` instead of `clip_seconds`). Also kept in
  `data/stt-fixes.json`, which outlives the report, and, with the turn cut out of the audio
  (found by transcribing the 30 s with small.en on the CPU, a few seconds), in
  `data/stt-dataset/` (`clips/*.wav` and `metadata.jsonl`: `file_name`, `text`, `heard`, ...).
- `DELETE /api/reports/<id>/corrections/<turn>`: takes one back everywhere; returns the report.
- `GET /api/stt`: `{"fixes": [{"kind": "whole|phrase", "heard": "missed week", "said": "missed
  wake", "count": 1}], "hotwords": ["Hyde"], "corrections": 4, "dataset": {"clips": 3, "seconds":
  5.6, "folder": "...", "worth_trying": 300}}`. Benji (`benji/stt_fixes.py`) applies the fixes to
  every voice transcript and passes the hotwords to Whisper, reading the file again when it changes.
- `POST /api/stt/remove` `{"kind": "whole|phrase|hotword", "heard": "..."}`: stops one applying
  (for good: corrections made later don't bring it back); returns what `GET /api/stt` does.

### Wake word

The Wake word page: the owner's own clips of the wake words, recorded from the Benji machine's
mic through the voice hooks (so it works from a browser anywhere, with no browser mic access),
the Benji phrases' thresholds, and retraining. Phrases: `hey_benji`, `benji`, and `not_wake`
(near-misses and normal talk).

- `GET /api/wake`:

```json
{"phrases": [{"id": "hey_benji", "label": "Hey Benji", "target": 50, "wake": true, "count": 12,
              "threshold": {"value": 0.5, "effective": 0.5, "pinned": false, "default": 0.5},
              "model": {"installed": true, "t": 1793500000.0, "previous": true}},
             {"id": "not_wake", "label": "Not the wake word", "target": 30, "wake": false,
              "count": 3}],
 "clips": [{"phrase": "hey_benji", "id": "20261127-091502", "t": 1793500000.0, "seconds": 1.4,
            "scores": {"hey_benji": 0.91, "benji": 0.42, "hey_jarvis": 0.01}}],
 "hey_jarvis_threshold": 0.5, "live": true, "muted": false, "recording": null,
 "retrain": {"available": true, "command": "/home/.../benji-wakeword/retrain", "running": false,
             "phrases": [], "current": null, "started": null, "ended": null,
             "results": [{"phrase": "benji", "exit": 0, "summary": {}}],
             "lines": ["last 200 output lines"], "report": {}}}
```

  `threshold` and `model` are only on `hey_benji` and `benji`. `pinned`: a
  `WAKE_THRESHOLD_<PHRASE>` setting in `.env` overrides the file. `effective` is what Benji uses
  (bare Benji never below Hey Benji). `scores` are the models' highest scores while the clip was
  recorded. `report` is `~/benji-wakeword/reports/latest.json` (null if none); `summary` is the
  JSON last line the trainer printed.
- `POST /api/wake/record` `{"phrase": "hey_benji"}`: records one clip and answers when it's saved
  (`{"clip": {...}}`, as in `clips`). The voice process keeps the mic blocks from the start
  (benji.events `record` command, which also holds off every wake and silent listener until a
  second after it ends). It ends after 0.8 s of quiet once speech has started, at 8 s, or on
  `/api/wake/record/stop`; the clip is trimmed to the speech plus 0.3 s before and 0.4 s after
  and saved as 16 kHz mono int16 `data/wake-clips/<phrase>/<id>.wav` (with `<id>.json`: when,
  scores). 409 if the hooks aren't live, the mic is muted, or a recording is under way; 422 if
  no speech was heard (nothing saved).
- `POST /api/wake/record/stop`: ends the recording now (409 if none).
- `GET /api/wake/clips/<phrase>/<id>/audio`: the WAV. `DELETE /api/wake/clips/<phrase>/<id>`.
- `POST /api/wake/threshold` `{"phrase": "benji", "value": 0.85}`: writes
  `models/wakeword/thresholds.json` (0.05 to 0.99; `hey_benji` or `benji` only). Benji picks it
  up within a few seconds, no restart. Returns `{"thresholds": {...}}` as in `threshold`.
- `POST /api/wake/retrain` `{"phrase": "hey_benji|benji|all"}`: runs
  `~/benji-wakeword/retrain --phrase <phrase>` in the background (`all`: one after the other) and
  returns `{"phrases": [...]}`. One at a time: 409 while one runs; 503 if the trainer isn't
  installed. The trainer installs a model only if it isn't worse, and Benji loads it by itself.
  A retrain belongs to the panel process: restarting the panel stops it.
- `GET /api/wake/retrain/stream`: server-sent events: `{"type": "state", ...}` (the `retrain`
  object with all output so far), then `{"type": "line", "line": "..."}` per output line, then
  `{"type": "done", ...}` (the `retrain` object, without lines). Ends at once if none is running.

Thresholds and training data from wake reports (`benji/panel/wake_tuning.py`, shown on the
Improve page):

- `GET /api/wake/tuning`: the latest result, without working anything out (that's only done
  when the owner presses the Improve page's button, `POST /api/wake/tuning/run`):

```json
{"running": false, "step": null, "error": null, "finished": 1796300000.0, "stale": false,
 "result": {"cost": 3.0, "floors": {"hey_benji": 0.5, "benji": 0.6},
            "suggested": {"hey_benji": 0.96, "benji": 0.96}, "note": null,
            "phrases": {"hey_benji": {"clips": 43, "cuts": 3, "woke_now": 32, "woke_suggested": 30,
                                      "current": 0.82, "effective": 0.82, "pinned": false},
                        "benji": {"...": "the same"},
                        "not_wake": {"clips": 0, "cuts": 34, "woke_now": 7, "woke_suggested": 2}}},
 "cuts": [{"id": "20261201-114221-false_wake-cut1", "report": "20261201-114221-false_wake",
           "kind": "false_wake", "t": 1796211741.0, "role": "negative", "label": "not_wake",
           "start": 18.39, "end": 20.59, "phrase": "benji", "score": 0.91, "source": "model",
           "heard": "C7. KG7.", "flag": null, "use": true,
           "scores": {"hey_benji": 0.0014, "benji": 0.9949}}],
 "problems": {"20261204-170748-false_wake": "The wake was 35 s before the report, ..."}}
```

  The first run listens to each false_wake and missed_wake report once with Whisper (`small.en`
  on the CPU, a few seconds each) and cuts out what to train on: for a false wake, the 2.2 s up
  to where the wake fired (a negative, `not_wake`); for a missed wake, each "Hey Benji" or
  "Benji" said before the wake that worked that no wake fired on (a positive for that phrase).
  Cuts are `data/wake-cuts/<label>/<id>.wav` with `<id>.json` (above, without `scores`), which
  `~/benji-wakeword/retrain` uses as extra clips; `data/wake-cuts/index.json` keeps what Whisper
  heard, `problems` and the toggles. Every clip and cut in use is then scored again with the
  models installed now, and `suggested` is the pair that best separates them: `woke_*` count the
  recordings that would wake Benji at the thresholds in effect now and at `suggested`. `result`
  is null until the first run ends; `suggested` is null (with `note`) without enough recordings.
  A cut whose `flag` is set (Whisper heard a wake word in a false wake) starts with `use` false.
  The latest result is kept in `data/wake-cuts/tuning.json`, so a panel restart doesn't lose it;
  `stale` is true when a clip, cut, toggle, wake report or model has changed since it.
- `POST /api/wake/tuning/run`: starts a run in the background (cutting any new wake reports,
  then scoring everything) unless one is going, and answers at once as `GET` does.
- `POST /api/wake/tuning/apply`: writes `suggested` to `thresholds.json` as
  `/api/wake/threshold` does; returns `{"thresholds": {...}}`. 409 while it's working or before
  there's a suggestion; a `stale` one can still be applied.
- `GET /api/wake/cuts/<id>/audio`: the cut's WAV. `POST /api/wake/cuts/<id>` `{"use": false}`:
  leaves it out of the thresholds and training (or back in), from the next run; returns
  `{"cut": {...}}`.

The voice hooks' wake fields name the phrase: `level` messages carry `wake_phrase` (the phrase
nearest firing), a report's context has `peak_wake_phrase` and `thresholds`, and each of its
`wakes` has `phrase`, `threshold` and `source` (`model`, or `vosk` for the stand-in used while a
Benji model is missing). Suggestions for the Benji phrases point at this page's sliders rather
than a setting.

### Stats

`GET /api/stats?days=14`:

```json
{"days": [{"date": "2026-11-01", "wakes": 12, "turns": 10, "reports": {"missed_wake": 1},
           "latency_ms_p50": 1700, "latency_ms_p90": 3100}],
 "summary": {"wakes": 80, "turns": 70, "latency_ms_p50": 1700, "latency_ms_p90": 3200}}
```

Built from `data/latency.jsonl` and `data/reports/`.

`GET /api/power?days=14`: hyde's electricity use (`benji/panel/power.py`).

```json
{"now": {"t": 1796147463.2, "cpu": 9.5, "gpu": 14.2, "rest": 6.0, "chg": 0.0, "system": 29.7,
         "wall": 33.8, "ac": true, "measured": false, "screen": false,
         "battery": {"status": "Full", "percent": 100, "watts": 0.0, "ac": true},
         "sensors": {"cpu": true, "gpu": true}},
 "days": [{"date": "2026-12-01", "kwh": 0.42, "cost": 0.05, "coverage": 0.53,
           "parts_kwh": {"cpu": 0.12, "gpu": 0.2, "rest": 0.1, "chg": 0.0}}],
 "recent": [{"t": 1796061600, "wall": 34.1, "cpu": 9.8, "gpu": 14.1}, {"t": 1796062500}],
 "summary": {"kwh": 0.42, "cost": 0.05, "hours": 12.7, "avg_w": 33.1, "cost_per_month": 2.87,
             "kwh_per_month": 24.2},
 "config": {"prices": {"off": 9.1, "mid": 14.6, "on": 18.9}, "base_w": 6.0, "screen_w": 4.0,
            "efficiency": 0.88, "base_source": "default", "base_measured_at": null},
 "period": "mid"}
```

Watts, kWh and dollars. `now` is null when the sampler hasn't read anything in the last 30 s.
`recent` is the last 24 h in quarter hours (no `wall` where nothing was recorded). The panel
samples every 10 s and keeps each minute's average in `data/power/YYYY-MM-DD.jsonl`.

`POST /api/power/config` with any of `{"off", "mid", "on"}` (¢/kWh), `base_w`, `screen_w` (W) and
`efficiency` (0.5 to 1) returns `{"config": {...}}`.

### Health

`GET /api/health`: the last scan's results (`benji/health.py`, saved in `data/health.json`), and
whether this panel is scanning right now.

```json
{"saved": {"t": 1796612400.5, "took": 2.3,
           "results": [{"id": "benji.service", "group": "Services", "name": "Benji",
                        "status": "ok", "detail": "Running: ...", "fix": ""},
                       {"id": "device-laptop", "group": "Devices", "name": "laptop",
                        "status": "info", "detail": "Online.", "fix": "", "online": true}]},
 "scanning": false, "every": 600}
```

`saved` is null before the first scan. `status` is `ok`, `down`, `off` (not set up, or switched
off on purpose: not a fault) or `info` (other devices on Tailscale). Groups, in order: Benji,
Services, Connections, This machine, Devices. `fix` is set for down ones. Benji scans every
`every` seconds by itself, and posts in #benji when a check is down two scans in a row and again
when it's back.

`POST /api/health/scan`: runs every check now (each within 25 s; one slower than that is down)
and returns the same shape with the new results. Asked while a scan is running, it waits for that
one.

The panel also watches Benji itself, since Benji can't say it's down: a minute after it starts and
then every 10 minutes it looks at the Benji service, the background loop's heartbeat and the
Discord bot (`benji.health.watch`), and posts "Benji is down" in #benji (two looks in a row, once
an outage) and "Benji is back", through Discord's HTTP API (as `tests/discord_ping.py`). Where it
got to is kept in `data/health-watch.json`. Benji's own scans leave those three to it.

## Pages

1. **Home**: big light, service status and buttons, mic meter, mute, restart banner.
2. **Setup**: machine checks, then each integration's instructions, fields, sign-in and Test button.
3. **Settings**: every setting from `/api/settings` by category, with Restart when needed.
4. **Improve**: the six report buttons, large and pressable mid-conversation; reports listed below
   with audio player, context, suggestion and Apply. Misheard reports have a "What I actually
   said" box; the speech recognition fixes in effect, and the fine-tuning data's size, are below.
5. **Wake word**: clip counts per phrase against a target, Record (with tips), the clips with
   playback and delete, each model's state and threshold slider, Retrain with live output and
   the latest report.
6. **Stats**: charts from `/api/stats`.
7. **Power**: hyde's electricity use and cost from `/api/power`, and the prices.
8. **Health**: everything Benji depends on, up or down, from `/api/health`, with Scan now.
9. **Logs**: live log viewer.

## Audio privacy

The 30 s mic buffer lives in the Benji process's memory and is overwritten continuously. Audio
reaches disk only when a report button is pressed or a clip is recorded on the Wake word page. A
correction on a report copies that turn's audio into `data/stt-dataset/`, kept until the
correction is taken back (deleting the report doesn't delete it).
Reports and clips stay in `data/` (gitignored) and can be deleted from the Improve and Wake word
pages.
