# Overnight 2026-12-08

Both repos are on branch `overnight-2026-12-08`, one commit per change, nothing pushed.

## Done

### Benji window (benji-wrapper)
- **Switching conversations (left arrow, pick one):** no more flash. The list stays up while the
  conversation is drawn, then goes, with it already at the bottom. Before, the old conversation
  showed, then a bare banner, then the new one at the top, then a jump. About 0.4 s now, against
  about 1 s before (the old Claude Code now exits in the background).
- **Opening the list:** about 3 ms after the first time (it was 250 ms every time). Files are read
  only from where they were read last.
- **`benji -r` / `-c`:** BENJI covers the window while the conversation is drawn, so it no longer
  shows at the top and jumps.
- **Inside tmux:** frames are sent as synchronized updates, so tmux shows each one whole.
- **Idle CPU:** ticks twice a second instead of 12.5 times while nothing is happening.
- **Math:** LaTeX in replies shows as Unicode (ω₀ = 1/√(LC), 45°, V_CC). Copying a reply still
  gives the LaTeX.
- **Local tasks:** `--close-when-done` closes the window a minute after the task finishes.
- The 3 tests that were already failing (they read the real Benji chat log) pass now.

### Benji
- **Local tasks:** they close when done; `local_task_status` says how each one went and
  `reopen_local_task` opens one again. Explicitly asking for a local task never asks for
  confirmation. A request with a photo in Discord is offered as one.
- **Bug that lost Lab 6:** answering "Local task, sir?" with details ("save it in my OneDrive")
  dropped the offer silently, and Benji then said the task was running. Now Benji is told it
  didn't start, and starts it if the reply meant yes.
- **Discord images:** saved in `~/Pictures/Saved from Discord`, never sent to the API.
- **Feature ideas:** "could Benji do X?" gets a card in Jarvis todo (voice, Discord, the window).
- **`window_status`:** ask Benji how the Benji windows are doing.
- **Memory:** the Panel went from 1.3 GB to about 50 MB at rest (it now hands back Whisper's
  memory). Benji's own process is trimmed every 30 minutes (it crept from 1.8 to 2.3 GB).
- **OnQ:** reads MATLAB `.m` and other source files, which OnQ labels "unknown type".

## Still to do, and what each needs

1. **Lab 6 (ELEC 353), due Wed 11:59 pm:** it never started (see above). Start it with `/local` in
   Discord or "local task: ..." by voice.
2. **Close the old PCB lab report window(s):** they started before `--close-when-done` existed,
   so they won't close themselves.
3. **Merge `overnight-2026-12-08`** into your branches once you've looked it over.
4. **Lecture slides (.pptx) on OnQ:** Benji can't read them. It needs `python-pptx` in
   `~/benji/.venv`, which I wasn't allowed to install; the reader is a few lines once it's there.
5. **False wakes:** reports peaked on Nov 29–30 (4–5 a day). After the Nov 30 retrain, false
   wakes dropped to 1–3 a day, but missed wakes rose (2–3 a day on Dec 6–8). The thresholds are
   0.82 for "hey benji" and 0.6 for "benji". Rebalancing them belongs in the Panel's wake-tuning
   page, with your clips, not done blind overnight.
6. **"Wrapper knows when it's tmuxed and won't ask questions":** needs a decision. One reading:
   a window whose tmux session has no one attached behaves as unattended (questions get "use your
   judgement", permission prompts are refused after 2 minutes) until you attach again.
7. **Misheard alarms:** "Set a 7" and "set an alignment" before "Set an alarm for 745" (22:10
   tonight). Worth a "you misheard me" report each time, so the corrections page can learn them.
8. **Mac VM memory:** 4 GB is the largest single use of RAM. 3 GB is probably enough for
   Messages, but test it while you're around.
9. **Flaky tests in the window:** `test_keepitgoin_without_a_rate_limit_event` and
   `test_ctrl_x_s_works_whatever_has_focus` sometimes fail when the whole suite runs on a busy
   machine; they pass alone.
