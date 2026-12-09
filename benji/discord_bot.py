"""Discord front end: a bot that chats with the owner.

It answers the owner's DMs, and in servers it answers the owner when @mentioned, when they reply
to one of its messages, or anywhere in a channel named DISCORD_CHANNEL (#jarvis, its name from
before the rename, until there's a #benji). Only DISCORD_OWNER_ID gets answers; messages from
anyone else are ignored. Each project (benji.project) gets a thread in that channel; what the
owner writes there goes to the project. "/local <job>" starts a local task (benji.local_task) on
hyde straight away. Images and other files the owner sends Benji are saved in DISCORD_SAVE_DIR on
hyde; Claude is told only their names, never shown them.
"""

import asyncio
import functools
import logging
import re
from pathlib import Path

import discord

from benji import alarms, config, extras, eyesight, llm, local_task, notify, project, routines
from benji.tools import dnd, tracker

log = logging.getLogger(__name__)

LIMIT = 2000  # Discord's maximum message length
_LOCAL = re.compile(r"^/local\b\s*(.*)$", re.I | re.S)  # a text command: the bot has no slash commands


def _chunks(text):
    while text:
        cut = text.rfind("\n", 0, LIMIT) if len(text) > LIMIT else len(text)
        cut = cut if cut > 0 else LIMIT
        yield text[:cut]
        text = text[cut:].lstrip("\n")


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}


def save_path(folder, filename, when):
    """Where to save an attachment: "<date time> <its name>" in folder, numbered if taken."""
    name = re.sub(r'[/\\\x00-\x1f:*?"<>|]+', "_", Path(filename or "image").name).strip(" .") or "image"
    stem, suffix = Path(name).stem, Path(name).suffix
    base = f"{when:%Y-%m-%d %H%M%S} {stem}"
    path, n = folder / f"{base}{suffix}", 2
    while path.exists():
        path, n = folder / f"{base} ({n}){suffix}", n + 1
    return path


async def save_attachments(message, folder=None):
    """Save the message's attachments (images, PDFs, documents...) in DISCORD_SAVE_DIR; their
    paths. Only saved on hyde: nothing here sends them to Claude."""
    folder = folder or config.DISCORD_SAVE_DIR
    if not message.attachments:
        return []
    folder.mkdir(parents=True, exist_ok=True)
    when = message.created_at.astimezone()
    saved = []
    for attachment in message.attachments:
        path = save_path(folder, attachment.filename, when)
        try:
            await attachment.save(path)
        except (discord.HTTPException, OSError) as e:
            log.warning("discord: couldn't save %s: %s", attachment.filename, e)
            continue
        saved.append(path)
    if saved:
        log.info("discord: saved %s", ", ".join(str(p) for p in saved))
    return saved


def _noun(saved):
    kind = "image" if all(p.suffix.lower() in IMAGE_SUFFIXES for p in saved) else "file"
    return f"{'an' if kind == 'image' else 'a'} {kind}" if len(saved) == 1 else f"{len(saved)} {kind}s"


def saved_note(saved):
    """What Claude is told about saved files (their names only, never what's in them)."""
    return (f"The owner also sent {_noun(saved)} with this message, saved on hyde in "
            f"\"{saved[0].parent}\" ({', '.join(p.name for p in saved)}). You can't open "
            f"{'it' if len(saved) == 1 else 'them'}; don't guess what's in "
            f"{'it' if len(saved) == 1 else 'them'}. If their message asks for something to be done "
            "that probably involves it (solve this, transcribe this, fix this, use what's in it), "
            "call offer_local_task: a local task can open it, you can't.")


def _names(channel):
    """channel, then its name from before Jarvis became Benji (benji-job -> jarvis-job)."""
    old = channel.replace("benji", "jarvis")
    return (channel, old) if old != channel else (channel,)


class BenjiBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # also enable "Message Content Intent" in the portal
        super().__init__(intents=intents)
        self.brain = llm.Brain("discord")
        self.owner = None
        self.home = None  # the #benji channel, where alerts and records go
        self.dropped_offer = None  # "Local task, sir?" answered with neither yes nor no

    def _channel(self, name):
        """The text channel called name, or by its name from before the rename (#jarvis for
        #benji, #jarvis-job for #benji-job) if the server has no channel of the new name yet."""
        for wanted in _names(name):
            found = next((ch for g in self.guilds for ch in g.text_channels if ch.name == wanted), None)
            if found is not None:
                return found
        return None

    async def on_ready(self):
        self.owner = await self.fetch_user(config.DISCORD_OWNER_ID)
        self.home = self._channel(config.DISCORD_CHANNEL)
        loop = asyncio.get_running_loop()
        # Alerts come from other threads (timers, the voice loop), so hop onto the bot's loop.
        notify.register("discord", lambda text: asyncio.run_coroutine_threadsafe(
            self.alert(text), loop).result(timeout=30))
        notify.register("discord-channel", lambda name, text: asyncio.run_coroutine_threadsafe(
            self.alert(text, name), loop).result(timeout=30))
        project.connect_discord(
            lambda title: asyncio.run_coroutine_threadsafe(
                self.open_thread(title), loop).result(timeout=30),
            lambda thread_id, text: asyncio.run_coroutine_threadsafe(
                self.post_in(thread_id, text), loop).result(timeout=30))
        log.info("discord: logged in as %s, talking to %s; alerts go to %s", self.user,
                 self.owner, f"#{self.home} in {self.home.guild}" if self.home else "DMs")

    async def alert(self, text, channel=None):
        """Something Benji says unprompted: posted in #benji (or the server's channel of that
        name, if it has one), with an @mention if DISCORD_MENTION is on (that notifies even when
        the server is muted). Falls back to a DM if #benji doesn't exist."""
        where = self._channel(channel) if channel else None
        if channel and where is None:
            log.warning("discord: no #%s channel, posting in #%s", channel, config.DISCORD_CHANNEL)
        where = where or self.home
        if where is None:
            for part in _chunks(text):
                await self.owner.send(part)
            return
        if config.DISCORD_MENTION:
            text = f"{self.owner.mention} {text}"
        for part in _chunks(text):
            await where.send(part, allowed_mentions=discord.AllowedMentions(users=[self.owner]))

    async def local_task(self, message, text, saved=()):
        """Start a local task for "/local <job>", "local task: <job>" or a yes to "Local task,
        sir?", and say what was started. Whether text was one of those. saved: files sent with
        text, which go along to the task."""
        name = ""
        if m := _LOCAL.match(text):
            request = m[1].strip()
            if not request:
                await message.channel.send("Usage: `/local <what to do>`, e.g. `/local do my 353 prelab`")
                return True
        elif (offered := local_task.take_offer("discord")) is not None:
            yes, extra = local_task.answer(text)
            if not yes:
                self.dropped_offer = offered  # answered as usual, Claude told (dropped_note)
                return False
            request = local_task.offered_request(offered, extra)
            name = offered["name"]
        elif (request := local_task.direct_request(text)) is None:
            return False
        shown = request
        request = local_task.with_images(request, saved)
        log.info("discord you (local task): %s", request)
        loop = asyncio.get_running_loop()
        try:
            started = await loop.run_in_executor(None, local_task.start, request, name, "discord")
        except Exception as e:
            log.exception("couldn't start a local task")
            await message.channel.send(f"I couldn't start the local task: {e}")
            return True
        reply = local_task.described(started)
        for part in _chunks(f"{reply}\n> " + shown.replace("\n", "\n> ")):
            await message.channel.send(part)
        self.brain.remember(text, reply)
        return True

    async def open_thread(self, title):
        """A new thread in #benji for a project; its id, or None without that channel."""
        if self.home is None:
            return None
        thread = await self.home.create_thread(
            name=title[:100], type=discord.ChannelType.public_thread,
            auto_archive_duration=10080)  # archived after a week of quiet
        await thread.add_user(self.owner)
        return thread.id

    async def post_in(self, channel_id, text):
        channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        for part in _chunks(text):
            await channel.send(part)

    def _addressed(self, message):
        if message.guild is None:
            return True  # a DM
        replied_to = message.reference and message.reference.resolved
        return (self.user in message.mentions
                or getattr(message.channel, "name", None) in _names(config.DISCORD_CHANNEL)
                or (isinstance(replied_to, discord.Message) and replied_to.author == self.user))

    def _replied_to(self, message):
        """A note for Claude when the owner used Discord's reply on one of Benji's messages (a
        reminder, an alert...), so "why did you send this?" knows what "this" is; else None."""
        replied = message.reference and message.reference.resolved
        if not isinstance(replied, discord.Message) or replied.author != self.user:
            return None
        text = replied.content.replace(self.owner.mention, "").strip() if self.owner else replied.content
        if not text:
            return None
        when = replied.created_at.astimezone().strftime("%a %b %d %H:%M")
        return (f"The owner is replying to this message you posted in Discord ({when}); \"this\" "
                f"or \"that\" means it:\n{text[:3000]}")

    def _context(self, message, saved):
        dropped, self.dropped_offer = self.dropped_offer, None
        notes = [n for n in (self._replied_to(message), saved and saved_note(saved),
                             dropped and local_task.dropped_note(dropped)) if n]
        return "\n\n".join(notes) or None

    async def on_message(self, message):
        if message.author.id != config.DISCORD_OWNER_ID:
            return
        if message.reference and message.reference.message_id and message.content.strip():
            # A reply to something the extras posted (e.g. through a webhook) is theirs to answer
            reply = await asyncio.get_running_loop().run_in_executor(
                None, extras.discord_reply, message.reference.message_id, message.content.strip())
            if reply:
                log.info("discord benji (extras reply): %s", reply)
                await message.channel.send(reply)
                self.brain.remember(message.content.strip(), reply)
                return
        p = project.by_thread(message.channel.id)
        if p is None and not self._addressed(message):
            return
        text = message.content.replace(self.user.mention, "").replace(f"<@!{self.user.id}>", "").strip()
        saved = await save_attachments(message)
        if saved:
            await message.add_reaction("📥")
        if not text:
            if saved:
                where = f"`{saved[0].parent}`"
                await message.channel.send(f"Saved {'it' if len(saved) == 1 else f'all {len(saved)}'} "
                                           f"in {where} on hyde.")
            return
        self.dropped_offer = None
        if await self.local_task(message, text, saved):
            return
        if p is not None:
            log.info("discord you (project %s): %s", p.slug, text)
            if saved:
                text += ("\n\n(" + "; ".join(f'{"Image" if path.suffix.lower() in IMAGE_SUFFIXES else "File"} saved at "{path}"' for path in saved)
                         + ". Don't open it unless the owner asks you to.)")
            queued = await asyncio.get_running_loop().run_in_executor(None, p.send, text)
            # ⏳: waits for the run in progress; 📨: sent now
            await message.add_reaction("⏳" if queued else "📨")
            return
        log.info("discord you: %s", text)
        loop = asyncio.get_running_loop()
        if (on := dnd.request(text)) is not None:  # without Claude, as by voice
            reply = await loop.run_in_executor(None, dnd.set_dnd, on)
            log.info("discord benji (do not disturb, local): %s", reply)
            await message.channel.send(reply)
            self.brain.remember(text, reply)
            return
        if (routine := routines.request(text)) is not None:  # goodnight, good morning
            reply = await loop.run_in_executor(None, routines.written, routine)
            log.info("discord benji (%s routine, local): %s", routine, reply)
            await message.channel.send(reply)
            self.brain.remember(text, reply)
            return
        if (reply := await loop.run_in_executor(None, eyesight.local_reply, text, "discord")):
            log.info("discord benji (eyesight, local): %s", reply)
            await message.channel.send(reply)
            self.brain.remember(text, reply)
            return
        # Alarms are handled without Claude (benji.alarms), as by voice.
        if (reply := await loop.run_in_executor(None, alarms.local_reply, text, "discord")):
            log.info("discord benji (alarm, local): %s", reply)
            await message.channel.send(reply)
            self.brain.remember(text, reply)
            await loop.run_in_executor(None, alarms.after_reply)
            return
        if (reply := await loop.run_in_executor(None, tracker.local_reply, text)):  # "I made my bed"
            log.info("discord benji (habits, local): %s", reply)
            await message.channel.send(reply)
            self.brain.remember(text, reply)
            return
        # For offer_local_task, if Claude calls it: these images, and a dropped offer's.
        local_task.set_images("discord", [*saved, *((self.dropped_offer or {}).get("images") or [])])
        try:
            async with message.channel.typing():
                # Brain.ask blocks (network + tools), so run it off the event loop.
                reply = await asyncio.get_running_loop().run_in_executor(
                    None, functools.partial(self.brain.ask, text, context=self._context(message, saved)))
        finally:
            local_task.set_images("discord", ())
        log.info("discord benji: %s", reply)
        for part in _chunks(reply):
            await message.channel.send(part)


_bot = None  # the running bot, for connected()


def connected():
    """Whether the bot is logged in to Discord right now (benji.health's heartbeat)."""
    return _bot is not None and _bot.is_ready() and not _bot.is_closed()


def run():
    global _bot
    _bot = BenjiBot()
    _bot.run(config.DISCORD_TOKEN, log_handler=None)  # log through our own logging setup
