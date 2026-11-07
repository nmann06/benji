# Instagram DMs in #jarvis

Each Instagram DM someone sends you is posted in #jarvis with who sent it and the whole
message, so you don't need the Instagram app (Instagram's own notifications leave the text out).
Photos, videos, voice messages, stickers, GIFs and shared reels/posts/stories show up as
`[photo]`, `[voice message]`, `[reel] <caption and link>` and so on. Set up 2026-11-07.

```
Instagram ──(one live connection, like instagram.com)── mautrix-instagram ── continuwuity ── jarvis/instagram.py ── #jarvis
                                                         bridge, 127.0.0.1:29330   Matrix server,     reads /sync      Discord post
                                                                                   127.0.0.1:8008
```

- **mautrix-instagram** (the [mautrix-meta](https://docs.mau.fi/bridges/go/meta/) bridge's
  Instagram build) logs in with your instagram.com cookies and keeps one connection open, the
  way the website does, so nothing polls. It puts each chat in a room on a local Matrix server.
- **continuwuity** is that Matrix server: a single binary, listening on 127.0.0.1 only, with
  federation and sign-ups off, so nothing outside hyde can reach it.
- **jarvis/instagram.py** runs inside Jarvis, logged in to that server as `@nate:hyde.local`.
  It waits on `/sync` and posts every new message someone else sent. Messages you send (from
  the app or anywhere else) come through as `@nate:hyde.local` (double puppeting), so they are
  skipped.

Posts are Discord only, never spoken, so nobody at home hears your DMs. Do not disturb only
stops *spoken* alerts, so it doesn't hold these back.

**Jarvis only reads.** It never sends a message into a chat, and it never sends read receipts
or typing. The bridge would pass those on to Instagram, and a read receipt would mark the chat
as seen. Apart from reading, it only does two things, both on hyde: it joins the rooms the
bridge invites it to, and the `login`/`status` commands below message the bridge bot in its own
room.

## What's where

| What | Where |
|---|---|
| Binaries | `~/.local/bin/continuwuity` (v26.9.1), `~/.local/bin/mautrix-instagram` (v26.10, from mautrix/meta release v0.2610.0) |
| Services (user, start at boot) | `deploy/continuwuity.service`, `deploy/mautrix-instagram.service`, symlinked into `~/.config/systemd/user/` |
| Matrix server config | `~/.config/continuwuity/continuwuity.toml` (`example.toml` beside it lists every option); database `~/.local/share/continuwuity/` |
| Bridge config (secrets, mode 600) | `~/.config/mautrix-instagram/config.yaml`, `registration.yaml` (the bridge's appservice), `doublepuppet.yaml` (the double-puppet appservice); database `~/.local/share/mautrix-instagram/mautrix-instagram.db` (holds the Instagram session) |
| Jarvis's Matrix login | `data/matrix.json` (homeserver, `@nate:hyde.local`, access token, password; gitignored) |
| Where Jarvis is up to | `data/instagram.json` (the `/sync` position, so a restart neither repeats nor misses messages) |

Both appservices are registered in the Matrix server's database, which was done once in
its admin room (`!admin appservices register`). If you ever change `registration.yaml`,
register it again: re-registering under the same ID replaces the old one.

## Logging in (first time, and whenever the cookies stop working)

1. **Turn on two-factor authentication on Instagram first** (Settings → Accounts Center →
   Password and security → Two-factor authentication). The bridge's docs say it lowers the
   chance that Meta flags the login as suspicious.
2. On a desktop browser (Chrome or Firefox), open a **private/incognito window** and go to
   instagram.com. Open DevTools (F12) **before** logging in, go to the **Network** tab, and type
   `graphql` in its filter box.
3. Log in to Instagram normally in that window.
4. Right-click any `graphql` request in the list → **Copy** → **Copy as cURL** (in Firefox:
   **Copy Value** → **Copy as cURL**). On Windows, pick **Copy as cURL (bash)**, not cmd or
   PowerShell. You now have a long `curl '...' -H ... -b '...'` command on the clipboard. It
   holds your session cookies, so **treat it like your password**.
5. **Close the private window. Don't click "Log out"**: logging out ends the session that the
   cookies belong to, and the bridge would be logged out with it. Just closing the window
   leaves the session alive.
6. On hyde (over SSH is fine), paste it into a file and hand it to the bridge:

   ```
   nano ~/ig-cookies.txt                 # paste, then Ctrl+O, Enter, Ctrl+X
   cd ~/jarvis && .venv/bin/python -m jarvis.instagram login ~/ig-cookies.txt
   rm ~/ig-cookies.txt
   ```

   It prints what the bridge says. You want `Successfully logged in as ...`. The bridge then
   makes rooms for your recent chats; their old messages aren't posted.

   Instead of the cURL, the file can hold the five cookies as JSON, copied one by one from
   DevTools → **Application** (Firefox: **Storage**) → **Cookies** → `https://www.instagram.com`:
   `{"sessionid": "...", "csrftoken": "...", "mid": "...", "ig_did": "...", "ds_user_id": "..."}`.
   (Don't use a file somewhere under ~/jarvis, so it can't end up in git.)

7. Jarvis must be running the Instagram code for posts to appear (it was added 2026-11-07;
   `systemctl --user restart jarvis` once if Jarvis hasn't been restarted since). Check with
   `journalctl --user -u jarvis | grep instagram`, which should show `listening as @nate:hyde.local`.

When the cookies expire, or Meta logs the session out, repeat steps 2–6. If the bridge still
has the old login, the new one replaces it for the same account.

## Is it working? Did Meta block it?

- `cd ~/jarvis && .venv/bin/python -m jarvis.instagram status` asks the bridge for its logins
  and their state (`CONNECTED` when all is well), or says `You're not logged in`.
- If the connection breaks, the bridge says so in its room and Jarvis posts it in #jarvis, for
  example `⚠️ Instagram bridge: BAD_CREDENTIALS: ...`. `BAD_CREDENTIALS` means the session is
  gone: the cookies expired, someone logged that session out, or Meta wants you to confirm
  it's you. When it recovers, Jarvis posts `✅ Instagram is connected again`. Short network
  blips are only reported if they last more than 3 minutes.
- **A Meta block** looks like this: `BAD_CREDENTIALS` (often mentioning a checkpoint or
  challenge), and the next time you open the Instagram app it asks you to confirm suspicious
  activity, complete a captcha, add a phone number or change your password. Do what it asks
  in the app first, then log the bridge in again with fresh cookies (above). If it keeps
  happening, stop the bridge (below) rather than fighting it.
- In Instagram → Accounts Center → Password and security → **Where you're logged in**, the
  bridge shows up as a web browser session from your home connection (which browser it
  claims to be depends on the bridge's built-in user agent).
- Logs: `journalctl --user -u mautrix-instagram -n 100` (bridge), `journalctl --user -u continuwuity -n 50`
  (Matrix server), `journalctl --user -u jarvis | grep instagram` (Jarvis's side). If the
  Matrix server stops answering for 10 minutes, Jarvis posts that DM notifications are down.
- `.venv/bin/python -m jarvis.instagram watch` prints new DMs in the terminal as they arrive,
  without posting them (handy for testing; Jarvis keeps posting as usual).

## Stopping it

- **Pause** (the login is kept; start again later with `start`):
  `systemctl --user stop mautrix-instagram`
- **Off for good, including after reboots:**
  `systemctl --user disable --now mautrix-instagram continuwuity`
- **End the Instagram session itself**, so the cookies are useless even if copied: Instagram →
  Accounts Center → Password and security → Where you're logged in → remove the bridge's
  browser session (the one from home that isn't your phone). (Or send the bridge bot `logout <login ID>`: the login ID is in `status`.)
- **Remove everything:** do the two steps above, then delete `~/.local/bin/{continuwuity,mautrix-instagram}`,
  `~/.config/{continuwuity,mautrix-instagram}`, `~/.local/share/{continuwuity,mautrix-instagram}`,
  `~/.config/systemd/user/{continuwuity,mautrix-instagram}.service` and `data/{matrix,instagram}.json`.
  Without `data/matrix.json`, Jarvis skips the listener.

## Notes

- Updates: new bridge builds are at github.com/mautrix/meta/releases (`mautrix-instagram-amd64`,
  checked against `sha256sums.txt`), new Matrix server builds at
  forgejo.ellis.link/continuwuation/continuwuity/releases (`conduwuit-linux-static-amd64`).
  To update, stop the service, replace the binary in `~/.local/bin`, and start it again.
- Typing notifications are turned off in the bridge (`disable_typing`): they cost two extra
  connections to Instagram and Jarvis has no use for them. Backfill of old messages is off.
- Being connected like the website may show you as "Active now" to people while the bridge
  is running, as instagram.com does (not checked). Turn off Activity Status in Instagram's
  settings if you don't want that.
- The bridge also offers `login android` / `login instagram-password` (username and password).
  We use cookies on purpose: one session that looks like the website.
