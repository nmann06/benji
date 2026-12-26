"""benji/hub/device_map.py: the ssh map, with every device faked (no ssh, no real keys touched)."""

import asyncio
import base64
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from benji.hub import bus, device_map as dm, server
from benji.panel.server import Fail

TOKEN = "test-token-123"
HYDE, LAPTOP, QUATTRO, SPARE, MAC = "100.0.0.1", "100.0.0.2", "100.0.0.3", "100.0.0.4", "mac"
ALIASES = {"nates-laptop": LAPTOP, "quattro": QUATTRO, "jarvis-mac": MAC}


def blob(name):
    return base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + name.encode().ljust(32, b".")).decode()


def line(name, comment="someone", options=""):
    return f"{options}{' ' if options else ''}ssh-ed25519 {blob(name)} {comment}\n".encode()


GATE = 'from="100.0.0.3",restrict,command="/usr/bin/python3 -I gate.py quattro, \\"x\\" y"'


def peer(name, ip, os_="linux", online=True, **more):
    return {"HostName": name, "DNSName": f"{name.lower()}.tail.ts.net.", "OS": os_, "Online": online,
            "TailscaleIPs": [ip], "LastSeen": "2026-12-24T10:30:00.1Z", **more}


class World:
    """The devices, and what `run` answers for tailscale, ssh -G, journalctl and the scripts."""

    def __init__(self):
        self.peers = [peer("Nates-Laptop", LAPTOP, "windows"), peer("quattro", QUATTRO),
                      peer("Jarvis-PC", SPARE, online=False),
                      peer("funnel-ingress-node", "fd7a::1", "", ShareeNode=True, Tags=["tag:ingress"])]
        self.keys = {HYDE: {"benji_join": "hyde"}, QUATTRO: {"id_ed25519": "quattro", "benji": "gate"},
                     LAPTOP: {"id_ed25519": "laptop"}, SPARE: {}, MAC: {}}
        self.files = {HYDE: line("laptop") + b"\n" + line("quattro") + line("gate", "benji-device:quattro", GATE),
                      QUATTRO: line("hyde", "benji-join@hyde"), LAPTOP: b"", SPARE: line("hyde"),
                      MAC: line("hyde", "hyde-mac")}
        self.broken = {LAPTOP: "ssh: connect to host port 22: Connection timed out"}
        self.log = {LAPTOP: ["laptop"], QUATTRO: ["quattro", "gate"]}
        self.writes, self.stale, self.mac = [], False, False

    def run(self, args, stdin="", timeout=0):
        if args[0] == "tailscale":
            peers = {str(i): p for i, p in enumerate(self.peers)}
            return 0, json.dumps({"Self": peer("hyde", HYDE), "Peer": peers}), ""
        if args[:2] == ["ssh", "-G"]:
            if args[2] == "jarvis-mac" and self.mac:
                return 0, "user jarvis\nhostname 127.0.0.1\n", ""
            ip = ALIASES.get(args[2], args[2]) if args[2] != "jarvis-mac" else args[2]
            return 0, f"user nate\nhostname {ip}\n", ""
        if args[0] == "systemctl":
            return 0, "active\n", ""
        if args[0] == "journalctl":
            return 0, "".join(f"Accepted publickey for nate from {ip} port 5 ssh2: ED25519 "
                              f"{dm.fingerprint(blob(k))}\n" for ip, ks in self.log.items() for k in ks), ""
        ip = HYDE
        if args[0] == "ssh":
            ip = ALIASES.get(args[-2], args[-2])
        if ip in self.broken:
            return 255, "", self.broken[ip]
        if ip != HYDE and not any(e["blob"] == blob(k) and not e["limited"]
                                  for e in dm.entries(self.files[ip]) for k in self.keys[HYDE].values()):
            return 255, "", "nate@host: Permission denied (publickey)."
        req = json.loads(base64.b64decode(stdin.split("b64decode('" if "b64decode('" in stdin
                                                      else "FromBase64String('")[1].split("'")[0]))
        if req.get("keygen") and "id_ed25519" not in self.keys[ip]:
            self.keys[ip]["id_ed25519"] = "fresh-" + ip
        if "write" in req:
            if self.stale or req["was"] != dm.hashlib.sha256(self.files[ip]).hexdigest():
                return self.say({"error": "changed"})
            self.files[ip] = base64.b64decode(req["write"])
            self.writes.append(ip)
            return self.say({"ok": True, "backup": "b"})
        return self.say({"keys": [{"file": f, "line": line(k).decode()} for f, k in self.keys[ip].items()],
                         "auth": base64.b64encode(self.files[ip]).decode()})

    @staticmethod
    def say(o):
        return 0, "Welcome to Mint\n" + dm.MARK + base64.b64encode(json.dumps(o).encode()).decode() + "\n", ""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.world = World()
        for name, value in {"run": self.world.run, "STORE": self.tmp / "map.json", "JOINED": self.tmp}.items():
            p = mock.patch.object(dm, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.forget()

    def forget(self):
        dm._last.update(at=0.0, map=None)
        dm._log.update(at=0.0, found={})

    def link(self, a, b, m=None):
        m = m or dm.current(fresh=True)
        return next(x for x in m["links"] if (x["from"], x["to"]) == (a, b))

    def fails(self, status, *args, **kw):
        with self.assertRaises(Fail) as e:
            dm.change(*args, **kw)
        self.assertEqual(e.exception.status, status)
        return e.exception.message


class Keys(unittest.TestCase):
    def test_limits_are_seen_past_quotes_and_commas(self):
        self.assertTrue(dm.parse(line("a", "c", GATE))["limited"])
        self.assertTrue(dm.parse(line("a", "c", "restrict"))["limited"])
        self.assertFalse(dm.parse(line("a", "c", 'from="1.2.3.4,restrict",no-pty'))["limited"])
        self.assertFalse(dm.parse(line("a"))["limited"])

    def test_what_isnt_a_key(self):
        for text in (b"", b"# ssh-ed25519 AAAA x", b"nonsense", b"ssh-ed25519", b"ssh-ed25519 !!! x"):
            self.assertIsNone(dm.parse(text))

    def test_adding_then_removing_gives_back_the_same_bytes(self):
        for content in (b"", line("a") + b"\r\n# note\n" + line("g", "c", GATE), b"# \xff\x85 odd\n"):
            added = dm.with_key(content, dm.parse(line("new")), "quattro")
            self.assertIn(b"benji-map:quattro", added)
            self.assertEqual(dm.without_keys(added, {blob("new")}), content)

    def test_a_missing_last_newline_doesnt_join_two_keys(self):
        added = dm.with_key(line("a").rstrip(b"\n"), dm.parse(line("b")), "x")
        self.assertEqual([e["blob"] for e in dm.entries(added)], [blob("a"), blob("b")])

    def test_removing_leaves_the_limited_line_for_the_same_key(self):
        content = line("a", "c", GATE) + line("a")
        self.assertEqual(dm.without_keys(content, {blob("a")}), line("a", "c", GATE))


class Map(Base):
    def test_devices_come_from_tailscale_without_its_relays(self):
        found = dm.current()["devices"]
        self.assertEqual([d["id"] for d in found], ["hyde", "jarvis-pc", "nates-laptop", "quattro"])
        self.assertTrue(found[0]["hub"])
        self.world.peers.append(peer("newbox", "100.0.0.9", online=False))
        m = dm.current(fresh=True)
        self.assertEqual(len(m["devices"]), 5)
        self.assertEqual(len(m["links"]), 20)

    def test_laptop_key_is_known_from_hydes_login_log(self):
        link = self.link("nates-laptop", "hyde")
        self.assertTrue(link["on"] and link["available"])
        self.assertIn("Benji window", link["warning"])

    def test_the_benji_channel_isnt_an_arrow(self):
        self.world.files[HYDE] = line("laptop") + line("gate", "benji-device:quattro", GATE)
        self.assertFalse(self.link("quattro", "hyde")["on"])

    def test_matching_ignores_comments(self):
        self.world.files[HYDE] = line("stranger", "nate@quattro")
        m = dm.current()
        self.assertFalse(self.link("quattro", "hyde", m)["on"])
        self.assertEqual(m["devices"][0]["others"], ["nate@quattro"])

    def test_hydes_arrows_need_a_yes_and_cant_come_back(self):
        link = self.link("hyde", "quattro")
        self.assertTrue(link["on"] and link["locked"] and link["available"])
        self.assertIn("can't turn it back on", link["confirm"])
        self.assertIn("no keys at all", link["confirm"])  # hyde's is quattro's only key
        with self.assertRaises(dm.NeedsYes):
            dm.change("hyde", "quattro", False)
        self.assertEqual(self.world.writes, [])
        link = self.link("hyde", "quattro", dm.change("hyde", "quattro", False, confirm=True))
        self.assertEqual((link["state"], link["available"]), ("off", False))
        self.assertEqual(self.world.files[QUATTRO], b"")

    def test_no_ssh_server_says_so(self):
        for a in ("hyde", "quattro"):
            link = self.link(a, "nates-laptop")
            self.assertFalse(link["on"] or link["available"])
            self.assertIn("OpenSSH Server", link["why"])
        self.assertIn("OpenSSH Server", self.fails(409, "quattro", "nates-laptop", True))

    def test_offline_shows_what_was_last_read_and_cant_change(self):
        dm.current()
        self.world.peers[1]["Online"] = False
        m = dm.current(fresh=True)
        link = self.link("hyde", "quattro", m)
        self.assertTrue(link["on"])
        self.assertIn("offline", link["why"])
        # the change is made on hyde, so quattro being away doesn't stop its arrow into hyde
        self.assertTrue(self.link("quattro", "hyde", m)["available"])
        self.assertIsNotNone(self.link("nates-laptop", "quattro", m)["as_of"])
        self.assertIsNone(self.link("nates-laptop", "jarvis-pc", m)["on"])
        self.assertIn("offline", self.fails(409, "nates-laptop", "quattro", True))

    def test_a_device_without_a_key(self):
        self.world.keys[QUATTRO], self.world.log = {}, {LAPTOP: ["laptop"]}
        m = dm.current()
        self.assertEqual([d["key"] for d in m["devices"] if d["id"] == "quattro"], ["none"])
        link = self.link("quattro", "hyde", m)
        # its Benji channel is there, so it's restricted, and full ssh needs a yes
        self.assertEqual((link["state"], link["available"], link["makes_key"]), ("restricted", True, True))
        self.assertIn("full ssh", self.fails(409, "quattro", "hyde", True))
        self.assertNotIn("id_ed25519", self.world.keys[QUATTRO])  # nothing made before the yes
        dm.change("quattro", "hyde", True, confirm=True)
        self.assertIn("id_ed25519", self.world.keys[QUATTRO])
        self.assertIn(line("fresh-" + QUATTRO, "benji-map:quattro"), self.world.files[HYDE])
        self.assertEqual(self.link("quattro", "hyde")["state"], "on")

    def test_a_reading_is_reused_for_a_moment(self):
        with mock.patch.object(dm, "probe", wraps=dm.probe) as probe:
            dm.current(), dm.current()
            self.assertEqual(probe.call_count, 4)

    def test_nothing_private_is_kept(self):
        dm.current()
        self.assertEqual(dm.STORE.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("PRIVATE", dm.STORE.read_text())


class Change(Base):
    def test_on_and_off_again(self):
        before = self.world.files[QUATTRO]
        m = dm.change("nates-laptop", "quattro", True)
        self.assertTrue(self.link("nates-laptop", "quattro", m)["on"])
        self.assertIn(b"benji-map:nates-laptop", self.world.files[QUATTRO])
        dm.change("nates-laptop", "quattro", True)  # already on: nothing written
        self.assertEqual(self.world.writes, [QUATTRO])
        dm.change("nates-laptop", "quattro", False)
        self.assertEqual(self.world.files[QUATTRO], before)

    def test_cutting_hyde_needs_a_yes_and_leaves_the_benji_channel(self):
        self.assertIn("dashboard", self.fails(409, "quattro", "hyde", False))
        self.assertEqual(self.world.writes, [])
        dm.change("quattro", "hyde", False, confirm=True)
        self.assertEqual(self.world.files[HYDE],
                         line("laptop") + b"\n" + line("gate", "benji-device:quattro", GATE))
        link = self.link("quattro", "hyde")
        self.assertEqual(link["state"], "restricted")  # its Benji channel is left
        self.assertIn("One fixed command", link["restriction"])
        # turning it back on gives full ssh again, so that needs a yes too
        self.assertIn("full ssh", self.fails(409, "quattro", "hyde", True))
        self.assertTrue(self.link("quattro", "hyde", dm.change("quattro", "hyde", True, confirm=True))["on"])

    def test_the_laptop_can_be_turned_back_on(self):
        dm.change("nates-laptop", "hyde", False, confirm=True)
        self.forget()  # and after a hub restart too
        self.assertTrue(self.link("nates-laptop", "hyde", dm.change("nates-laptop", "hyde", True))["on"])

    def test_a_file_that_changed_meanwhile_isnt_written(self):
        self.world.stale = True
        self.assertIn("nothing was written", self.fails(409, "nates-laptop", "quattro", True))
        self.assertEqual(self.world.writes, [])

    def test_a_limited_key_isnt_turned_into_a_login(self):
        self.world.files[QUATTRO] += line("laptop", "c", "restrict")
        self.assertIn("limits", self.fails(409, "nates-laptop", "quattro", True))

    def test_a_key_shared_with_hyde_isnt_removed(self):
        self.world.log[LAPTOP], self.world.files[HYDE] = ["hyde"], line("hyde")
        self.assertIn("locks hyde", self.fails(409, "nates-laptop", "quattro", False))
        self.assertEqual(self.world.writes, [])

    def test_unknown_devices(self):
        self.fails(404, "nope", "hyde", True)
        self.fails(404, "hyde", "hyde", True)

    def test_a_limited_key_shows_as_restricted(self):
        self.world.files[QUATTRO] += line("laptop", "c", "restrict")
        link = self.link("nates-laptop", "quattro")
        self.assertEqual((link["state"], link["on"], link["restricted"]), ("restricted", False, True))
        self.assertIn("no terminal", link["restriction"])

    def test_a_key_goes_back_with_its_options(self):
        opts = 'from="100.0.0.2",no-pty'
        self.world.files[QUATTRO] += line("laptop", "kept comment", opts)
        before = self.world.files[QUATTRO]
        self.assertEqual(self.link("nates-laptop", "quattro")["state"], "on")
        dm.change("nates-laptop", "quattro", False)
        self.assertNotIn(blob("laptop").encode(), self.world.files[QUATTRO])
        self.forget()  # remembered across a hub restart
        dm.change("nates-laptop", "quattro", True)
        self.assertEqual(self.world.files[QUATTRO], before)
        self.assertNotIn(b"benji-map:", self.world.files[QUATTRO])

    def test_the_last_key_needs_a_yes(self):
        self.world.files[QUATTRO] = line("hyde") + line("laptop")
        dm.change("nates-laptop", "quattro", False)  # hyde's line stays, so no yes is needed
        self.assertEqual(self.world.files[QUATTRO], line("hyde"))
        self.world.keys[HYDE], self.world.files[QUATTRO] = {"benji_join": "laptop"}, line("laptop")
        self.assertIn("no keys at all", self.fails(409, "nates-laptop", "quattro", False))
        self.assertEqual(self.world.files[QUATTRO], line("laptop"))

class Extras(Base):
    def test_the_mac_vm_is_a_device_through_hyde(self):
        self.world.mac = True
        m = dm.current(fresh=True)
        mac = next(d for d in m["devices"] if d["id"] == "mac-vm")
        self.assertEqual((mac["via"], mac["os"], mac["sshd"], mac["key"]), ("hyde", "macos", True, "none"))
        self.assertNotIn("alias", mac)
        self.assertTrue(self.link("hyde", "mac-vm", m)["on"])
        link = self.link("nates-laptop", "mac-vm", m)
        self.assertEqual((link["state"], link["available"], link["confirm"]), ("off", True, None))
        before = self.world.files[MAC]
        dm.change("nates-laptop", "mac-vm", True)
        self.assertIn(b"benji-map:nates-laptop", self.world.files[MAC])
        dm.change("nates-laptop", "mac-vm", False)
        self.assertEqual(self.world.files[MAC], before)

    def test_no_mac_vm_without_its_ssh_alias(self):
        self.assertNotIn("mac-vm", [d["id"] for d in dm.current()["devices"]])

    def test_phones_have_no_arrows_to_change(self):
        self.world.peers.append(peer("Nates-iPhone", "100.0.0.8", "iOS"))
        m = dm.current(fresh=True)
        phone = next(d for d in m["devices"] if d["id"] == "nates-iphone")
        self.assertFalse(phone["sshd"])
        for l in m["links"]:
            if "nates-iphone" in (l["from"], l["to"]):
                self.assertEqual((l["state"], l["available"]), ("off", False))

    def test_sshd_is_reported(self):
        by = {d["id"]: d["sshd"] for d in dm.current()["devices"]}
        self.assertEqual(by, {"hyde": True, "jarvis-pc": None, "nates-laptop": False, "quattro": True})


class UnixScript(unittest.TestCase):
    """The script itself, run here with a scratch home folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ssh = Path(tmp.name) / ".ssh"
        self.home = tmp.name

    def go(self, request):
        r = subprocess.run(dm.UNIX_COMMAND.split(), input=dm.script(False, request), text=True,
                           capture_output=True, env={**os.environ, "HOME": self.home})
        out = [x for x in r.stdout.splitlines() if x.startswith(dm.MARK)]
        self.assertTrue(out, r.stderr)
        return json.loads(base64.b64decode(out[0][len(dm.MARK):]))

    def write(self, new, was):
        return self.go({"write": base64.b64encode(new).decode(), "was": dm.hashlib.sha256(was).hexdigest()})

    def test_reads_writes_and_backs_up(self):
        self.assertEqual(self.go({})["auth"], "")
        self.assertIsNone(self.write(b"one\n", b"")["backup"])
        path = self.ssh / "authorized_keys"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.ssh.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.write(b"two\n", b"stale"), {"error": "changed"})
        names = [self.write(b"two\n", b"one\n")["backup"], self.write(b"three\n", b"two\n")["backup"]]
        self.assertEqual([(self.ssh / n).read_bytes() for n in names], [b"one\n", b"two\n"])
        self.assertEqual(path.read_bytes(), b"three\n")

    def test_public_keys_only(self):
        self.ssh.mkdir()
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.ssh / "id_ed25519"], check=True)
        (self.ssh / "orphan.pub").write_text("ssh-ed25519 AAAA nobody\n")
        with_pub = self.go({})
        self.assertEqual([k["file"] for k in with_pub["keys"]], ["id_ed25519"])
        self.assertNotIn("PRIVATE", json.dumps(with_pub))
        (self.ssh / "id_ed25519.pub").unlink()  # worked out from the private key, still public only
        again = self.go({})["keys"][0]["line"]
        self.assertEqual(again.split()[:2], with_pub["keys"][0]["line"].split()[:2])

    def test_makes_a_key_only_when_there_is_none(self):
        made = self.go({"keygen": "benji-map:test"})["keys"]
        self.assertEqual([k["file"] for k in made], ["id_ed25519"])
        self.assertIn("benji-map:test", made[0]["line"])
        self.assertEqual(self.go({"keygen": "benji-map:other"})["keys"], made)  # never replaced


class Endpoints(Base):
    def test_over_http(self):
        async def go():
            c = TestClient(TestServer(server.create_app(TOKEN, poll=False)))
            await c.start_server()
            auth = {"Authorization": f"Bearer {TOKEN}"}
            try:
                self.assertEqual((await c.get("/api/v2/device-map")).status, 401)
                r = await c.get("/api/v2/device-map", headers=auth)
                self.assertEqual((r.status, len((await r.json())["links"])), (200, 12))
                body = {"from": "quattro", "to": "hyde", "on": False}
                self.assertEqual((await c.post("/api/v2/device-map/link", json=body)).status, 401)
                r = await c.post("/api/v2/device-map/link", headers=auth, json=body)
                self.assertEqual(r.status, 409)
                self.assertIn("dashboard", (await r.json())["error"])
                self.assertIs((await r.json())["confirm"], True)
                r = await c.post("/api/v2/device-map/link", headers=auth, json={**body, "confirm": True})
                self.assertEqual(r.status, 200)
                self.assertFalse(self.link("quattro", "hyde", await r.json())["on"])
                r = await c.post("/api/v2/device-map/link", headers=auth, json={"from": "quattro"})
                self.assertEqual(r.status, 400)
            finally:
                await c.close()
                bus.reset()
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
