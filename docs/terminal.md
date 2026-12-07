# Benji from a terminal

    benji                                     the Benji window (Claude Code, in blue, auto mode)
    benji -c                                  the window, continuing the last conversation here
    benji --mode default                      the window, asking before each tool as usual
    benji-grey                                the window in grey, without the big BENJI letters
    benji attach                              back to a window detached with /tmux (over ssh)
    benji what quizzes do I have next week    ask Benji something
    benji "what's on tomorrow?" -a

With nothing after it (or with the window's options: `-c`, `-r` to pick a conversation,
`--model`, `--plain`, `--colour red`, `--compact`, `-p "first prompt"`, `--help`), `benji` opens the Benji window: Claude
Code with a screen of its own, answering as Benji, in auto mode. It opens in the current folder.
On the Windows laptop, from your home folder (where a new terminal starts) it opens on hyde over
ssh, in your home folder there; from any other folder it runs on the laptop, in that folder (once
step 3 below is done). `benji --hyde` and `benji --here` pick one wherever you are, and
`benji attach` gets back to a window on hyde detached with /tmux. See "The Benji window" in the
README.

Anything else is a question: the reply is printed, and `-a` also has Benji say it out loud (on
hyde's speakers), as a short spoken reply. Questions go to the running Benji service
(deploy/ask.py over its local socket, see benji/alerts.py), so it has all its tools and
remembers your last few questions. Quote a question that has an apostrophe in it.

## On hyde

Already set up: `~/.bashrc` has the `benji` command (open a new terminal, or `source ~/.bashrc`);
`jarvis`, its old name, does the same.

Over ssh, the window runs in a tmux session of its own that you never see: type `/tmux` in it
to detach, and it keeps running on hyde (through a dropped connection too). `benji attach`
gets back to it; with several detached it lists them (folder, when started) to pick one.
`benji --no-tmux` opens a window without it.

## On the Windows laptop (PowerShell)

1. A key, so it doesn't ask for hyde's password every time. Skip `ssh-keygen` if you already
   have `~\.ssh\id_ed25519` (press Enter at each of its questions):

       ssh-keygen -t ed25519
       type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh nate@100.71.163.55 "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"

   (that asks for hyde's password one last time).

2. The `benji` command, added to your PowerShell profile:

       Set-ExecutionPolicy -Scope CurrentUser RemoteSigned -Force
       New-Item -Force -ItemType Directory (Split-Path $PROFILE) | Out-Null
       ssh nate@100.71.163.55 cat ~/benji/deploy/benji.ps1 | Add-Content $PROFILE
       . $PROFILE

   Then `benji what's the weather` works in any new PowerShell window (it asks hyde, so it needs
   Tailscale on; hyde is 100.71.163.55 there).

3. The Benji window on this laptop, so `benji` opens it here without ssh. It needs Claude Code
   (signed in) and Python 3.10+ on Windows first:

       irm https://claude.ai/install.ps1 | iex
       winget install Python.Python.3.12

   Open a new PowerShell, run `claude` once to sign in (the same account as on hyde), then:

       benji --update

   That copies the window from hyde into `%LOCALAPPDATA%\Benji` and gives it its own Python
   environment. Afterwards `benji` (and `-c`, `-r`, ...) from any folder but your home folder runs
   it on this laptop, on that folder's files and this laptop's Claude Code, with no Tailscale
   needed; the Benji MCP tools come along with your claude.ai account. From the home folder it
   opens on hyde over ssh (`benji --here` runs it on the laptop anyway), and `benji --update`
   again picks up changes made to the window on hyde.

   Set up before the window existed, or before Jarvis was renamed Benji? Run the
   `ssh ... | Add-Content $PROFILE` line and `. $PROFILE` again: the new `benji` replaces the old
   one, and `jarvis` becomes another name for it (`notepad $PROFILE` to delete the old copy, if
   you like). A window installed in `%LOCALAPPDATA%\Jarvis` is used from there until
   `%LOCALAPPDATA%\Benji` exists.

The window wants a terminal with 24-bit colour and the mouse (Windows Terminal has both). Hold
Shift while dragging to select text the terminal's own way; a plain drag selects inside the
window, and ctrl+c copies it. `\`+Enter or ctrl+j start a new line in a prompt (Alt+Enter is
Windows Terminal's full-screen key).

Shift+Enter starts a new line too, once Windows Terminal is told to send it as one: by itself it
sends a plain Enter, so the window can't tell the two apart (locally or over ssh). In Windows
Terminal, Settings (ctrl+,) > Open JSON file (bottom left), and add this to the `"actions"` list:

    { "command": { "action": "sendInput", "input": "\n" }, "keys": "shift+enter" },

Save, and it applies straight away. It sends what ctrl+j sends, in every tab, so Claude Code
gets a new line from Shift+Enter as well.
