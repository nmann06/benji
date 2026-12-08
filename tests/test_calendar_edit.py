"""Calendar deletes wait for the owner's yes on a later turn (no iCloud needed)."""

from unittest import mock

from benji import tools
from benji.tools import icloud_calendar as ic


def _ready(monkeypatch, made):
    monkeypatch.setattr(ic, "_pending", {"id": "uid-1|2027-01-15T10:00:00-05:00", "calendar": "Benji",
                                         "whole": False, "repeating": False,
                                         "what": "Test, Fri Jan 15", "made": made})


def test_nothing_waiting(monkeypatch):
    monkeypatch.setattr(ic, "_pending", None)
    assert "Nothing is waiting" in ic.confirm_delete_event()


def test_same_turn_is_refused(monkeypatch):
    _ready(monkeypatch, tools.turn)
    token = tools.asker.set("voice")
    try:
        with mock.patch.object(ic, "_occurrence") as found:
            assert "hasn't confirmed" in ic.confirm_delete_event()
            found.assert_not_called()
    finally:
        tools.asker.reset(token)
    assert ic._pending is not None  # still waiting for the yes


def test_later_turn_deletes(monkeypatch):
    _ready(monkeypatch, tools.turn - 1)
    ev = mock.MagicMock()
    ev.icalendar_component = {"uid": "uid-1"}
    token = tools.asker.set("discord")
    try:
        with mock.patch.object(ic, "_occurrence", return_value=("Benji", ev)), \
                mock.patch.object(ic, "_series") as series, mock.patch.object(ic.notify, "record"):
            assert ic.confirm_delete_event().startswith("Deleted from Benji")
            series.return_value.delete.assert_called_once()
    finally:
        tools.asker.reset(token)
    assert ic._pending is None
