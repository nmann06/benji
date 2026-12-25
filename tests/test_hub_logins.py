"""benji/hub/logins.py: the logins and API status rows, their heads-ups, and GET /api/v2/logins.
Everything runs on temporary files with made-up tokens; nothing touches the network or ssh."""

import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from aiohttp.test_utils import TestClient, TestServer

from benji.hub import bus, logins, server

DAY = 86400
NOW = 1_800_000_000  # 2027-01-15
TZ = ZoneInfo("America/Toronto")
SECRETS = ["sk-ant-oat-LIVE-SECRET", "sk-ant-ort-LIVE-REFRESH", "MOM-ACCESS-SECRET", "MOM-REFRESH-SECRET",
           "GOOGLE-REFRESH-SECRET", "ya29.GOOGLE-ACCESS", "SPOTIFY-SECRET", "TRELLO-TOKEN-SECRET",
           "ghp_GITHUBSECRET"]


def oauth(access, refresh, uuid, expires, hard, ended=None):
    o = {"accessToken": access, "refreshToken": refresh, "accountUuid": uuid,
         "expiresAt": expires * 1000, "refreshTokenExpiresAt": hard * 1000}
    if ended:
        o["loginEnded"] = ended
    return o


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="benji-logins-"))
        self.root, self.home = self.tmp / "benji", self.tmp / "home"
        (self.root / "data").mkdir(parents=True)
        self.claude = self.home / ".claude"
        (self.claude / "benji-accounts").mkdir(parents=True)
        patches = [mock.patch.object(logins, "ROOT", self.root), mock.patch.object(logins, "HOME", self.home),
                   mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude)}),
                   mock.patch.object(logins, "_tz", lambda: TZ)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        logins._tailscale.update(at=0.0, status=None)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def write(self, path, data):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data) if not isinstance(data, str) else data)
        return path

    def accounts(self, live_hard=NOW + 28 * DAY, mom_hard=NOW + 20 * DAY, nate_saved_ended=True):
        # Live: a fresh Nate login. Saved nate.json: an older, ended one. Saved mom.json.
        self.write(self.claude / ".credentials.json",
                   {"claudeAiOauth": oauth("sk-ant-oat-LIVE-SECRET", "sk-ant-ort-LIVE-REFRESH", "u-nate",
                                           NOW + 8 * 3600, live_hard)})
        self.write(self.claude / ".claude.json", {})
        self.write(self.claude / "benji-accounts" / "nate.json",
                   {"credentials": {"claudeAiOauth": oauth("old", "old-r", "u-nate", 0, NOW - DAY,
                                                           "time_limit" if nate_saved_ended else None)},
                    "oauthAccount": {"accountUuid": "u-nate"}})
        self.write(self.claude / "benji-accounts" / "mom.json",
                   {"credentials": {"claudeAiOauth": oauth("MOM-ACCESS-SECRET", "MOM-REFRESH-SECRET", "u-mom",
                                                           NOW - 3 * DAY, mom_hard)},
                    "oauthAccount": {"accountUuid": "u-mom"}})

    def health(self, **statuses):
        results = [{"id": i, "group": "Connections", "name": i, "status": s, "detail": f"{i} is {s}.", "fix": ""}
                   for i, s in statuses.items()]
        self.write(self.root / "data" / "health.json", {"t": time.time(), "results": results})


class Judging(unittest.TestCase):
    def test_worst_first(self):
        self.assertEqual(logins.judge(NOW - 1, "ok", NOW), "expired")
        self.assertEqual(logins.judge(None, "ok", NOW, ended=True), "expired")
        self.assertEqual(logins.judge(NOW + 2 * DAY, "down", NOW), "down")
        self.assertEqual(logins.judge(NOW + 6 * DAY, "ok", NOW), "expiring")
        self.assertEqual(logins.judge(NOW + 8 * DAY, "ok", NOW), "ok")
        self.assertEqual(logins.judge(None, None, NOW, known=False), "unknown")
        self.assertEqual(logins.judge(None, None, NOW), "ok")

    def test_times(self):
        self.assertEqual(logins._secs(1_800_000_000_000), 1_800_000_000)
        self.assertEqual(logins._secs(1_800_000_000), 1_800_000_000)
        self.assertEqual(logins._secs("2027-04-18T22:00:25Z"),
                         int(datetime(2027, 4, 18, 22, 0, 25, tzinfo=timezone.utc).timestamp()))
        self.assertEqual(logins._secs("2027-01-01 00:00:00 UTC"),
                         int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()))
        self.assertIsNone(logins._secs(0))
        self.assertIsNone(logins._secs("nonsense"))


