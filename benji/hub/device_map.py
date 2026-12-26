"""The device map: which device can ssh into which, and turning each direction on or off.

An arrow A -> B is on when one of A's public keys is in B's authorized_keys as an ordinary login.
Keys are matched by their material, never by comment. A limited line (command=, restrict or
cert-authority, such as Benji's `benji-device:` channel on hyde) makes the arrow "restricted"; the
map never removes or rewrites a limited line. Turning an arrow off takes out A's ordinary lines and
remembers them, so turning it back on puts them back exactly, options and all; a key that was never
there is added as `<key> benji-map:A`. A device with no key of its own gets ~/.ssh/id_ed25519 first.

hyde makes every change, over its own ssh into the target. Changes that would cut hyde (and so
Benji and this map) off from a device, give a limited device full ssh, or leave a device with no
keys at all need "confirm": true. A small script runs on each device (Python on Linux and macOS,
PowerShell on Windows) that reads the file and the *public* keys, and writes the file back only if
it's still what was read, after a timestamped backup beside it. Private keys are never read,
copied or sent.

The devices are the tailnet's, plus the EXTRA ones hyde reaches by an ssh alias (the Mac VM).
A's public key comes from A over ssh. For a device hyde can't get into (the Windows laptop has no
ssh server) it comes from hyde's own sshd log: the key that device's Tailscale address signs in
with, found by fingerprint in hyde's authorized_keys. Public keys, who's allowed where and the lines
the map took out are kept in data/hub/device-map.json, so an offline device still shows what was
last read.
"""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from aiohttp import web

from benji import settings
from benji.panel.server import Fail, _body

log = logging.getLogger("benji.hub")

STORE = settings.ROOT / "data" / "hub" / "device-map.json"
JOINED = settings.ROOT / "data" / "join"  # what computers that ran the join folder reported
JOIN_KEY = Path.home() / ".ssh" / "benji_join"
FRESH = 10  # seconds a reading is reused for
CONNECT_TIMEOUT = 5
SSH_TIMEOUT = 20
LOG_EVERY = 600  # seconds between reads of sshd's log
LOG_DAYS = 90
TAG = "benji-map:"
MARK = "BENJI-MAP:"

NAMES = {"nates-laptop": "laptop"}  # what the rest of Benji calls it
# Devices that aren't on the tailnet but that hyde reaches by an ssh alias. Other devices get to
# them through hyde (ssh -J hyde), so their arrows are about the same authorized_keys as any other.
EXTRA = [{"id": "mac-vm", "alias": "jarvis-mac", "name": "Mac VM", "os": "macos", "unit": "macos-vm"}]
PHONES = {"ios", "ipados", "android", "tvos"}
LIMITS = {"command", "restrict", "cert-authority"}  # authorized_keys options that aren't a login
KEY_TYPE = re.compile(rb"^(ssh-(ed25519|rsa|dss)|ecdsa-sha2-nistp\d+|sk-(ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)$")
BACK = ("This map talks to the hub over Tailscale rather than ssh, so you can turn it back on here.")
BREAKS = {  # what stops when a device can't ssh into hyde
    "nates-laptop": "The Benji window on the laptop and the laptop link both run over this. Without it "
                    "the window can't open, and Benji can't open things on the laptop, read its battery "
                    "or show the Mac VM's screen there.",
    "quattro": "quattro's dashboard and anything Benji shows on that screen run over this, and they'd "
               "stop. Its limited Benji channel (ping, #benji posts, its file folder) stays.",
}


# The scripts that run on a device ---------------------------------------------------------------
# Each starts with REQ, a JSON request, and answers with one line: MARK + base64 of JSON.

