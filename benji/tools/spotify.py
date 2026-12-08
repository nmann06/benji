"""Spotify: what's playing, play something, pause/skip/volume, and which device plays it.

Uses the Spotify Web API, which controls whatever device is running Spotify (your phone, the
desktop app, a speaker); controlling playback needs Spotify Premium. One-time setup (README):
make an app at developer.spotify.com, put its client ID in .env as SPOTIFY_CLIENT_ID, then
    .venv/bin/python -m benji.tools.spotify login
and open the link it prints (on a phone is fine). The token is kept in data/spotify-token.json
and renews itself.
"""

import base64
import hashlib
import json
import logging
import re
import secrets
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from benji import config
from benji.tools import tool

API = "https://api.spotify.com/v1"
ACCOUNTS = "https://accounts.spotify.com"
# Spotify only allows plain http for a loopback IP, not "localhost".
REDIRECT = "http://127.0.0.1:8767/callback"
SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing playlist-read-private"
TOKEN_FILE = config.ROOT / "data" / "spotify-token.json"

_lock = threading.Lock()
log = logging.getLogger("benji.spotify")


def _save(token):
    TOKEN_FILE.parent.mkdir(exist_ok=True)
    TOKEN_FILE.touch(mode=0o600)
    TOKEN_FILE.write_text(json.dumps(token))


def _token():
    """A valid access token, renewed when it is about to expire."""
    if not config.SPOTIFY_CLIENT_ID:
        raise RuntimeError("Spotify isn't set up yet (SPOTIFY_CLIENT_ID in .env, then "
                           "python -m benji.tools.spotify login)")
    with _lock:
        try:
            token = json.loads(TOKEN_FILE.read_text())
        except FileNotFoundError:
            raise RuntimeError("Spotify isn't signed in yet (python -m benji.tools.spotify login)")
        if token["expires_at"] - time.time() < 60:
            r = requests.post(f"{ACCOUNTS}/api/token", timeout=10, data={
                "grant_type": "refresh_token", "refresh_token": token["refresh_token"],
                "client_id": config.SPOTIFY_CLIENT_ID})
            r.raise_for_status()
            new = r.json()
            token.update(access_token=new["access_token"],
                         expires_at=time.time() + new["expires_in"],
                         refresh_token=new.get("refresh_token", token["refresh_token"]))
            _save(token)
        return token["access_token"]


def _call(method, path, timeout=10, **kwargs):
    for attempt in range(2):  # Spotify's own hiccups (502, 503, 504) usually pass at once
        r = requests.request(method, API + path, timeout=timeout,
                             headers={"Authorization": f"Bearer {_token()}"}, **kwargs)
        if r.status_code not in (502, 503, 504):
            break
        time.sleep(0.5)
    if r.status_code == 204 or not r.content:
        return None
    if r.status_code >= 400:
        try:
            reason = r.json()["error"]
            reason = reason.get("reason") or reason.get("message")
        except (ValueError, KeyError, AttributeError):
            reason = r.text[:200]
        raise RuntimeError({"PREMIUM_REQUIRED": "Controlling playback needs Spotify Premium",
                            "NO_ACTIVE_DEVICE": "No device is playing Spotify: open Spotify "
                            "somewhere (phone, laptop, speaker) first"}.get(reason, f"Spotify: {reason}"))
    try:
        return r.json()
    except ValueError:  # pause/play sometimes answer 200 with a non-JSON body
        return None


def _describe(item):
    if not item:
        return None
    artists = ", ".join(a["name"] for a in item.get("artists", [])) or item.get("show", {}).get("name", "")
    return f"{item['name']}" + (f" by {artists}" if artists else "")


def _minutes(ms):
    return f"{ms // 60000}:{ms // 1000 % 60:02d}"


@tool("What Spotify is playing now, and on which device.")
def spotify_now_playing():
    state = _call("GET", "/me/player", params={"additional_types": "episode"})
    if not state:
        return "Nothing is playing on Spotify."
    item = state.get("item")
    return {"playing": state["is_playing"], "track": _describe(item),
            "album": (item or {}).get("album", {}).get("name"),
            "position": f"{_minutes(state.get('progress_ms') or 0)} of {_minutes((item or {}).get('duration_ms') or 0)}",
            "device": state["device"]["name"], "volume": state["device"].get("volume_percent"),
            "shuffle": state.get("shuffle_state")}