class ClaudeLogins(Base):
    def test_signed_in_account_reads_the_live_file_not_its_stale_saved_copy(self):
        self.accounts()
        rows = {r["id"]: r for r in logins.claude_hyde(NOW, {})}
        self.assertEqual(set(rows), {"claude-hyde-nate", "claude-hyde-mom"})
        nate = rows["claude-hyde-nate"]
        self.assertEqual(nate["status"], "ok")  # the saved copy's ended login is ignored
        self.assertEqual(nate["sign_in_by"], NOW + 28 * DAY)
        self.assertEqual(nate["renews"], NOW + 8 * 3600)
        self.assertTrue(nate["auto"])
        self.assertIn("claude auth login", nate["fix"])
        mom = rows["claude-hyde-mom"]
        self.assertEqual((mom["status"], mom["sign_in_by"], mom["renews"], mom["auto"]),
                         ("ok", NOW + 20 * DAY, None, False))
        self.assertIn("/account mom", mom["fix"])

    def test_expiring_and_ended(self):
        self.accounts(live_hard=NOW + 2 * DAY, mom_hard=NOW - DAY)
        rows = {r["id"]: r for r in logins.claude_hyde(NOW, {})}
        self.assertEqual(rows["claude-hyde-nate"]["status"], "expiring")
        self.assertEqual(rows["claude-hyde-mom"]["status"], "expired")

    def test_live_login_that_ended(self):
        self.accounts()
        live = json.loads((self.claude / ".credentials.json").read_text())
        live["claudeAiOauth"]["loginEnded"] = "time_limit"
        self.write(self.claude / ".credentials.json", live)
        nate = next(r for r in logins.claude_hyde(NOW, {}) if r["id"] == "claude-hyde-nate")
        self.assertEqual(nate["status"], "expired")
        self.assertIn("time limit", nate["detail"])

    def test_remote_devices_keep_the_last_answer_when_unreachable(self):
        self.accounts()
        fields = {"expiresAt": (NOW + 3600) * 1000, "refreshTokenExpiresAt": (NOW + 5 * DAY) * 1000,
                  "accountUuid": "u-mom", "mtime": NOW - 600}
        done = logins.refresh_remote(NOW, readers={"quattro": lambda: fields})
        self.assertEqual(done, {"quattro": True})
        self.assertEqual(logins.refresh_remote(NOW + 60, readers={"quattro": lambda: fields}), {})  # not due

        def gone():
            raise RuntimeError("isn't reachable over ssh")
        later = NOW + logins.SSH_EVERY + 1
        self.assertEqual(logins.refresh_remote(later, readers={"quattro": gone}), {"quattro": False})
        rows = {r["device"]: r for r in logins.claude_remote(later, logins.load_state())}
        q = rows["quattro"]
        self.assertEqual((q["name"], q["status"], q["sign_in_by"]), ("Claude Code: Mom", "expiring", NOW + 5 * DAY))
        self.assertIn("isn't reachable", q["detail"])
        self.assertEqual(rows["laptop"]["status"], "unknown")  # never read

    def test_ssh_output_is_cut_to_the_expiry_fields(self):
        out = mock.Mock(returncode=0, stdout='noise\n{"expiresAt": 1, "accessToken": "LEAK", "mtime": 2}\n')
        with mock.patch.object(logins.subprocess, "run", return_value=out):
            self.assertEqual(logins.read_quattro(), {"expiresAt": 1, "mtime": 2})
        with mock.patch.object(logins.subprocess, "run", return_value=mock.Mock(returncode=255, stdout="")):
            with self.assertRaisesRegex(RuntimeError, "reachable"):
                logins.read_laptop()


