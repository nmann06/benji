"""Images and files sent to Benji in Discord: saved on hyde, never shown to Claude (benji.discord_bot)."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from benji import discord_bot


class FakeAttachment:
    def __init__(self, filename, content_type=None, data=b"img"):
        self.filename, self.content_type, self.data = filename, content_type, data

    async def save(self, path):
        Path(path).write_bytes(self.data)


def message(*attachments):
    return SimpleNamespace(attachments=list(attachments),
                           created_at=datetime(2026, 12, 8, 21, 5, 9, tzinfo=timezone.utc))


def test_saves_every_attachment_with_unique_names(tmp_path):
    msg = message(FakeAttachment("photo.jpg", "image/jpeg", b"1"),
                  FakeAttachment("photo.jpg", "image/jpeg", b"2"),
                  FakeAttachment("lab.pdf", "application/pdf", b"3"))
    saved = asyncio.run(discord_bot.save_attachments(msg, tmp_path / "Saved from Discord"))
    assert len(saved) == 3
    assert [p.read_bytes() for p in saved] == [b"1", b"2", b"3"]
    assert saved[2].name.endswith(" lab.pdf")
    assert saved[0].name.endswith(" photo.jpg") and saved[1].name.endswith(" photo (2).jpg")
    assert saved[0].name.startswith(f"{msg.created_at.astimezone():%Y-%m-%d %H%M%S}")


def test_no_attachments_makes_no_folder(tmp_path):
    folder = tmp_path / "out"
    assert asyncio.run(discord_bot.save_attachments(message(), folder)) == []
    assert not folder.exists()


def test_unsafe_filename_stays_in_folder(tmp_path):
    path = discord_bot.save_path(tmp_path, "../../etc/x:y.png", datetime(2026, 1, 1))
    assert path.parent == tmp_path and path.name == "2026-01-01 000000 x_y.png"


def test_note_names_files_only():
    note = discord_bot.saved_note([Path("/s/a.png"), Path("/s/b.png")])
    assert "2 images" in note and "a.png, b.png" in note and "can't open them" in note
    assert "sent a file " in discord_bot.saved_note([Path("/s/lab.pdf")])
    assert "2 files" in discord_bot.saved_note([Path("/s/a.png"), Path("/s/lab.pdf")])