def _own_speaker(name):
    """Whether a device called name is Benji's own speaker: SPOTIFY_SPEAKER, or Jarvis, the
    name Soloist had before the rename, while it still has it."""
    names = {config.SPOTIFY_SPEAKER.lower()}
    if names == {"benji"}:
        names.add("jarvis")
    return name.lower() in names


def _device(name):
    """The id of the device whose name contains name, or None for the active device. With no
    name, Benji's own speaker (Soloist); if that isn't running, the active device, or with
    nothing active the first available one, so "play X" still works."""
    devices = (_call("GET", "/me/player/devices") or {}).get("devices", [])
    if name:
        for d in devices:
            if name.lower() in d["name"].lower():
                return d["id"]
        raise RuntimeError(f"No Spotify device called {name!r}. Devices: "
                           + (", ".join(d["name"] for d in devices) or "none open"))
    for d in devices:
        if _own_speaker(d["name"]):
            return None if d["is_active"] else d["id"]
    if any(d["is_active"] for d in devices):
        return None
    if devices:
        return devices[0]["id"]
    raise RuntimeError("No device is running Spotify: open it on your phone or laptop first")


# The owner's playlists whose names speech-to-text can't spell, and the real name. "Dunn nuh nun
# nuh" comes out as "Dun-Nun-Nun-Nun", "Dan Nan Nan Nan", "da na na na", "Dun-na-nun-na"...
_HEARD_PLAYLISTS = [(re.compile(r"\bd[aou]n*e?h?(?:[\s,-]+n[aou]n*h?){2,}\b", re.I), "Dunn nuh nun nuh")]


def fix_playlists(text):
    """'Play Dan Nan Nan Nan' as heard -> 'Play Dunn nuh nun nuh', the playlist's real name."""
    for heard, name in _HEARD_PLAYLISTS:
        text = heard.sub(name, text)
    return text


def _plain(name):
    words = re.sub(r"[^a-z0-9 ]", " ", name.lower()).split()
    return " ".join(w for w in words if w not in ("my", "the", "playlist"))


def _own_playlist(query):
    """The owner's saved playlist called query (case, punctuation, 'my' and 'playlist' aside), or
    None. Spotify's search ranks public playlists first and often misses private ones."""
    want = _plain(query)
    page = _call("GET", "/me/playlists", params={"limit": 50})
    while page:
        for p in page["items"]:
            if p and _plain(p["name"]) == want:
                return p
        page = page["next"] and _call("GET", page["next"][len(API):])
    return None


@tool("Play something on Spotify: search for it and start the best match. An empty query "
      "resumes whatever was playing. The owner's own playlists are found by name first.",
      query={"type": "string", "description": "What to play, e.g. 'Mt. Joy', 'Bohemian Rhapsody', "
             "'my workout playlist'; empty to resume"},
      kind={"type": "string", "enum": ["track", "album", "artist", "playlist"],
            "description": "What the query names"},
      device={"type": "string", "description": "Device name to play on, only if the owner names "
              "one (e.g. 'my laptop'); empty plays out of Benji's own speaker"})
def spotify_play(query, kind, device):
    _forget_remote_pause()  # the owner's own say on the music: don't resume what was paused for them
    device_id = _device(device)
    params = {"device_id": device_id} if device_id else {}
    if not query.strip():
        _call("PUT", "/me/player/play", params=params)
        return "Resumed."
    query = fix_playlists(query)
    if any(_plain(query) == _plain(name) for _, name in _HEARD_PLAYLISTS):
        kind = "playlist"
    item = _own_playlist(query) if kind == "playlist" else None
    if not item:
        found = _call("GET", "/search", params={"q": query, "type": kind, "limit": 1})
        items = [i for i in found[kind + "s"]["items"] if i]
        if not items:
            return f"Nothing on Spotify matches {query!r} as a {kind}."
        item = items[0]
    body = {"uris": [item["uri"]]} if kind == "track" else {"context_uri": item["uri"]}
    _call("PUT", "/me/player/play", params=params, json=body)
    what = _describe(item) if kind in ("track", "album") else item["name"]
    return f"Playing the {kind} {what}."


VOLUME_STEP = 15  # "Spotify volume up/down"


@tool("Control Spotify playback: pause, resume, skip to the next or previous track, change "
      "Spotify's own volume, or turn shuffle on or off. Spotify's volume changes only the music, "
      "not Benji's voice: use it whenever the owner names the music or Spotify ('Spotify volume "
      "up', 'music up', 'turn the music down', 'music to 30'). "
      "Plain 'volume up' or 'louder' is speaker_volume (Benji and the music together).",
      action={"type": "string", "enum": ["pause", "resume", "next", "previous", "volume",
                                         "volume up", "volume down", "shuffle on", "shuffle off"]},
      volume_percent={"type": "integer", "minimum": 0, "maximum": 100,
                      "description": "For action volume; otherwise anything"})