class Services(Base):
    def test_google_spotify_and_health(self):
        self.write(self.root / ".google_token.json",
                   {"token": "ya29.GOOGLE-ACCESS", "refresh_token": "GOOGLE-REFRESH-SECRET",
                    "expiry": "2027-01-15T09:00:00Z"})
        self.write(self.root / "data" / "spotify-token.json",
                   {"access_token": "SPOTIFY-SECRET", "refresh_token": "SPOTIFY-SECRET", "expires_at": NOW + 3000})
        self.health(**{"int-google": "ok", "int-spotify": "down"})
        g = logins.google(NOW, logins._health(), logins.load_state())[0]
        self.assertEqual((g["status"], g["auto"]), ("ok", True))
        self.assertIn("Testing mode", g["detail"])
        state = logins.load_state()
        self.assertEqual(len(state["google"]["fp"]), 12)
        # Eight days on, the same refresh token still works: the app is published.
        g = logins.google(NOW + 8 * DAY, logins._health(), logins.load_state())[0]
        self.assertIn("published", g["detail"])
        s = logins.spotify(NOW, logins._health())[0]
        self.assertEqual(s["status"], "down")
        self.assertEqual(s["detail"], "int-spotify is down.")

    def test_old_health_scan_says_nothing(self):
        self.write(self.root / "data" / "health.json",
                   {"t": time.time() - 3 * 3600, "results": [{"id": "int-google", "status": "down"}]})
        self.assertEqual(logins._health(), {})

    def test_plain_keys_and_other_connections(self):
        self.health(**{"int-anthropic": "ok", "int-imessage": "down", "int-onq": "ok"})
        rows = {r["id"]: r for r in logins.plain_keys(NOW, logins._health(), {"ANTHROPIC_API_KEY": "x"})}
        self.assertEqual(rows["anthropic"]["status"], "ok")
        self.assertIsNone(rows["anthropic"]["sign_in_by"])
        self.assertEqual(rows["health-int-imessage"]["status"], "down")
        self.assertEqual(rows["health-int-imessage"]["group"], "Other sign-ins")
        self.assertNotIn("health-int-onq", rows)  # has its own row

    def test_onedrive_estimate(self):
        token = self.write(self.home / ".config" / "onedrive" / "refresh_token", "x")
        os.utime(token, (NOW - 85 * DAY, NOW - 85 * DAY))
        r = logins.onedrive(NOW, {})[0]
        self.assertEqual((r["status"], r["estimated"]), ("expiring", True))
        self.assertEqual(r["sign_in_by"], NOW + 5 * DAY)

    def test_network_checks_are_cached_and_retried(self):
        calls = []

        def trello():
            calls.append(1)
            return {"expires": None, "never": True}
        self.assertEqual(logins.refresh_net(NOW, {"trello": trello}), {"trello": True})
        self.assertEqual(logins.refresh_net(NOW + 3600, {"trello": trello}), {})
        self.assertEqual(len(calls), 1)

        def broken():
            raise RuntimeError("Trello didn't answer (ConnectionError)")
        later = NOW + logins.NET_EVERY + 1
        self.assertEqual(logins.refresh_net(later, {"trello": broken}), {"trello": False})
        net = logins.load_state()["net"]["trello"]
        self.assertTrue(net["never"])  # the last good answer stays
        self.assertIn("didn't answer", net["error"])
        rows = logins.trello(later, {}, logins.load_state(), {"TRELLO_KEY": "k", "TRELLO_TOKEN": "t"})
        self.assertEqual(rows[0]["status"], "ok")

    def test_trello_and_github_answers(self):
        with mock.patch("requests.get", return_value=mock.Mock(status_code=200, json=lambda: {"dateExpires": None})):
            self.assertEqual(logins.check_trello({"TRELLO_KEY": "k", "TRELLO_TOKEN": "TRELLO-TOKEN-SECRET"}),
                             {"expires": None, "never": True})
        self.write(self.home / ".git-credentials", "https://someone:ghp_GITHUBSECRET@github.com\n")
        reply = mock.Mock(status_code=200, headers={"github-authentication-token-expiration": "2027-01-17 00:00:00 UTC"})
        with mock.patch("requests.get", return_value=reply):
            got = logins.check_github()
        self.assertFalse(got["never"])
        with mock.patch("requests.get", return_value=mock.Mock(status_code=401, headers={})):
            self.assertEqual(logins.check_github(), {"refused": True})

    def test_school_cookie_from_the_browser_profile(self):
        db = self.root / "data" / "onq-profile" / "Default" / "Cookies"
        db.parent.mkdir(parents=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, expires_utc INTEGER, last_update_utc INTEGER)")
        chrome = lambda t: int((t + 11644473600) * 1_000_000)  # noqa: E731
        con.execute("INSERT INTO cookies VALUES ('.login.microsoftonline.com', 'ESTSAUTHPERSISTENT', ?, ?)",
                    (chrome(NOW + 2 * DAY), chrome(NOW - DAY)))
        con.commit()
        con.close()
        self.assertEqual(logins.microsoft_cookie("onq"), (NOW + 2 * DAY, NOW - DAY))
        # Smith signs in with a password, so its cookie isn't a deadline.
        self.write(self.root / "data" / "smith-cookies.json",
                   [{"name": "ESTSAUTHPERSISTENT", "domain": ".login.microsoftonline.com", "expires": NOW + DAY}])
        rows = {r["id"]: r for r in logins.school(NOW, {}, {"SMITH_USER": "u", "SMITH_PASSWORD": "p"})}
        self.assertEqual((rows["onq"]["status"], rows["onq"]["sign_in_by"]), ("expiring", NOW + 2 * DAY))
        self.assertIsNone(rows["smith"]["sign_in_by"])
        rows = {r["id"]: r for r in logins.school(NOW, {}, {})}
        self.assertEqual(rows["smith"]["sign_in_by"], NOW + DAY)

    def test_tailscale(self):
        status = {"Self": {"HostName": "hyde", "KeyExpiry": "2027-04-18T22:00:25Z", "Online": True, "OS": "linux"},
                  "Peer": {"a": {"HostName": "funnel-ingress-node", "KeyExpiry": "2027-01-16T00:00:00Z"},
                           "b": {"HostName": "Nates-Laptop", "KeyExpiry": "2027-01-17T00:00:00Z", "OS": "windows"},
                           "c": {"HostName": "quattro", "KeyExpiry": None},
                           "d": {"HostName": "old", "KeyExpiry": "2026-01-01T00:00:00Z", "Expired": True}}}
        rows = {r["device"]: r for r in logins.tailscale(NOW, status)}
        self.assertEqual(set(rows), {"hyde", "laptop", "old"})
        self.assertEqual(rows["hyde"]["status"], "ok")
        self.assertEqual(rows["laptop"]["status"], "expiring")
        self.assertIn("tray", rows["laptop"]["fix"])
        self.assertEqual(rows["old"]["status"], "expired")
        self.assertEqual(logins.tailscale(NOW, None)[0]["status"], "unknown")


