"""Instagram DM notifications (jarvis.instagram): what each kind of message shows as, which
messages are posted (not the owner's own, the bridge bot's or old ones), how a batch becomes
posts, the bridge's connection notices, and that the listener only reads.

Usage: python -m unittest tests.test_instagram (the homeserver is faked; nothing is sent)
"""

import json
import unittest
from unittest import mock

from jarvis import instagram

ME = "@nate:hyde.local"
BOT = "@instagrambot:hyde.local"
ALEX = "@instagram_111:hyde.local"
SAM = "@instagram_222:hyde.local"
NOW = 1_800_000_000  # seconds
TS = NOW * 1000 - 60_000  # a minute ago, in ms


def msg(content, sender=ALEX, ts=TS, type="m.room.message"):
    return {"type": type, "sender": sender, "origin_server_ts": ts, "content": content,
            "event_id": f"$e{id(content)}"}


def text(body, **kw):
    return msg({"msgtype": "m.text", "body": body}, **kw)


def state(type, content, key=""):
    return {"type": type, "state_key": key, "sender": BOT, "content": content}


BRIDGE = state("m.bridge", {"protocol": {"id": "instagram"}}, "fi.mau.instagram://instagram/111")


def portal(name, members):
    return [BRIDGE, state("m.room.name", {"name": name}),
            *(state("m.room.member", {"membership": "join", "displayname": n}, u)
              for u, n in members.items())]


class Describe(unittest.TestCase):
    def check(self, content, expected, type="m.room.message"):
        self.assertEqual(instagram.describe(msg(content, type=type)), expected)

    def test_text_is_whole(self):
        long = "word " * 500
        self.check({"msgtype": "m.text", "body": long}, long.strip())
        self.check({"msgtype": "m.text", "body": "line one\nline two"}, "line one\nline two")

    def test_media(self):
        self.check({"msgtype": "m.image", "body": "image.jpg", "url": "mxc://x"}, "[photo]")
        self.check({"msgtype": "m.video", "body": "video.mp4"}, "[video]")
        self.check({"msgtype": "m.audio", "body": "audio.ogg", "org.matrix.msc3245.voice": {}},
                   "[voice message]")
        self.check({"msgtype": "m.audio", "body": "song.mp3"}, "[audio]")
        self.check({"msgtype": "m.video", "body": "gif.mp4", "fi.mau.loop": True,
                    "info": {"fi.mau.gif": True}}, "[GIF]")
        self.check({"msgtype": "m.image", "body": "sticker.webp"}, "[sticker]", type="m.sticker")
        self.check({"msgtype": "m.file", "body": "notes.pdf"}, "[file]")

    def test_caption(self):
        self.check({"msgtype": "m.image", "body": "look at this", "filename": "image.jpg"},
                   "[photo] look at this")

    def test_shared_reels_posts_and_stories(self):
        reel = "**Funny cat**\n\nhttps://www.instagram.com/reel/AbC123/"
        self.check({"msgtype": "m.video", "body": reel,
                    "external_url": "https://www.instagram.com/reel/AbC123/?igsh=x"}, f"[reel] {reel}")
        self.check({"msgtype": "m.image", "body": "a post",
                    "external_url": "https://www.instagram.com/p/XyZ/"}, "[post] a post")
        self.check({"msgtype": "m.image", "body": "",
                    "external_url": "https://www.instagram.com/stories/sam/3141/?reel_id=1"}, "[story]")
        self.check({"msgtype": "m.text", "body": "https://example.com",
                    "external_url": "https://example.com/page"}, "[link] https://example.com")

    def test_bridge_stand_ins(self):
        self.check({"msgtype": "m.notice", "body": "This image can only be viewed once. Use the "
                    "Instagram app to view."},
                   "_This image can only be viewed once. Use the Instagram app to view._")

    def test_reply_fallback_dropped(self):
        self.check({"msgtype": "m.text", "body": "> <@instagram_9:hyde.local> earlier\n\nyes!",
                    "m.relates_to": {"m.in_reply_to": {"event_id": "$x"}}}, "yes!")

    def test_edits_skipped(self):
        self.check({"msgtype": "m.text", "body": "* fixed", "m.new_content": {"body": "fixed"},
                    "m.relates_to": {"rel_type": "m.replace", "event_id": "$x"}}, None)
        self.check({"msgtype": "m.text", "body": ""}, None)


class Incoming(unittest.TestCase):
    def test_someone_else(self):
        self.assertTrue(instagram.incoming(text("hi"), ME, NOW))

    def test_not_own_bot_or_old(self):
        self.assertFalse(instagram.incoming(text("hi", sender=ME), ME, NOW))  # sent from the app
        self.assertFalse(instagram.incoming(text("hi", sender=BOT), ME, NOW))
        self.assertFalse(instagram.incoming(text("hi", ts=(NOW - instagram.MAX_AGE - 1) * 1000), ME, NOW))
        own = msg({"msgtype": "m.text", "body": "hi", "fi.mau.double_puppet_source": "mautrix-instagram"})
        self.assertFalse(instagram.incoming(own, ME, NOW))