def spotify_control(action, volume_percent):
    if not action.startswith("volume") and _forget_remote_pause() and action == "pause":
        return "Paused."  # already, by the wake word; it now stays that way
    if action == "pause":
        _call("PUT", "/me/player/pause")
    elif action == "resume":
        _call("PUT", "/me/player/play")
    elif action in ("next", "previous"):
        _call("POST", f"/me/player/{action}")
    elif action == "volume":
        _call("PUT", "/me/player/volume", params={"volume_percent": volume_percent})
        return f"Spotify volume {volume_percent}%."
    elif action in ("volume up", "volume down"):
        now = ((_call("GET", "/me/player") or {}).get("device") or {}).get("volume_percent")
        if now is None:
            raise RuntimeError("Nothing is playing on Spotify, so there's no volume to change")
        new = max(0, min(100, now + (VOLUME_STEP if action == "volume up" else -VOLUME_STEP)))
        if new == now:
            return f"Spotify is already at {now}%."
        _call("PUT", "/me/player/volume", params={"volume_percent": new})
        return f"Spotify volume {now}% -> {new}%."
    else:
        _call("PUT", "/me/player/shuffle", params={"state": "true" if action == "shuffle on" else "false"})
    return "Done."


@tool("List the devices Spotify can play on (phone, laptop, speakers), or move playback to one. "
      f"The device called {config.SPOTIFY_SPEAKER!r} is Benji's own speaker ('here').",
      move_to={"type": "string", "description": "Device name to move playback to, or empty to just list"})
def spotify_devices(move_to):
    devices = (_call("GET", "/me/player/devices") or {}).get("devices", [])
    if move_to:
        device_id = _device(move_to)
        _call("PUT", "/me/player", json={"device_ids": [device_id], "play": True})
        return f"Moved playback to {next(d['name'] for d in devices if d['id'] == device_id)}."
    return [{"name": d["name"], "type": d["type"], "active": d["is_active"],
             "volume": d.get("volume_percent")} for d in devices] or "No devices have Spotify open."


DUCK_LEVEL = 0.2  # ducked music plays at this fraction of the volume it had
# The speaker's PipeWire stream: Soloist's is node "spotify" (it sets no process binary);
# spotifyd's had binary "spotifyd".
_SPEAKER_STREAM = {"node.name": "spotify", "application.process.binary": "spotifyd"}
# Stream volumes from before ducking, kept on disk so a restart after a crash can put them back.
DUCK_FILE = config.ROOT / "data" / "spotify-duck.json"
_ducks = 0
_duck_lock = threading.Lock()
# Music on another Spotify device (a phone, the Windows laptop, a TV) is turned down through the
# Web API instead, in the background so the wake chime never waits on Spotify. Its volume from
# before is kept on disk until it's put back, so a second wake before then (or a restart) never
# takes the turned-down level for the original.
REMOTE_DUCK_LEVEL = config.SPOTIFY_REMOTE_DUCK  # fraction of its volume; 1 leaves it alone
REMOTE_DUCK_FILE = config.ROOT / "data" / "spotify-remote-duck.json"
REMOTE_TIMEOUT = 3  # seconds per Web API call
# An iPhone's Spotify app, paused in the background, is suspended by iOS within about 10 s and
# drops out of Spotify Connect: "play" then answers "Device not found" (the logs: every pause of
# 9 s or less came back, every one of 11 s or more didn't). So music paused for Benji comes back
# after this long even if Benji is still thinking or talking.
PAUSE_LIMIT = 7
# Devices round the volume they're set to (a phone has 15 or 16 steps), so a volume this close
# to the one Benji set or saved counts as untouched by the owner.
_REMOTE_SLACK = 5
_remote = ThreadPoolExecutor(max_workers=1, thread_name_prefix="spotify-duck")  # in order


def _set_stream_volume(index, raw):
    subprocess.run(["pactl", "set-sink-input-volume", str(index), *map(str, raw)], timeout=2)