class HeadsUp(Base):
    def row(self, hard, id="claude-hyde-mom", status=None):
        return {"id": id, "name": "Claude Code: Mom (saved)", "device": "hyde", "sign_in_by": hard,
                "status": status or logins.judge(hard, None, NOW), "estimated": False,
                "fix": "`/account mom` in a Benji window"}

    def test_three_days_before_then_on_the_day_once_each(self):
        hard = int(datetime(2027, 1, 18, 16, 50, tzinfo=TZ).timestamp())
        sent = []
        send = lambda t: sent.append(t) or True  # noqa: E731
        early = hard - 5 * DAY
        self.assertEqual(logins.heads_up([self.row(hard)], early, send, TZ), [])
        soon = hard - 2 * DAY - 3600
        got = logins.heads_up([self.row(hard)], soon, send, TZ)
        self.assertEqual(len(got), 1)
        self.assertIn("needs signing in again by Mon 18 Jan 16:50", got[0])
        self.assertIn("/account mom", got[0])
        self.assertEqual(logins.heads_up([self.row(hard)], soon + 3600, send, TZ), [])  # once
        morning = int(datetime(2027, 1, 18, 8, 0, tzinfo=TZ).timestamp())
        got = logins.heads_up([self.row(hard)], morning, send, TZ)
        self.assertEqual(len(got), 1)
        self.assertIn("runs out today at 16:50", got[0])
        self.assertEqual(logins.heads_up([self.row(hard)], hard + 60, send, TZ), [])  # the day was told
        self.assertEqual(len(sent), 2)

    def test_a_new_expiry_date_is_told_again_and_a_failed_post_is_retried(self):
        hard = NOW + DAY
        self.assertEqual(logins.heads_up([self.row(hard)], NOW, lambda t: False, TZ), [])
        self.assertEqual(len(logins.heads_up([self.row(hard)], NOW, lambda t: True, TZ)), 1)
        self.assertEqual(len(logins.heads_up([self.row(hard + 30 * DAY - DAY)], NOW + 27 * DAY,
                                             lambda t: True, TZ)), 1)

    def test_already_expired_is_told_once(self):
        sent = logins.heads_up([self.row(NOW - DAY)], NOW, lambda t: True, TZ)
        self.assertEqual(len(sent), 1)
        self.assertIn("has run out", sent[0])
        self.assertEqual(logins.heads_up([self.row(NOW - DAY)], NOW + 600, lambda t: True, TZ), [])

    def test_rows_without_a_hard_date_are_never_told(self):
        self.assertEqual(logins.heads_up([self.row(None, status="down")], NOW, lambda t: True, TZ), [])