UNIX = r'''
import base64, fcntl, getpass, glob, hashlib, json, os, shutil, subprocess, sys, time

def say(o):
    print("BENJI-MAP:" + base64.b64encode(json.dumps(o).encode()).decode())
    sys.exit()

d = os.path.join(os.path.expanduser("~"), ".ssh")
path = os.path.realpath(os.path.join(d, "authorized_keys"))

def read():
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return b""

if "write" in REQ:
    os.makedirs(d, mode=0o700, exist_ok=True)
    join = os.path.join(d, ".benji-join.lock")
    lock = os.open(join if os.path.exists(join) else d, os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX)
    if hashlib.sha256(read()).hexdigest() != REQ["was"]:
        say({"error": "changed"})
    mode, backup = 0o600, None
    if os.path.exists(path):
        mode = os.stat(path).st_mode & 0o777
        stem = path + ".benji-map-" + time.strftime("%Y%m%d-%H%M%S")
        backup, n = stem, 1
        while os.path.exists(backup):
            n += 1
            backup = stem + "-" + str(n)
        shutil.copy2(path, backup)
    tmp = path + ".benji-map-new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(base64.b64decode(REQ["write"]))
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    say({"ok": True, "backup": backup and os.path.basename(backup)})

DEFAULT = ["id_ed25519", "id_ecdsa", "id_rsa"]
if REQ.get("keygen"):  # a device with no key of its own gets one, never replacing one it has
    os.makedirs(d, mode=0o700, exist_ok=True)
    new = os.path.join(d, "id_ed25519")
    if not os.path.exists(new):
        r = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", REQ["keygen"], "-f", new],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            say({"error": "keygen", "why": r.stderr.strip()[-300:]})
keys = []
for pub in sorted(glob.glob(os.path.join(d, "*.pub"))):
    if os.path.exists(pub[:-4]):
        with open(pub, errors="replace") as f:
            keys.append({"file": os.path.basename(pub)[:-4], "line": f.read(20000).strip()})
for name in DEFAULT:  # a private key whose .pub has gone: ssh-keygen works out the public half
    if os.path.exists(os.path.join(d, name)) and not any(k["file"] == name for k in keys):
        r = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", os.path.join(d, name)],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if r.returncode == 0:
            keys.append({"file": name, "line": r.stdout.strip()})
say({"user": getpass.getuser(), "path": path, "keys": keys, "auth": base64.b64encode(read()).decode()})
'''

# An administrator's keys are in ProgramData, not their profile, while sshd_config still has the
# "Match Group administrators" block it ships with. That file must belong to Administrators and
# SYSTEM only, so it's written in place (keeping its permissions) and locked down when it's new.
WINDOWS = r'''
$ErrorActionPreference = 'Stop'
function Say($o) {
  $j = ConvertTo-Json $o -Compress -Depth 5
  'BENJI-MAP:' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($j))
}
$home_ = $env:USERPROFILE; $data = $env:ProgramData
if ($REQ.root) { $home_ = Join-Path $REQ.root 'home'; $data = Join-Path $REQ.root 'data' }
$d = Join-Path $home_ '.ssh'
$path = Join-Path $d 'authorized_keys'
$admin = [bool]((& "$env:SystemRoot\System32\whoami.exe" /groups) -match 'S-1-5-32-544')
$shared = $false
$conf = Join-Path $data 'ssh\sshd_config'
if ($admin) {
  $shared = $true
  if (Test-Path -LiteralPath $conf) {
    $shared = [bool]((Get-Content -LiteralPath $conf) -match '^\s*AuthorizedKeysFile\s+.*administrators_authorized_keys')
  }
}
if ($shared) { $path = Join-Path $data 'ssh\administrators_authorized_keys' }
function ReadKeys {
  if (Test-Path -LiteralPath $path) { ,[IO.File]::ReadAllBytes($path) } else { ,(New-Object byte[] 0) }
}
$now = ReadKeys
if ($REQ.PSObject.Properties['write']) {
  $sha = ([BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash($now)) -replace '-', '').ToLower()
  if ($sha -ne $REQ.was) { Say @{ error = 'changed' }; return }
  $backup = $null
  $new = -not (Test-Path -LiteralPath $path)
  if ($new) {
    $null = New-Item -ItemType Directory -Force -Path (Split-Path $path)
  } else {
    $stem = $path + '.benji-map-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
    $backup = $stem; $n = 1
    while (Test-Path -LiteralPath $backup) { $n++; $backup = "$stem-$n" }
    Copy-Item -LiteralPath $path -Destination $backup
  }
  [IO.File]::WriteAllBytes($path, [Convert]::FromBase64String($REQ.write))
  if ($new -and $shared) {
    $null = & "$env:SystemRoot\System32\icacls.exe" $path /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F'
    if ($LASTEXITCODE -ne 0) { Remove-Item -LiteralPath $path; throw 'could not set permissions' }
  }
  if ($backup) { $backup = Split-Path $backup -Leaf }
  Say @{ ok = $true; backup = $backup }
  return
}
if ($REQ.PSObject.Properties['keygen']) {
  $new = Join-Path $d 'id_ed25519'
  if (-not (Test-Path -LiteralPath $new)) {
    $null = New-Item -ItemType Directory -Force -Path $d
    & ssh-keygen.exe -q -t ed25519 -N '""' -C $REQ.keygen -f $new
    if ($LASTEXITCODE -ne 0) { Say @{ error = 'keygen' }; return }
  }
}
$keys = @()
if (Test-Path -LiteralPath $d) {
  foreach ($pub in Get-ChildItem -LiteralPath $d -Filter *.pub) {
    if (Test-Path -LiteralPath (Join-Path $d $pub.BaseName)) {
      $keys += @{ file = $pub.BaseName; line = [IO.File]::ReadAllText($pub.FullName).Trim() }
    }
  }
}
Say @{ user = $env:USERNAME; path = $path; admin = $admin; keys = @($keys); auth = [Convert]::ToBase64String($now) }
'''