def duck(on, remote=True):
    """Turn the music on Benji's speaker down while Benji listens and talks (on=True), and back
    to where it was after (on=False). Calls nest: the music comes back up when the last one ends.
    Done on the speaker's PipeWire stream, so it is instant. Soloist keeps its Spotify volume in
    that stream, so it is saved and put back exactly, never just set to 100%. Music on another
    Spotify device is turned down too, or paused if it can't be (an iPhone), through the Web API
    in the background (_remote_duck), unless remote=False (an alert: the owner's own music
    carries on). Putting it back always runs, and does nothing if nothing was turned down."""
    global _ducks
    with _duck_lock:
        _ducks = _ducks + 1 if on else max(_ducks - 1, 0)
        if _ducks > (1 if on else 0):
            return
        if remote or not on:
            _remote.submit(_remote_duck_quietly, on)
        try:
            if on:
                streams = json.loads(subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"],
                                                    capture_output=True, text=True, timeout=2).stdout)
                saved = {}
                for s in streams:
                    if any(s["properties"].get(k) == v for k, v in _SPEAKER_STREAM.items()):
                        raw = [c["value"] for c in s["volume"].values()]
                        saved[str(s["index"])] = raw
                        _set_stream_volume(s["index"], [int(v * DUCK_LEVEL) for v in raw])
                DUCK_FILE.parent.mkdir(exist_ok=True)
                DUCK_FILE.write_text(json.dumps(saved))
            elif DUCK_FILE.exists():
                for index, raw in json.loads(DUCK_FILE.read_text()).items():
                    _set_stream_volume(index, raw)  # a stream that has since gone just fails
                DUCK_FILE.unlink()
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
            log.warning("couldn't %s the music: %s", "lower" if on else "raise", e)


def _near(volume, target):
    return volume is not None and abs(volume - target) <= _REMOTE_SLACK


def _forget_remote_pause():
    """The owner asked for something on the music themselves, so music the wake word paused
    stays as they leave it, not resumed at the end. True if there was such a pause."""
    try:
        paused = json.loads(REMOTE_DUCK_FILE.read_text()).get("paused")
    except (OSError, ValueError, AttributeError):
        return False
    if paused:
        REMOTE_DUCK_FILE.unlink(missing_ok=True)
    return bool(paused)


def _remote_duck(on):
    """Turn the music down on the active Spotify device if it isn't Benji's own speaker
    (on=True), or put it back (on=False), unless the owner has changed it since. A device whose
    volume Spotify can't set (an iPhone: Apple doesn't allow it) is paused, then resumed."""
    try:
        saved = json.loads(REMOTE_DUCK_FILE.read_text())
    except (OSError, ValueError):
        saved = None
    if not on and not saved:
        return
    if on and not (REMOTE_DUCK_LEVEL < 1 and config.SPOTIFY_CLIENT_ID and TOKEN_FILE.exists()):
        return
    state = _call("GET", "/me/player", timeout=REMOTE_TIMEOUT) or {}
    device = state.get("device") or {}
    volume = device.get("volume_percent")
    same = bool(saved) and saved["id"] == device.get("id")
    if on:
        if same and (not state.get("is_playing") if saved.get("paused") else _near(volume, saved["ducked"])):
            return  # still down or paused from last time (its put-back failed): what's saved stands
        if (not state.get("is_playing") or not device.get("id") or device.get("is_restricted")
                or _own_speaker(device.get("name", ""))):
            return
        if not device.get("supports_volume", True):
            REMOTE_DUCK_FILE.parent.mkdir(exist_ok=True)
            pause = time.time()
            REMOTE_DUCK_FILE.write_text(json.dumps({"id": device["id"], "name": device.get("name"),
                                                    "paused": True, "at": pause}))
            _call("PUT", "/me/player/pause", timeout=REMOTE_TIMEOUT, params={"device_id": device["id"]})
            log.info("music on %s paused (its volume can't be set)", device.get("name"))
            timer = threading.Timer(PAUSE_LIMIT, lambda: _remote.submit(_resume_if_still, pause))
            timer.daemon = True
            timer.start()
            return
        if volume is None:
            return
        ducked = round(volume * max(REMOTE_DUCK_LEVEL, 0))
        if ducked >= volume:
            return
        # Saved first: if the call times out but still goes through, it's put back all the same.
        REMOTE_DUCK_FILE.parent.mkdir(exist_ok=True)
        REMOTE_DUCK_FILE.write_text(json.dumps({"id": device["id"], "name": device.get("name"),
                                                "volume": volume, "ducked": ducked}))
        _call("PUT", "/me/player/volume", timeout=REMOTE_TIMEOUT,
              params={"volume_percent": ducked, "device_id": device["id"]})
        log.info("music on %s turned down %d%% -> %d%%", device.get("name"), volume, ducked)
        return
    if saved.get("paused"):
        # Playing again (there or elsewhere) is the owner's doing; otherwise play on where Benji
        # paused it. An iPhone paused for more than about 5 s drops out as the active device
        # (no player, or another idle one): that still gets resumed, by its id. Forgotten first
        # either way, so a failed resume isn't retried at some later wake.
        REMOTE_DUCK_FILE.unlink(missing_ok=True)
        if state.get("is_playing"):
            log.info("music on %s left as it is: played on %s while Benji talked", saved["name"],
                     device.get("name"))
            return
        _call("PUT", "/me/player/play", timeout=REMOTE_TIMEOUT, params={"device_id": saved["id"]})
        log.info("music on %s resumed%s", saved["name"], "" if same else
                 f" (Spotify's active device was {device.get('name') or 'none'})")
        return
    # Still where Benji put it, or already back where it was (a device can be slow to report
    # the new volume): put it back. Anything else is the owner's doing, so it's left alone.
    if same and (_near(volume, saved["ducked"]) or _near(volume, saved["volume"])):
        _call("PUT", "/me/player/volume", timeout=REMOTE_TIMEOUT,
              params={"volume_percent": saved["volume"], "device_id": saved["id"]})
        log.info("music on %s back up to %d%%", saved["name"], saved["volume"])
    else:
        log.info("music on %s left at %s%%: changed or moved while Benji talked",
                 saved["name"], volume)
    REMOTE_DUCK_FILE.unlink(missing_ok=True)


