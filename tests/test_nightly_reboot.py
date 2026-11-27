import importlib.util
import json
import os
import sys

import pytest

spec = importlib.util.spec_from_file_location(
    "nightly_reboot", os.path.join(os.path.dirname(__file__), "..", "deploy", "nightly_reboot.py"))
nr = importlib.util.module_from_spec(spec)
sys.modules["nightly_reboot"] = nr
spec.loader.exec_module(nr)


def state(**kw):
    return {"cwd": "/work", "session": "abc", "tmux": None, "detached_tmux": None, **kw}


def test_layout_keeps_windows_of_the_jarvis_tmux_on_that_socket(monkeypatch):
    monkeypatch.setattr(nr, "tmux_panes", lambda: {"%0": ("mine", 0, "/home/nate"), "%1": ("jarvis-1", 0, "/home/nate")})
    out = nr.layout([state(detached_tmux="jarvis-3", cwd="/c", session="s3"),
                     state(detached_tmux="jarvis-1", cwd="/a", session=None),  # same name as an own-tmux session
                     state(tmux="%0", cwd="/mine", session="s0"),
                     state(cwd="/loose", session="s9")])
    assert out[0] == {"session": "mine", "windows": [{"cwd": "/mine", "jarvis": "s0"}]}
    assert out[1] == {"session": "jarvis-1", "windows": [{"cwd": "/home/nate", "jarvis": None}]}
    assert out[2] == {"session": "window-1", "windows": [{"cwd": "/loose", "jarvis": "s9"}]}
    assert out[3:] == [{"session": "jarvis-1", "socket": "jarvis", "windows": [{"cwd": "/a", "jarvis": ""}]},
                       {"session": "jarvis-3", "socket": "jarvis", "windows": [{"cwd": "/c", "jarvis": "s3"}]}]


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


def test_reopen_sends_jarvis_tmux_windows_to_detach_and_survives_a_failure(monkeypatch, tmp_path, capsys):
    detach = FakeDetach(fail={"jarvis-1"})
    own = []
    monkeypatch.setattr(nr, "REOPEN", str(plan_file(tmp_path, [
        {"session": "jarvis-1", "socket": "jarvis", "windows": [{"cwd": str(tmp_path), "jarvis": "a"}]},
        {"session": "jarvis-2", "socket": "jarvis", "windows": [{"cwd": str(tmp_path / "gone"), "jarvis": ""}]},
        {"session": "old", "windows": [{"cwd": str(tmp_path), "jarvis": None}]},  # old format
        {"bad": "entry"},
    ])))
    monkeypatch.setattr(nr, "wait_for_network", lambda: True)
    monkeypatch.setattr(nr, "detach_module", lambda: detach)
    monkeypatch.setattr(nr, "reopen_own_tmux", lambda entry: own.append(entry["session"]))
    assert nr.reopen() == 0
    assert detach.opened == [("jarvis-2", nr.HOME, [], ["systemd-run", "--user"][:2] if nr.shutil.which("systemd-run") else [])]
    assert own == ["old"]
    out = capsys.readouterr().out
    assert "couldn't reopen jarvis-1: tmux said no" in out and "couldn't reopen None" in out
    assert os.path.exists(nr.REOPEN + ".done") and not os.path.exists(nr.REOPEN)


def test_reopen_passes_the_conversation_to_resume(monkeypatch, tmp_path):
    detach = FakeDetach()
    monkeypatch.setattr(nr, "REOPEN", str(plan_file(tmp_path, [
        {"session": "jarvis-4", "socket": "jarvis", "windows": [{"cwd": str(tmp_path), "jarvis": "abc"}]}])))
    monkeypatch.setattr(nr, "wait_for_network", lambda: True)
    monkeypatch.setattr(nr, "detach_module", lambda: detach)
    nr.reopen()
    assert detach.opened[0][:3] == ("jarvis-4", str(tmp_path), ["-r", "abc"])


def test_an_old_restart_is_left_alone(monkeypatch, tmp_path):
    monkeypatch.setattr(nr, "REOPEN", str(plan_file(tmp_path, [{"session": "x", "windows": []}], age=nr.REOPEN_MAX_AGE + 60)))
    monkeypatch.setattr(nr, "wait_for_network", lambda: pytest.fail("shouldn't wait"))
    assert nr.reopen() == 0