class Route(Base):
    def test_get_logins_has_rows_and_no_secrets(self):
        self.accounts()
        self.write(self.root / ".google_token.json",
                   {"token": "ya29.GOOGLE-ACCESS", "refresh_token": "GOOGLE-REFRESH-SECRET", "expiry": "2027-01-15T09:00:00Z"})
        self.write(self.root / ".env", "TRELLO_KEY=k\nTRELLO_TOKEN=TRELLO-TOKEN-SECRET\nANTHROPIC_API_KEY=sk-x\n")
        self.write(self.home / ".git-credentials", "https://someone:ghp_GITHUBSECRET@github.com\n")
        self.health(**{"int-anthropic": "ok", "int-google": "ok", "int-trello": "ok"})
        logins._tailscale.update(at=time.time(), status={"Self": {"HostName": "hyde", "KeyExpiry": "2099-01-01T00:00:00Z"}})
        bus.reset()

        async def go():
            c = TestClient(TestServer(server.create_app("tok", poll=False)))
            await c.start_server()
            try:
                self.assertEqual((await c.get("/api/v2/logins")).status, 401)
                r = await c.get("/api/v2/logins", headers={"Authorization": "Bearer tok"})
                self.assertEqual(r.status, 200)
                return await r.text()
            finally:
                await c.close()
        text = asyncio.run(go())
        body = json.loads(text)
        self.assertEqual(body["warn_days"], 7)
        ids = [r["id"] for r in body["rows"]]
        for want in ("claude-hyde-nate", "claude-hyde-mom", "claude-quattro", "claude-laptop", "anthropic",
                     "google", "trello", "github", "tailscale-hyde"):
            self.assertIn(want, ids)
        for r in body["rows"]:
            self.assertIn(r["status"], logins.STATUSES)
            self.assertIn(r["group"], logins.GROUPS)
            self.assertEqual(set(r), {"id", "name", "group", "device", "status", "detail", "renews", "auto",
                                      "sign_in_by", "estimated", "last_refreshed", "fix", "checked"})
        groups = [logins.GROUPS.index(r["group"]) for r in body["rows"]]
        self.assertEqual(groups, sorted(groups))
        for secret in SECRETS + ["sk-x"]:
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, logins.state_file().read_text() if logins.state_file().exists() else "")


if __name__ == "__main__":
    unittest.main()