def script(windows, request):
    b64 = base64.b64encode(json.dumps(request).encode()).decode()
    if windows:
        return (f"$REQ = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}')) "
                f"| ConvertFrom-Json\n{WINDOWS}")
    return f"import base64, json\nREQ = json.loads(base64.b64decode('{b64}'))\n{UNIX}"


# PowerShell reads its script from stdin: a command line on Windows is too short for it.
_BOOT = "& ([scriptblock]::Create([Console]::In.ReadToEnd()))"
WINDOWS_COMMAND = ("powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand "
                   + base64.b64encode(_BOOT.encode("utf-16-le")).decode())
UNIX_COMMAND = "python3 -I -"


class Unreachable(Exception):
    """hyde couldn't get into a device, or couldn't read it: kind and a sentence."""

    def __init__(self, kind, why):
        super().__init__(why)
        self.kind, self.why = kind, why


class NeedsYes(Fail):
    """A change that's only made with "confirm": true; the message says what it would break."""

    def __init__(self, message):
        super().__init__(409, message)


def run(args, stdin="", timeout=SSH_TIMEOUT):
    """(exit code, stdout, stderr); the code is None if it didn't finish in time."""
    try:
        r = subprocess.run(args, input=stdin, capture_output=True, text=True, errors="replace",
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "", "timed out"
    except OSError as e:
        return None, "", str(e)
    return r.returncode, r.stdout, r.stderr


# Keys -------------------------------------------------------------------------------------------

def _options_end(line):
    """Where a line's options stop: the first space outside quotes."""
    quoted = i = 0
    while i < len(line):
        c = line[i:i + 1]
        if c == b"\\" and quoted:
            i += 1
        elif c == b'"':
            quoted = not quoted
        elif c in b" \t" and not quoted:
            return i
        i += 1
    return len(line)


def _option_names(options):
    bare = re.sub(rb'"(?:\\.|[^"\\])*"', b"", options)
    return {o.split(b"=")[0].strip().lower().decode("ascii", "replace") for o in bare.split(b",")}


def parse(line):
    """{"type", "blob", "comment", "limited", "options"} for an authorized_keys or .pub line, or None."""
    line = line.strip().removeprefix(b"\xef\xbb\xbf")
    if not line or line.startswith(b"#"):
        return None
    options, rest = b"", line
    if not KEY_TYPE.match(line.split(None, 1)[0]):
        end = _options_end(line)
        options, rest = line[:end], line[end:]
    words = rest.split(None, 2)
    if len(words) < 2 or not KEY_TYPE.match(words[0]):
        return None
    try:
        base64.b64decode(words[1], validate=True)
    except (binascii.Error, ValueError):
        return None
    return {"type": words[0].decode(), "blob": words[1].decode(),
            "comment": words[2].decode("utf-8", "replace") if len(words) > 2 else "",
            "limited": bool(options) and bool(_option_names(options) & LIMITS),
            "options": options.decode("utf-8", "replace")}


def entries(content):
    return [e for e in map(parse, content.splitlines()) if e]


def restriction(options):
    """What a limited line lets its key do, in a sentence."""
    low = (options or "").lower()
    if "device_gate" in low:
        return "Benji's limited channel only (device_gate.py): ping, #benji posts and its file folder. No shell."
    if "command=" in low:
        return "One fixed command only, no shell."
    if "cert-authority" in low:
        return "A certificate authority line, not a device's own key."
    return "Restricted: no terminal or forwarding, though commands still run."


def split_keys(content, blobs):
    """(content without the ordinary logins for these keys, the lines taken out). Every other byte
    stays, limited lines included."""
    kept, gone = [], []
    for line in content.splitlines(keepends=True):
        e = parse(line)
        (gone if e and not e["limited"] and e["blob"] in blobs else kept).append(line)
    return b"".join(kept), [line.rstrip(b"\r\n") for line in gone]


def with_lines(content, lines):
    """content with these lines (each without its line ending) added at the end."""
    if content and not content.endswith((b"\n", b"\r")):
        content += b"\n"
    return content + b"".join(line + b"\n" for line in lines)


def with_key(content, key, source):
    """content with key added at the end, tagged with the device it belongs to."""
    if content and not content.endswith((b"\n", b"\r")):
        content += b"\n"
    return content + f"{key['type']} {key['blob']} {TAG}{source}\n".encode()


def without_keys(content, blobs):
    """content without the ordinary logins for these keys; every other byte stays."""
    return split_keys(content, blobs)[0]


def fingerprint(blob):
    digest = hashlib.sha256(base64.b64decode(blob)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


# Devices ----------------------------------------------------------------------------------------

def _unix_time(text):
    try:
        t = datetime.fromisoformat((text or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    return int(t) if t > 0 else None


def tailnet():
    """Every device on the tailnet, hyde first. Tailscale's own funnel relays aren't devices."""
    code, out, _ = run(["tailscale", "status", "--json"], timeout=8)
    if code != 0:
        raise Fail(503, "Tailscale on hyde didn't say which devices there are. Try again in a moment.")
    status = json.loads(out)
    found = []
    for peer, hub in [(status.get("Self") or {}, True),
                      *((p, False) for p in (status.get("Peer") or {}).values())]:
        label = (peer.get("DNSName") or "").split(".")[0].lower()
        if not label or peer.get("ShareeNode") or "tag:ingress" in (peer.get("Tags") or []):
            continue
        ips = peer.get("TailscaleIPs") or []
        found.append({"id": label, "name": NAMES.get(label, peer.get("HostName") or label),
                      "host": peer.get("HostName") or label, "os": (peer.get("OS") or "").lower(),
                      "ip": next((i for i in ips if "." in i), ips[0] if ips else None),
                      "online": hub or bool(peer.get("Online")), "hub": hub,
                      "last_seen": None if hub else _unix_time(peer.get("LastSeen")), "via": None})
    if not found:
        return []
    return [found[0], *sorted(found[1:], key=lambda d: d["name"].lower()), *_extras()]


def _extras():
    """The EXTRA devices that hyde's ssh config knows, each online while its service runs."""
    out = []
    for x in EXTRA:
        code, text, _ = run(["ssh", "-G", x["alias"]], timeout=5)
        conf = dict(line.split(" ", 1) for line in reversed(text.splitlines()) if " " in line)
        if code != 0 or conf.get("hostname") in (None, x["alias"]):
            continue
        _, state, _ = run(["systemctl", "--user", "is-active", x["unit"]], timeout=5)
        out.append({"id": x["id"], "name": x["name"], "host": x["alias"], "os": x["os"], "ip": None,
                    "online": state.strip() == "active", "hub": False, "last_seen": None, "via": "hyde",
                    "alias": x["alias"]})
    return out


def login(device):
    """(ssh arguments, "user@ip" or None if hyde hasn't been told the user) for a device: its Host
    in ~/.ssh/config when that's this address, else what it reported when it ran the join folder."""
    if device.get("alias"):
        return [device["alias"]], device["alias"]
    code, out, _ = run(["ssh", "-G", device["id"]], timeout=5)
    conf = dict(line.split(" ", 1) for line in reversed(out.splitlines()) if " " in line)
    if code == 0 and conf.get("hostname") == device["ip"]:
        return [device["id"]], f"{conf.get('user')}@{device['ip']}"
    user = None
    try:
        report = json.loads((JOINED / f"{device['id']}.json").read_text())
        if report.get("ip") == device["ip"]:
            user = report.get("user")
    except (OSError, ValueError):
        pass
    args = ["-i", str(JOIN_KEY), "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=accept-new"]
    if user:
        args += ["-l", user]
    return [*args, device["ip"]], user and f"{user}@{device['ip']}"


def _why(device, err, known):
    """What a failed ssh means, from its last words."""
    name, low = device["name"], err.lower()
    if "permission denied" in low or "too many authentication" in low:
        return "refused", f"{name} doesn't accept hyde's key" + (
            "." if known else ": hyde hasn't been set up on it. Run the join-benji folder there.")
    if "host key verification failed" in low or "identification has changed" in low:
        return "host_key", (f"{name}'s ssh identity isn't the one hyde remembers, so hyde won't "
                            "connect. If it was reinstalled, remove its old entry from known_hosts.")
    if any(s in low for s in ("timed out", "refused", "no route", "unreachable")):
        if device["os"] == "windows":
            return "no_server", (f"No ssh server answers on {name}, so nothing can ssh into it. Turn on "
                                 "Windows' OpenSSH Server and allow hyde's key to use these arrows.")
        return "no_server", (f"No ssh server answers on {name}, so nothing can ssh into it." + (
            "" if known else " It hasn't finished the join-benji folder: run join.sh there again."))
    if "python3" in low and "not found" in low:
        return "error", f"{name} has no python3, which the map needs to read its keys."
    return "error", f"hyde got into {name} but couldn't read its ssh keys."


def on_device(device, request):
    """Runs the device's script with this request and gives its answer, or raises Unreachable."""
    windows = device["os"] == "windows"
    if device["hub"]:
        args, known = UNIX_COMMAND.split(), True
    else:
        target, known = login(device)
        args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
                *target, WINDOWS_COMMAND if windows else UNIX_COMMAND]
    code, out, err = run(args, script(windows, request))
    for line in out.splitlines():
        if line.startswith(MARK):
            try:
                return json.loads(base64.b64decode(line[len(MARK):]))
            except ValueError:
                break
    log.info("device map: %s: exit %s: %s", device["id"], code, err.strip()[-300:])
    raise Unreachable(*_why(device, err, known))


def probe(device):
    """What's on a device now: {"ok", "at", "keys", "content"}, or {"ok": False, "kind", "why"}."""
    name = device["name"]
    if not device["online"]:
        return {"ok": False, "kind": "offline", "why": f"{name} is offline."}
    if device["os"] in PHONES:
        return {"ok": False, "kind": "phone", "why": f"{name} is a phone or tablet: it has no ssh server "
                                                     "or key of its own."}
    try:
        got = on_device(device, {})
    except Unreachable as e:
        return {"ok": False, "kind": e.kind, "why": e.why}
    keys = []
    for k in got.get("keys") or []:
        found = parse(k["line"].encode())
        if found:
            keys.append({"type": found["type"], "blob": found["blob"],
                         "default": k["file"] in ("id_ed25519", "id_ecdsa", "id_rsa")})
    return {"ok": True, "at": int(time.time()), "keys": keys, "content": base64.b64decode(got["auth"])}


# What's remembered ------------------------------------------------------------------------------

def _load():
    try:
        kept = json.loads(STORE.read_text())
        return kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(kept):
    try:
        STORE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = STORE.with_name(STORE.name + ".new")
        tmp.write_text(json.dumps(kept, indent=1))
        tmp.chmod(0o600)
        os.replace(tmp, STORE)
    except OSError as e:
        log.warning("device map: couldn't save %s: %s", STORE, e)


def signed_in():
    """{address: {fingerprint}}: the keys each address has signed in to hyde with (sshd's log)."""
    code, out, _ = run(["journalctl", "-t", "sshd", "-t", "sshd-session", "-g", "^Accepted publickey", "-o",
                        "cat", "--no-pager", "--since", f"-{LOG_DAYS}days"], timeout=15)
    found = {}
    for m in re.finditer(r"^Accepted publickey for \S+ from (\S+) port \d+ ssh2: \S+ (SHA256:\S+)", out, re.M):
        found.setdefault(m[1], set()).add(m[2])
    return found


# The map ----------------------------------------------------------------------------------------

_lock = threading.RLock()  # one reading or change at a time
_last = {"at": 0.0, "map": None}
_log = {"at": 0.0, "found": {}}


def _read(device_list, only=None):
    """Probes the devices (or only these ids), remembers what they say, and gives
    ({id: probe}, {id: what's remembered})."""
    chosen = [d for d in device_list if only is None or d["id"] in only]
    with ThreadPoolExecutor(max_workers=8, thread_name_prefix="hub-map") as pool:
        probes = dict(zip([d["id"] for d in chosen], pool.map(probe, chosen)))
    kept = _load()
    before = json.dumps(kept, sort_keys=True)
    for d in chosen:
        p = probes[d["id"]]
        if p["ok"]:
            kept[d["id"]] = {**kept.get(d["id"], {}), "at": p["at"], "keys": p["keys"],
                             "allowed": entries(p["content"])}
    hub = next((d for d in device_list if d["hub"]), None)
    if hub and hub["id"] in kept:
        if time.time() - _log["at"] > LOG_EVERY:
            _log.update(at=time.time(), found=signed_in())
        logins = {fingerprint(e["blob"]): e for e in kept[hub["id"]]["allowed"] if not e["limited"]}
        for d in device_list:
            used = [logins[f] for f in sorted(_log["found"].get(d["ip"], ())) if f in logins]
            if used and not d["hub"]:
                mine = kept.setdefault(d["id"], {})
                have = {k["blob"]: k for k in mine.get("used", [])}
                have.update({e["blob"]: {"type": e["type"], "blob": e["blob"]} for e in used})
                mine["used"] = list(have.values())
    if json.dumps(kept, sort_keys=True) != before:
        _save(kept)
    return probes, kept


def _keys(device, kept):
    """A device's public keys, the one to add first; None if they've never been read."""
    mine = kept.get(device["id"], {})
    if "keys" not in mine and not mine.get("used"):
        return None
    keys = sorted(mine.get("keys", []), key=lambda k: not k["default"])
    blobs = {k["blob"] for k in keys}
    return keys + [{**k, "default": True} for k in mine.get("used", []) if k["blob"] not in blobs]


def _hub_blobs(device_list, kept):
    hub = next((d for d in device_list if d["hub"]), None)
    return {k["blob"] for k in (_keys(hub, kept) or [])} if hub else set()


def _state(link):
    link["state"] = ("on" if link["on"] else "restricted" if link["restricted"]
                     else "off" if link["on"] is False else "unknown")
    return link


def _remembered(a, b, kept, blobs):
    """Lines of a's that the map took out of b's file, options and all, for putting back."""
    lines = [base64.b64decode(x) for x in kept.get(b["id"], {}).get("removed", {}).get(a["id"], [])]
    return [line for line in lines if (parse(line) or {}).get("blob") in blobs]


def _plan(a, b, link, content, keys, kept, hub_blobs, a_probe):
    """What clicking the link would do: {"action", "new", "confirm", "makes_key", "removed",
    "restored"}, or {"why"} when it can't be done."""
    keys = keys or []
    blobs = {k["blob"] for k in keys}
    if link["on"]:
        new, gone = split_keys(content, blobs)
        gone_blobs = {parse(line)["blob"] for line in gone}
        reasons = [link["warning"]] if link["warning"] else []
        if not b["hub"] and gone_blobs & hub_blobs:
            reasons.append(f"{a['name']} uses the same key as hyde, so this also locks hyde, and Benji, out "
                           f"of {b['name']}; the map couldn't turn it back on.")
        if not entries(new):
            reasons.append(f"It leaves {b['name']} with no keys at all: nothing could ssh into it"
                           + ("." if b["hub"] else ", hyde included."))
        return {"action": "off", "new": new, "removed": gone, "confirm": " ".join(reasons) or None}
    upgrade = None
    if link["restricted"]:
        upgrade = (f"{a['name']} can only use a limited key on {b['name']} now: {link['restriction']} "
                   f"This gives it full ssh into {b['name']}, so it could run anything there.")
    present = {e["blob"] for e in entries(content)}
    back = [line for line in _remembered(a, b, kept, blobs) if parse(line)["blob"] not in present]
    if back:
        return {"action": "on", "new": with_lines(content, back), "restored": True, "confirm": upgrade}
    choice = next((k for k in keys if k["default"] and k["blob"] not in present), None)
    if choice:
        return {"action": "on", "new": with_key(content, choice, a["id"]), "confirm": upgrade}
    if any(k["default"] for k in keys):
        return {"why": f"{a['name']}'s key is on {b['name']} only with limits on it, and the map doesn't "
                       "turn a limited key into a full login. Give it a full line by hand if it needs one."}
    if a_probe.get("ok"):
        return {"action": "on", "new": None, "makes_key": True, "confirm": upgrade}
    return {"why": f"{a['name']} has no ssh key of its own, and hyde can't get in to make one"
                   + (f": {a_probe['why']}" if a_probe.get("why") else ".")}


def _link_plan(a, b, probes, kept, hub_blobs):
    """(the link as the map shows it, what a click would do or None)."""
    there, mine = probes[b["id"]], kept.get(b["id"], {})
    allowed = mine.get("allowed")
    keys = _keys(a, kept)
    link = {"from": a["id"], "to": b["id"], "on": None, "state": "unknown", "restricted": False,
            "restriction": None, "available": False, "locked": a["hub"], "action": None, "confirm": None,
            "makes_key": False, "why": None, "warning": None, "as_of": None}
    if a["os"] in PHONES or b["os"] in PHONES:
        phone = a if a["os"] in PHONES else b
        link["on"], link["why"] = False, f"{phone['name']} is a phone or tablet: it has no ssh of its own."
        return _state(link), None
    if a["hub"]:
        if there["ok"]:
            link["on"] = True
        elif there["kind"] == "offline":
            if mine.get("at"):  # hyde got in when it was last read
                link["on"], link["as_of"] = True, mine["at"]
        else:
            link["on"] = False
        if not there["ok"]:
            link["why"] = there["why"]
            return _state(link), None
        new = without_keys(there["content"], hub_blobs)
        confirm = (f"hyde reaches {b['name']} over this: it's how Benji and this map read and change "
                   f"{b['name']}'s keys, so Benji's own use of {b['name']} stops too. Once it's off, the map "
                   f"can't turn it back on; you'd put hyde's key back on {b['name']} by hand.")
        if not entries(new):
            confirm += f" It also leaves {b['name']} with no keys at all."
        plan = {"action": "off", "new": new, "removed": split_keys(there["content"], hub_blobs)[1],
                "confirm": confirm}
        link.update(available=True, action="off", confirm=confirm)
        return _state(link), plan
    blobs = {k["blob"] for k in keys or []}
    if not there["ok"] and there["kind"] == "no_server":
        link["on"] = False
    elif allowed is not None:
        full = [e for e in allowed if not e["limited"] and e["blob"] in blobs]
        limited = [e for e in allowed if e["limited"] and (
            e["blob"] in blobs or e["comment"] == f"benji-device:{a['id']}")]
        if full or limited or keys is not None:
            link["on"] = bool(full)
            if limited and not full:
                link["restricted"] = True
                link["restriction"] = restriction(limited[0].get("options"))
            link["as_of"] = None if there["ok"] else mine.get("at")
    elif keys == []:
        link["on"] = False
    if b["hub"]:
        link["warning"] = " ".join([BREAKS.get(a["id"], f"Anything on {a['name']} that uses hyde over "
                                                        "ssh stops working."), BACK])
    if not there["ok"]:
        link["why"] = there["why"]
        return _state(link), None
    if keys is None:
        link["why"] = f"{a['name']}'s key isn't known. {probes[a['id']].get('why') or ''}".strip()
        return _state(link), None
    plan = _plan(a, b, link, there["content"], keys, kept, hub_blobs, probes[a["id"]])
    if "why" in plan:
        link["why"] = plan["why"]
        return _state(link), None
    link.update(available=True, action=plan["action"], confirm=plan["confirm"],
                makes_key=bool(plan.get("makes_key")))
    return _state(link), plan


def _link(a, b, probes, kept, hub_blobs=frozenset()):
    return _link_plan(a, b, probes, kept, hub_blobs)[0]


def _sshd(probe, mine):
    """Whether a device runs an ssh server: True, False, or None if that isn't known."""
    if probe["ok"] or probe["kind"] in ("refused", "host_key", "error"):
        return True
    if probe["kind"] in ("no_server", "phone"):
        return False
    return True if mine.get("at") else None


def _build(device_list, probes, kept):
    owners = {k["blob"] for d in device_list for k in _keys(d, kept) or []}
    hub_blobs = _hub_blobs(device_list, kept)
    out = []
    for d in device_list:
        p, mine, keys = probes[d["id"]], kept.get(d["id"], {}), _keys(d, kept)
        allowed = mine.get("allowed") or []
        out.append({**{k: v for k, v in d.items() if k != "alias"}, "reachable": p["ok"], "why": p.get("why"),
                    "sshd": _sshd(p, mine),
                    "key": "unknown" if keys is None else "ok" if keys else "none",
                    "as_of": mine.get("at"),
                    "others": [e["comment"] or "unnamed key" for e in allowed
                               if not e["limited"] and e["blob"] not in owners],
                    "limited": sum(e["limited"] for e in allowed)})
    links = [_link(a, b, probes, kept, hub_blobs) for a in device_list for b in device_list if a is not b]
    return {"generated": int(time.time()), "devices": out, "links": links}


def current(fresh=False):
    """The whole map; a reading up to FRESH seconds old will do unless fresh."""
    asked = time.monotonic()
    with _lock:
        # Another request's reading that began after this one asked is as fresh as its own.
        if _last["map"] and _last["at"] > (asked if fresh else asked - FRESH):
            return _last["map"]
        began = time.monotonic()
        found = tailnet()
        probes, kept = _read(found)
        _last.update(at=began, map=_build(found, probes, kept))
        return _last["map"]


def change(source, target, on, confirm=False):
    """Turns source -> target on or off, then reads every device again. The new map, or Fail
    (NeedsYes when it needs confirm)."""
    with _lock:
        found = tailnet()
        by_id = {d["id"]: d for d in found}
        if source not in by_id or target not in by_id or source == target:
            raise Fail(404, "Those aren't two devices on the map: reload it.")
        a, b, hub = by_id[source], by_id[target], found[0]
        probes, kept = _read(found, {source, target, hub["id"]})
        hub_blobs = _hub_blobs(found, kept)
        link, plan = _link_plan(a, b, probes, kept, hub_blobs)
        if plan is None:
            if bool(link["on"]) == on:
                return _fresh_map()
            raise Fail(409, link["why"] or f"{a['name']} → {b['name']} can't be changed now.")
        if (plan["action"] == "on") != on:  # it's already that way
            return _fresh_map()
        if plan["confirm"] and not confirm:
            raise NeedsYes(f"This needs a yes first. {plan['confirm']}")
        if plan.get("makes_key"):
            _make_key(a, kept)
            plan = _plan(a, b, link, probes[target]["content"], _keys(a, kept), kept, hub_blobs, probes[source])
            if plan.get("action") != "on" or plan.get("new") is None:
                raise Fail(502, f"A key was made on {a['name']}, but hyde couldn't read it back. Reload the map.")
        _write(b, probes[target]["content"], plan["new"], a, on)
        removed = kept.setdefault(target, {}).setdefault("removed", {})
        if on:
            removed.pop(source, None)
        elif plan.get("removed"):
            removed[source] = [base64.b64encode(line).decode() for line in plan["removed"]]
        _save(kept)
        result = _fresh_map()
        now = next((x for x in result["links"] if (x["from"], x["to"]) == (source, target)), None)
        if not now or (on and now["state"] not in ("on", "restricted")) or (not on and now["on"]):
            raise Fail(502, f"{b['name']}'s keys were changed, but reading them back doesn't show it. "
                            "Reload the map to see where it stands.")
        return result


def _fresh_map():
    _last["map"] = None
    return current(fresh=True)


def _make_key(a, kept):
    """Makes ~/.ssh/id_ed25519 on a (only if it has none) and remembers its public half."""
    try:
        got = on_device(a, {"keygen": f"{TAG}{a['id']}"})
    except Unreachable as e:
        raise Fail(502, f"hyde couldn't make a key on {a['name']}. {e.why}") from None
    if got.get("error"):
        raise Fail(502, f"{a['name']} couldn't make an ssh key: {got.get('why') or 'ssh-keygen failed'}.")
    keys = [{"type": p["type"], "blob": p["blob"], "default": k["file"] in ("id_ed25519", "id_ecdsa", "id_rsa")}
            for k in got.get("keys") or [] if (p := parse(k["line"].encode()))]
    kept.setdefault(a["id"], {})["keys"] = keys
    _save(kept)
    log.info("device map: made an ssh key on %s", a["id"])


def _write(b, content, new, a, on):
    try:
        done = on_device(b, {"write": base64.b64encode(new).decode(),
                             "was": hashlib.sha256(content).hexdigest()})
    except Unreachable as e:
        _last["map"] = None
        raise Fail(502, f"The change didn't go through cleanly. {e.why} Reload the map to see where "
                        "it stands.") from None
    if done.get("error") == "changed":
        raise Fail(409, f"{b['name']}'s keys changed while this was being done, so nothing was written. "
                        "Try again.")
    if not done.get("ok"):
        raise Fail(502, f"{b['name']} didn't confirm the change. Reload the map to see where it stands.")
    log.info("device map: %s -> %s turned %s (backup %s)", a["id"], b["id"], "on" if on else "off",
             done.get("backup") or "not needed: there was no file")


# Endpoints --------------------------------------------------------------------------------------

async def get_map(request):
    return web.json_response(await asyncio.to_thread(current, request.query.get("fresh") == "1"))


async def set_link(request):
    body = await _body(request)
    source, target, on = body.get("from"), body.get("to"), body.get("on")
    if not isinstance(source, str) or not isinstance(target, str) or not isinstance(on, bool):
        raise Fail(400, '"from" and "to" must be device ids, and "on" true or false.')
    # Shielded: a client that goes away mustn't leave the change half reported.
    work = asyncio.to_thread(change, source, target, on, body.get("confirm") is True)
    try:
        return web.json_response(await asyncio.shield(asyncio.ensure_future(work)))
    except NeedsYes as e:
        return web.json_response({"error": e.message, "confirm": True}, status=409)


def routes(app):
    app.router.add_get("/api/v2/device-map", get_map)
    app.router.add_post("/api/v2/device-map/link", set_link)
