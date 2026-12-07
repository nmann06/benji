import importlib.util
import json
import os
import sys
from datetime import datetime, timezone

import pytest

spec = importlib.util.spec_from_file_location(
    "nightly_reboot", os.path.join(os.path.dirname(__file__), "..", "deploy", "nightly_reboot.py"))
nr = importlib.util.module_from_spec(spec)
sys.modules["nightly_reboot"] = nr
spec.loader.exec_module(nr)


@pytest.fixture(autouse=True)
def no_real_files(monkeypatch, tmp_path):
    """Never the real ~/.claude reopen files or the real windows' folders."""
    monkeypatch.setattr(nr, "REOPEN", str(tmp_path / "none.json"))
    monkeypatch.setattr(nr, "OLD_REOPEN", str(tmp_path / "old-none.json"))
    monkeypatch.setattr(nr, "WINDOWS", str(tmp_path / "benji-windows"))
    monkeypatch.setattr(nr, "OLD_WINDOWS", str(tmp_path / "jarvis-windows"))
    monkeypatch.setattr(nr, "PROJECTS", str(tmp_path / "projects"))


def state(**kw):
    return {"cwd": "/work", "session": "abc", "tmux": None, "detached_tmux": None, **kw}


def test_layout_keeps_windows_of_the_benji_tmux_on_that_socket(monkeypatch):
    monkeypatch.setattr(nr, "tmux_panes", lambda: {"%0": ("mine", 0, "/home/nate"), "%1": ("benji-1", 0, "/home/nate")})
    out = nr.layout([state(detached_tmux="benji-3", cwd="/c", session="s3"),
                     state(detached_tmux="benji-1", cwd="/a", session=None),  # same name as an own-tmux session
                     state(tmux="%0", cwd="/mine", session="s0"),
                     state(cwd="/loose", session="s9")])
    assert out[0] == {"session": "mine", "windows": [{"cwd": "/mine", "benji": "s0"}]}
    assert out[1] == {"session": "benji-1", "windows": [{"cwd": "/home/nate", "benji": None}]}
    assert out[2] == {"session": "window-1", "windows": [{"cwd": "/loose", "benji": "s9"}]}
    assert out[3:] == [{"session": "benji-1", "socket": "benji", "windows": [{"cwd": "/a", "benji": ""}]},
                       {"session": "benji-3", "socket": "benji", "windows": [{"cwd": "/c", "benji": "s3"}]}]