class Compose(unittest.TestCase):
    def test_dm(self):
        self.assertEqual(instagram.compose([("Alex", "Alex", "hey")]), ["📸 **Alex**: hey"])

    def test_group_names_the_chat(self):
        self.assertEqual(instagram.compose([("Ultimate", "Sam", "practice at 6")]),
                         ["📸 **Sam** in **Ultimate**: practice at 6"])

    def test_back_to_back_share_a_post(self):
        self.assertEqual(instagram.compose([("Alex", "Alex", "hey"), ("Alex", "Alex", "[photo]"),
                                            ("Ultimate", "Sam", "yo"), ("Alex", "Alex", "?")]),
                         ["📸 **Alex**: hey\n[photo]", "📸 **Sam** in **Ultimate**: yo", "📸 **Alex**: ?"])


class Notices(unittest.TestCase):
    def notice(self, state_event, **kw):
        return msg({"msgtype": "m.text", "body": f"State update for nate: `{state_event}`",
                    "fi.mau.bridge_state": {"state_event": state_event, **kw}}, sender=BOT)

    def test_bad_credentials(self):
        post = instagram.bridge_notice(self.notice("BAD_CREDENTIALS", error="ig-checkpoint",
                                                   message="Please log in to Instagram"), ME)
        self.assertIn("BAD_CREDENTIALS: Please log in to Instagram", post)
        self.assertIn("docs/instagram.md", post)

    def test_connected_again(self):
        self.assertIn("connected again", instagram.bridge_notice(self.notice("CONNECTED"), ME))

    def test_command_replies_are_not_notices(self):
        self.assertIsNone(instagram.bridge_notice(text("You're not logged in", sender=BOT), ME))


class ReadSync(unittest.TestCase):
    def sync(self):
        return {"next_batch": "s2", "rooms": {
            "join": {
                "!dm": {"state": {"events": portal("Alex", {ALEX: "Alex", ME: "nate"})},
                        "timeline": {"events": [text("are you coming?"), text("reply", sender=ME),
                                                msg({"msgtype": "m.image", "body": "image.jpg"},
                                                    ts=TS + 1)]}},
                "!group": {"state": {"events": portal("Ultimate", {SAM: "Sam"})},
                           "timeline": {"events": [text("practice moved", sender=SAM, ts=TS - 5)]}},
                "!bot": {"timeline": {"events": [
                    text("Successfully logged in", sender=BOT),
                    msg({"msgtype": "m.text", "body": "State update",
                         "fi.mau.bridge_state": {"state_event": "BAD_CREDENTIALS"}}, sender=BOT)]}},
                "!other": {"timeline": {"events": [text("not a portal")]}}},
            "invite": {
                "!new": {"invite_state": {"events": [
                    {"type": "m.room.member", "state_key": ME, "sender": SAM,
                     "content": {"membership": "invite"}}]}},
                "!spam": {"invite_state": {"events": [
                    {"type": "m.room.member", "state_key": ME, "sender": "@x:other.org",
                     "content": {"membership": "invite"}}]}}}}}

    def test_posts_and_invites(self):
        posts, invites = instagram.read_sync(self.sync(), {}, ME, NOW)
        self.assertEqual(posts[1:], ["📸 **Sam** in **Ultimate**: practice moved",
                                     "📸 **Alex**: are you coming?\n[photo]"])
        self.assertTrue(posts[0].startswith("⚠️ Instagram bridge: BAD_CREDENTIALS"))
        self.assertEqual(invites, ["!new"])

    def test_known_rooms_without_state(self):
        rooms = {}
        instagram.read_sync(self.sync(), rooms, ME, NOW)
        later = {"next_batch": "s3", "rooms": {"join": {"!dm": {"timeline": {"events": [text("??")]}}}}}
        self.assertEqual(instagram.read_sync(later, rooms, ME, NOW)[0], ["📸 **Alex**: ??"])


class Stop(Exception):
    pass


class ReadOnly(unittest.TestCase):
    """The listener only GETs (and joins rooms the bridge invites it to): nothing it does can
    reach Instagram, such as a message, a read receipt or typing."""

    def test_listener_only_reads(self):
        calls, syncs = [], [{"next_batch": "s1"}, ReadSync.sync(None), Stop()]

        def call(self, method, path, body=None, params=None, timeout=20):
            calls.append((method, path))
            if path == "/sync":
                result = syncs.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result
            if path.endswith("/state"):
                room = path.split("/")[2]
                return portal("Alex", {ALEX: "Alex"}) if room == "%21dm" else []
            return {}

        posted = []
        login = json.dumps({"homeserver": "http://127.0.0.1:8008", "user_id": ME, "access_token": "t"})
        with mock.patch.object(instagram.Matrix, "call", call), \
                mock.patch.object(instagram, "LOGIN_FILE", mock.Mock(read_text=lambda: login)), \
                mock.patch.object(instagram, "MAX_AGE", 10 ** 12):
            with self.assertRaises(Stop):
                instagram.listen(posted.append, keep_position=False)
        self.assertIn("📸 **Alex**: are you coming?\n[photo]", posted)
        for method, path in calls:
            self.assertTrue(method == "GET" or (method == "POST" and path == "/join/%21new"),
                            (method, path))


if __name__ == "__main__":
    unittest.main()