def _resume_if_still(pause):
    """PAUSE_LIMIT after Benji paused the music: resume it if it's still that pause (not resumed
    at the end of the turn already, nor kept paused by the owner asking to pause)."""
    try:
        saved = json.loads(REMOTE_DUCK_FILE.read_text())
    except (OSError, ValueError):
        return
    if saved.get("paused") and saved.get("at") == pause:
        log.info("music on %s paused %d s: resumed before its app is suspended",
                 saved.get("name"), PAUSE_LIMIT)
        _remote_duck_quietly(False)


def _remote_duck_quietly(on):
    """_remote_duck, with Spotify errors (rate limits, no device, offline) only logged: the music
    staying as it is never matters enough to interrupt anything. A failed put-back keeps the
    saved volume to try again at the next one."""
    try:
        _remote_duck(on)
    except Exception as e:  # noqa: BLE001 - requests, RuntimeError from _call/_token, OSError
        log.warning("couldn't %s the music on the Spotify device: %s", "lower" if on else "raise", e)


def login():
    """One-time sign-in (PKCE, so no client secret is needed). Works from another device: open
    the link there and paste back the address it ends up on."""
    if not config.SPOTIFY_CLIENT_ID:
        raise SystemExit("Put SPOTIFY_CLIENT_ID in .env first (see README: Spotify setup)")
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    url = f"{ACCOUNTS}/authorize?" + urlencode({
        "client_id": config.SPOTIFY_CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT,
        "code_challenge_method": "S256", "code_challenge": challenge, "scope": SCOPES, "state": state})
    print(f"Open this link and agree:\n\n{url}\n")
    print("Spotify then sends you to http://127.0.0.1:8767/callback?code=..., which won't load on "
          "another device. Copy that whole address from the address bar and paste it here.")
    answer = parse_qs(urlparse(input("Address: ").strip()).query)
    if answer.get("state", [""])[0] != state:
        raise SystemExit("That address is from a different sign-in attempt; run login again.")
    if "code" not in answer:
        raise SystemExit(f"Spotify said no: {answer.get('error', ['?'])[0]}")
    r = requests.post(f"{ACCOUNTS}/api/token", timeout=10, data={
        "grant_type": "authorization_code", "code": answer["code"][0], "redirect_uri": REDIRECT,
        "client_id": config.SPOTIFY_CLIENT_ID, "code_verifier": verifier})
    r.raise_for_status()
    token = r.json()
    _save({"access_token": token["access_token"], "refresh_token": token["refresh_token"],
           "expires_at": time.time() + token["expires_in"]})
    print(f"Signed in. Saved {TOKEN_FILE}. Now playing: {spotify_now_playing()}")


if __name__ == "__main__":
    if sys.argv[1:] == ["login"]:
        login()
    else:
        print(spotify_now_playing())