def test_window_environment_finds_claude_with_a_bare_boot_environment(monkeypatch):
    for name in ("PATH", "COLORTERM", "LANG", "SSH_CONNECTION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = nr.window_environment()
    assert env["PATH"].split(":")[0] == os.path.join(nr.HOME, ".local", "bin") and "/usr/local/bin" in env["PATH"]
    assert env["COLORTERM"] == "truecolor" and env["SSH_CONNECTION"] and env["LANG"]
    monkeypatch.setenv("COLORTERM", "24bit")
    assert nr.window_environment()["COLORTERM"] == "24bit"


class FakeDetach:
    def __init__(self, fail=()):
        self.opened, self.fail = [], fail

    def revive(self, name, cwd, args, env, scope):
        if name in self.fail:
            raise OSError("tmux said no")
        self.opened.append((name, cwd, args, scope[:2]))


def plan_file(tmp_path, sessions, age=0):
    path = tmp_path / "reopen.json"
    path.write_text(json.dumps({"saved": nr.time.time() - age, "sessions": sessions}))
    return path


def test_reopen_sends_benji_tmux_windows_to_detach_and_survives_a_failure(monkeypatch, tmp_path, capsys):
    detach = FakeDetach(fail={"benji-1"})
    own = []
    monkeypatch.setattr(nr, "REOPEN", str(plan_file(tmp_path, [
        {"session": "benji-1", "socket": "benji", "windows": [{"cwd": str(tmp_path), "benji": "a"}]},
        {"session": "benji-2", "socket": "benji", "windows": [{"cwd": str(tmp_path / "gone"), "benji": ""}]},
        {"session": "old", "windows": [{"cwd": str(tmp_path), "benji": None}]},  # old format
        {"bad": "entry"},
    ])))
    monkeypatch.setattr(nr, "wait_for_network", lambda: True)
    monkeypatch.setattr(nr, "detach_module", lambda: detach)
    monkeypatch.setattr(nr, "reopen_own_tmux", lambda entry: own.append(entry["session"]))
    assert nr.reopen() == 0
    assert detach.opened == [("benji-2", nr.HOME, [], ["systemd-run", "--user"][:2] if nr.shutil.which("systemd-run") else [])]
    assert own == ["old"]
    out = capsys.readouterr().out
    assert "couldn't reopen benji-1: tmux said no" in out and "couldn't reopen None" in out
    assert os.path.exists(nr.REOPEN + ".done") and not os.path.exists(nr.REOPEN)


def test_reopen_passes_the_conversation_to_resume(monkeypatch, tmp_path):
    detach = FakeDetach()
    monkeypatch.setattr(nr, "REOPEN", str(plan_file(tmp_path, [
        {"session": "benji-4", "socket": "benji", "windows": [{"cwd": str(tmp_path), "benji": "abc"}]}])))
    monkeypatch.setattr(nr, "wait_for_network", lambda: True)
    monkeypatch.setattr(nr, "detach_module", lambda: detach)
    nr.reopen()
    assert detach.opened[0][:3] == ("benji-4", str(tmp_path), ["-r", "abc"])


def test_an_old_restart_is_left_alone(monkeypatch, tmp_path):
    monkeypatch.setattr(nr, "REOPEN", str(plan_file(tmp_path, [{"session": "x", "windows": []}], age=nr.REOPEN_MAX_AGE + 60)))
    monkeypatch.setattr(nr, "wait_for_network", lambda: pytest.fail("shouldn't wait"))
    assert nr.reopen() == 0


def test_windows_from_before_the_rename_are_read_on_the_old_socket(monkeypatch, tmp_path):
    for folder, pid, st in (("benji-windows", 11, state(detached_tmux="benji-1", tmux_socket="benji", session="a")),
                            ("jarvis-windows", 12, state(detached_tmux="jarvis-2", session="b"))):
        (tmp_path / folder).mkdir(exist_ok=True)
        (tmp_path / folder / f"{pid}.json").write_text(json.dumps(st))
    monkeypatch.setattr(nr, "wrapper_pids", lambda: [11, 12, 13])
    found = dict(nr.windows())
    assert found[11]["tmux_socket"] == "benji" and found[12]["tmux_socket"] == "jarvis" and found[13] is None
    monkeypatch.setattr(nr, "tmux_panes", lambda: {})
    assert [(e["session"], e["socket"]) for e in nr.layout([found[11], found[12]])] == [
        ("benji-1", "benji"), ("jarvis-2", "jarvis")]


def test_a_reopen_file_from_before_the_rename_still_reopens(monkeypatch, tmp_path):
    detach, own = FakeDetach(), []
    path = tmp_path / "jarvis-reopen.json"
    path.write_text(json.dumps({"saved": nr.time.time(), "sessions": [
        {"session": "jarvis-1", "socket": "jarvis", "windows": [{"cwd": str(tmp_path), "jarvis": "abc"}]},
        {"session": "mine", "windows": [{"cwd": str(tmp_path), "jarvis": "s0"}]}]}))
    monkeypatch.setattr(nr, "OLD_REOPEN", str(path))
    monkeypatch.setattr(nr, "wait_for_network", lambda: True)
    monkeypatch.setattr(nr, "detach_module", lambda: detach)
    monkeypatch.setattr(nr, "reopen_own_tmux", lambda entry: own.append(nr.command(entry["windows"][0])))
    nr.reopen()
    assert detach.opened[0][:3] == ("jarvis-1", str(tmp_path), ["-r", "abc"])
    assert own == [nr.shlex.join([os.path.join(nr.WRAPPER, "benji-code"), "-r", "s0"])]
    assert os.path.exists(str(path) + ".done")


def test_the_hold_file_still_holds_the_restart(monkeypatch, tmp_path):
    hold = tmp_path / "hold"
    hold.write_text(str(nr.time.time() + 3600))
    monkeypatch.setattr(nr, "HOLD", str(hold))
    monkeypatch.setattr(nr, "uptime_days", lambda: 9)
    monkeypatch.setattr(nr, "windows", lambda: pytest.fail("held: shouldn't look further"))
    assert nr.check(False) == nr.NOT_NOW


def transcript(tmp_path, conversation_id, when):
    folder = tmp_path / "projects" / "-home-nate"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(when, timezone.utc).isoformat().replace("+00:00", "Z")
    (folder / f"{conversation_id}.jsonl").write_text(
        json.dumps({"type": "user", "timestamp": stamp, "message": {"content": "hi"}}) + "\n"
        + json.dumps({"type": "cost-state", "sessionId": conversation_id}) + "\n")  # a reopen's line


def test_last_active_reads_the_last_message_not_a_reopen(tmp_path):
    transcript(tmp_path, "s1", 1_795_000_000)
    assert nr.last_active("s1") == pytest.approx(1_795_000_000)
    assert nr.last_active("nope") is None and nr.last_active("") is None


def test_a_conversation_open_twice_comes_back_once(monkeypatch):
    monkeypatch.setattr(nr, "tmux_panes", lambda: {"%0": ("mine", 0, "/home/nate")})
    out = nr.layout([state(detached_tmux="jarvis-5", tmux_socket="jarvis", session="lab"),
                     state(detached_tmux="jarvis-6", tmux_socket="jarvis", session="lab"),
                     state(tmux="%0", cwd="/mine", session="lab"),
                     state(cwd="/loose", session="lab")])
    assert out == [{"session": "mine", "windows": [{"cwd": "/mine", "benji": "lab"}]}]


def test_a_stale_window_stays_closed(monkeypatch, tmp_path):
    now = 1_795_000_000
    for conversation_id, age in (("old", 3 * 86400), ("new", 3600), ("mine", 9 * 86400), ("gone", 5 * 86400)):
        transcript(tmp_path, conversation_id, now - age)
    monkeypatch.setattr(nr, "tmux_panes", lambda: {"%0": ("mine", 0, "/home/nate"), "%1": ("mine", 1, "/src"),
                                                   "%2": ("window-1", 0, "/home/nate")})
    out = nr.layout([state(detached_tmux="benji-1", session="old"),
                     state(detached_tmux="benji-2", session="new"),
                     state(cwd="/loose", session="unknown"),  # no transcript: kept
                     state(tmux="%0", cwd="/mine", session="mine"),
                     state(tmux="%2", session="gone")], now)
    assert out == [{"session": "mine", "windows": [{"cwd": "/mine", "benji": None},  # a shell in its place
                                                   {"cwd": "/src", "benji": None}]},
                   {"session": "window-1", "windows": [{"cwd": "/loose", "benji": "unknown"}]},
                   {"session": "benji-2", "socket": "benji", "windows": [{"cwd": "/work", "benji": "new"}]}]
