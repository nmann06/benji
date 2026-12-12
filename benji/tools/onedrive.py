"""OneDrive: list, search and read files, make folders and save new files (Microsoft Graph).

Until the API is set up (below), the same tools work on the folder the OneDrive client
(onedrive.service) keeps synced on hyde, config.ONEDRIVE_FOLDER (~/OneDrive): what's saved there
uploads by itself.

Never deletes, moves or overwrites anything: a new file whose name is taken gets a number added.
One-time setup (README): register an app in the Microsoft Entra admin center, put its client
ID in .env as ONEDRIVE_CLIENT_ID, then
    .venv/bin/python -m benji.tools.onedrive login
and enter the code it prints at microsoft.com/devicelogin (a phone is fine). The token is kept
in data/onedrive-token.json and renews itself.
"""

import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

from benji import config, notify
from benji.tools import tool

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = "offline_access Files.ReadWrite User.Read"
TOKEN_FILE = config.ROOT / "data" / "onedrive-token.json"
MAX_TEXT = 20000  # characters of one file passed to Claude

_lock = threading.Lock()
_search_lock = threading.Lock()


def _login_url(path):
    return f"https://login.microsoftonline.com/{config.ONEDRIVE_TENANT}/oauth2/v2.0/{path}"


def _save(token):
    TOKEN_FILE.parent.mkdir(exist_ok=True)
    TOKEN_FILE.touch(mode=0o600)
    TOKEN_FILE.write_text(json.dumps(token))


def _token():
    if not config.ONEDRIVE_CLIENT_ID:
        raise RuntimeError("OneDrive isn't set up yet (ONEDRIVE_CLIENT_ID in .env, then "
                           "python -m benji.tools.onedrive login)")
    with _lock:
        try:
            token = json.loads(TOKEN_FILE.read_text())
        except FileNotFoundError:
            raise RuntimeError("OneDrive isn't signed in yet (python -m benji.tools.onedrive login)")
        if token["expires_at"] - time.time() < 120:
            r = requests.post(_login_url("token"), timeout=15, data={
                "client_id": config.ONEDRIVE_CLIENT_ID, "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"], "scope": SCOPES})
            if r.status_code >= 400:
                notify.post("🔑 My OneDrive sign-in has expired. At the laptop, run "
                            "`.venv/bin/python -m benji.tools.onedrive login` in ~/benji.")
                raise RuntimeError(f"OneDrive sign-in expired: {r.json().get('error_description', r.text)[:200]}")
            new = r.json()
            token.update(access_token=new["access_token"], expires_at=time.time() + new["expires_in"],
                         refresh_token=new.get("refresh_token", token["refresh_token"]))
            _save(token)
        return token["access_token"]


def _graph(method, path, raw=False, **kwargs):
    r = requests.request(method, GRAPH + path, timeout=30,
                         headers={"Authorization": f"Bearer {_token()}",
                                  **kwargs.pop("headers", {})}, **kwargs)
    if r.status_code >= 400:
        try:
            message = r.json()["error"]["message"]
        except (ValueError, KeyError):
            message = r.text[:200]
        raise RuntimeError(f"OneDrive: {message}")
    if raw:
        return r
    return r.json() if r.content else None


def _item(path):
    """Graph address of a file or folder by its path from the top of OneDrive."""
    path = path.strip().strip("/")
    return "/me/drive/root" + (f":/{quote(path)}:" if path else "")


def _entry(item, parent=""):
    kind = "folder" if "folder" in item else "file"
    entry = {"name": item["name"], "type": kind}
    if item.get("lastModifiedDateTime"):
        entry["modified"] = item["lastModifiedDateTime"][:16].replace("T", " ") + " UTC"
    if parent:
        entry["path"] = f"{parent}/{item['name']}"
    if kind == "folder":
        entry["items"] = item["folder"].get("childCount")
    else:
        entry["size_kb"] = round(item.get("size", 0) / 1024)
    return entry


# The synced folder, while the API isn't set up --------------------------------------------------

def _local():
    """The synced OneDrive folder to use instead of the API, or None (the API's set up, or there's
    no such folder)."""
    if config.ONEDRIVE_CLIENT_ID and TOKEN_FILE.exists():
        return None
    root = config.ONEDRIVE_FOLDER
    return root if root.is_dir() else None


def _local_path(root, path):
    """path (from the top of OneDrive) inside root; ValueError if it would lead out of it."""
    full = (root / path.strip().strip("/")).resolve()
    if full != root.resolve() and root.resolve() not in full.parents:
        raise ValueError("That path isn't in OneDrive")
    return full


def _local_entry(path, root=None):
    stat = path.stat()
    entry = {"name": path.name, "type": "folder" if path.is_dir() else "file",
             "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
    if root is not None:
        entry["path"] = str(path.relative_to(root))
    if path.is_dir():
        entry["items"] = sum(1 for p in path.iterdir() if not p.name.startswith("."))
    else:
        entry["size_kb"] = round(stat.st_size / 1024)
    return entry


def _free_name(path):
    """path, or with " (2)", " (3)"... added if it's taken: nothing is ever replaced."""
    stem, n = path.stem, 2
    while path.exists():
        path, n = path.with_name(f"{stem} ({n}){path.suffix}"), n + 1
    return path



@tool("List what's in a OneDrive folder.",
      path={"type": "string", "description": "Folder path from the top of OneDrive, e.g. "
            "'School/ELEC 324'; empty for the top"})
def onedrive_list(path):
    if (root := _local()) is not None:
        folder = _local_path(root, path)
        if not folder.is_dir():
            raise ValueError(f"No folder {path!r} in OneDrive")
        items = sorted((p for p in folder.iterdir() if not p.name.startswith(".")),
                       key=lambda p: (p.is_file(), p.name.lower()))
        return [_local_entry(p) for p in items] or "That folder is empty."
    items = _graph("GET", _item(path) + "/children", params={"$top": 200})["value"]
    return [_entry(i) for i in items] or "That folder is empty."


# Searching the synced folder: loose, since queries come from speech ("353LAP6" for "353 lab 6") and
# from how the owner thinks of a file ("my 353 lab 6" for PCB_24xw19_FinalReport.docx, whose title
# is "ELEC 353 Lab 6: PCB Amplifier - Final Report").

# Words that say what to do with a file, not which one.
_FILLER = {"a", "an", "the", "my", "me", "of", "for", "on", "in", "to", "and", "open", "pull",
           "up", "show", "bring", "find", "please", "file", "files", "benji", "laptop",
           "computer", "hyde"}
# What a kind of file is called, so "my lab 5 simulation" finds Lab5_Feedback.asc.
_KIND_WORDS = {
    ".asc": "ltspice spice simulation sim schematic circuit",
    ".raw": "ltspice spice simulation sim waveform results",
    ".plt": "ltspice plot",
    ".docx": "word document doc", ".doc": "word document doc",
    ".pdf": "pdf document",
    ".pptx": "powerpoint slides presentation", ".ppt": "powerpoint slides presentation",
    ".xlsx": "excel spreadsheet sheet", ".xls": "excel spreadsheet sheet",
    ".csv": "spreadsheet data",
    ".ipynb": "jupyter notebook python",
    ".m": "matlab script", ".mlx": "matlab live script",
    ".md": "notes markdown", ".txt": "notes text",
    ".png": "picture image photo", ".jpg": "picture image photo", ".jpeg": "picture image photo",
    ".heic": "picture image photo",
}
# Files the owner opens to read or work in, ahead of folders and of what programs leave behind
# (LTspice's .raw/.log/.plt next to the .asc).
_DOCUMENTS = {".docx", ".doc", ".pdf", ".pptx", ".ppt", ".xlsx", ".xls", ".csv", ".ipynb", ".m",
              ".mlx", ".md", ".txt", ".asc", ".tex", ".png", ".jpg", ".jpeg", ".heic"}
TITLES_FILE = config.ROOT / "data" / "onedrive-titles.json"  # path -> [mtime, title], kept
_titles = None
_titles_changed = False


def _tokens(text):
    """Lowercase words and numbers, split apart where they're run together: "Lab5_Feedback" and
    "353LAP6" give lab 5 feedback and 353 lap 6, "FinalReport" final report."""
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return re.findall(r"[a-z]+|\d+", text.lower())


def _title(path):
    """A document's own title (its first line), or "". Word, PDF, Markdown and text files. Read
    once per version of the file and kept in TITLES_FILE (save_titles)."""
    global _titles, _titles_changed
    suffix = path.suffix.lower()
    if suffix not in (".docx", ".pdf", ".md", ".txt"):
        return ""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    if _titles is None:
        try:
            _titles = json.loads(TITLES_FILE.read_text())
        except (OSError, ValueError):
            _titles = {}
    known = _titles.get(str(path))
    if known and known[0] == mtime:
        return known[1]
    text = ""
    try:
        if suffix == ".docx":
            import docx
            document = docx.Document(str(path))
            text = next((p.text for p in document.paragraphs if p.text.strip()), "")
            text = text or (document.core_properties.title or "")
        elif suffix == ".pdf":  # poppler's pdftotext: several times faster than pypdf
            text = subprocess.run(["pdftotext", "-q", "-l", "1", str(path), "-"], capture_output=True,
                                  text=True, errors="replace", timeout=10).stdout
        else:
            with open(path, errors="replace") as f:
                text = f.read(2000)
    except Exception:  # an unreadable or locked file is still found by its name
        text = ""
    title = next((line.strip() for line in text.splitlines() if line.strip()), "")[:200]
    _titles[str(path)] = [mtime, title]
    _titles_changed = True
    return title


def _save_titles():
    global _titles_changed
    if not _titles_changed:
        return
    try:
        TITLES_FILE.parent.mkdir(exist_ok=True)
        tmp = TITLES_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_titles))
        os.replace(tmp, TITLES_FILE)
        _titles_changed = False
    except OSError:
        pass


def _close(word, token):
    """How well one query word matches one word of a file: 1 the same, 0.8 one starts the other
    ("sim", "simulation"), 0.7 one letter off ("lap" heard for "lab"), else 0. Numbers only match
    exactly: lab 6 is not lab 16."""
    if word == token:
        return 1.0
    if word.isdigit() or token.isdigit() or len(word) < 3 or len(token) < 3:
        return 0.0
    if token.startswith(word) or word.startswith(token):
        return 0.8
    if word[0] == token[0] and abs(len(word) - len(token)) <= 1 and _one_edit(word, token):
        return 0.7
    return 0.0


def _one_edit(a, b):
    """Whether a and b differ by one letter changed, added or removed."""
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long = sorted((a, b), key=len)
    return any(long[:i] + long[i + 1:] == short for i in range(len(long)))


def _match(words, tokens):
    """Per query word, its best match among tokens."""
    return [max((_close(w, t) for t in tokens), default=0.0) for w in words]


def _local_search(root, query):
    words = [w for w in _tokens(query) if w not in _FILLER] or _tokens(query)
    if not words:
        return f"Nothing in OneDrive matches {query!r}."
    found = []
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in [*dirs, *sorted(files)]:
            if name.startswith("."):
                continue
            path = Path(folder) / name
            suffix = "" if path.is_dir() else path.suffix.lower()
            title = _title(path) if suffix else ""
            own = _tokens(name) + _tokens(title) + _KIND_WORDS.get(suffix, "").split()
            scores = _match(words, own + _tokens(str(path.relative_to(root).parent)))
            if not any(scores):
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            kind = 0 if suffix in _DOCUMENTS else 1 if not suffix else 2
            # A PDF made from a Word file next to it: the Word file is the one to work in.
            copy = suffix == ".pdf" and path.with_suffix(".docx").exists()
            found.append({"path": path, "title": title, "every": all(s >= 0.7 for s in scores),
                          "score": sum(scores), "named": all(s >= 0.7 for s in _match(words, own)),
                          "kind": kind, "copy": copy, "mtime": mtime})
    _save_titles()
    # Best match first; then the file whose own name or title says it all (not just its folder);
    # then documents, folders, the rest; a Word file before its PDF copy; then the newest (the
    # final report over older drafts).
    found.sort(key=lambda f: (not f["every"], -f["score"], not f["named"], f["kind"], f["copy"],
                              -f["mtime"]))

    def entry(f):
        e = _local_entry(f["path"], root)
        if f["title"]:
            e["title"] = f["title"]
        return e

    exact = [entry(f) for f in found if f["every"]][:25]
    if exact:
        return exact
    closest = [entry(f) for f in found if f["score"] >= len(words) / 2][:10]
    if not closest:
        return f"Nothing in OneDrive matches {query!r}."
    return {"note": f"Nothing matches every word of {query!r}; these come closest (words may have "
                    "been misheard)", "closest": closest}


@tool("Search the owner's OneDrive for files and folders. Matches loosely: words of the name, "
      "its folders, a document's title (\"353 lab 6\" finds a report titled \"ELEC 353 Lab 6...\"), "
      "the kind of file (\"simulation\" or \"ltspice\" for LTspice .asc files, \"slides\", "
      "\"spreadsheet\", \"notebook\"), and misheard words (\"353LAP6\"). Pass the owner's words "
      "as they were; best and newest first.",
      query={"type": "string"})
def onedrive_search(query):
    if (root := _local()) is not None:
        with _search_lock:  # one at a time: they share the titles kept on disk
            return _local_search(root, query)
    found = _graph("GET", f"/me/drive/root/search(q='{quote(query.replace(chr(39), chr(39) * 2))}')",
                   params={"$top": 25})["value"]
    out = []
    for i in found:
        parent = i.get("parentReference", {}).get("path", "").split("root:", 1)[-1].strip("/")
        out.append(_entry(i, parent))
    return out or f"Nothing in OneDrive matches {query!r}."


@tool("Read the text of a file in OneDrive: Word, PDF, Jupyter notebooks, and any text or code "
      "file (Markdown, CSV, Python, MATLAB, C, LaTeX...).",
      path={"type": "string", "description": "File path from the top of OneDrive"})
def onedrive_read(path):
    if (root := _local()) is not None:
        file = _local_path(root, path)
        if not file.is_file():
            raise ValueError(f"No file {path!r} in OneDrive")
        data = file.read_bytes()
    else:
        data = _graph("GET", _item(path) + "/content", raw=True).content
    name = path.lower()
    if name.endswith(".docx"):
        import docx
        text = "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)
    elif name.endswith(".pdf"):
        import pypdf
        text = "\n".join(page.extract_text() or "" for page in pypdf.PdfReader(io.BytesIO(data)).pages)
    elif name.endswith(".ipynb"):  # a Jupyter notebook: its cells, without the outputs
        cells = json.loads(data).get("cells", [])
        text = "\n\n".join(f"[{c.get('cell_type')} cell]\n" + "".join(c.get("source", []))
                           for c in cells)
    elif b"\x00" not in data[:8192]:  # text of any kind: notes, code, CSV, LaTeX, MATLAB...
        text = data.decode(errors="replace")
    else:
        raise ValueError("Benji can read Word, PDF, notebooks and text or code files, not this one")
    return text[:MAX_TEXT] + ("\n[...cut off]" if len(text) > MAX_TEXT else "")


@tool("Make a folder in OneDrive (and any folders above it that don't exist yet). Fine if it "
      "already exists.",
      path={"type": "string", "description": "Folder path from the top of OneDrive, e.g. "
            "'School/ELEC 324/Lab 4'"})
def onedrive_create_folder(path):
    parts = [p for p in path.strip("/").split("/") if p.strip()]
    if not parts:
        raise ValueError("Give a folder path")
    if (root := _local()) is not None:
        folder = _local_path(root, path)
        if folder.is_dir():
            return f"{path} already exists."
        folder.mkdir(parents=True)
        notify.record(f"📁 Made OneDrive folder {path}")
        return f"Made {path}."
    made = []
    for n in range(len(parts)):
        here = "/".join(parts[:n + 1])
        try:
            _graph("GET", _item(here))
            continue
        except RuntimeError:
            pass
        parent = "/".join(parts[:n])
        _graph("POST", _item(parent) + "/children", json={
            "name": parts[n], "folder": {}, "@microsoft.graph.conflictBehavior": "fail"})
        made.append(here)
    if not made:
        return f"{path} already exists."
    notify.record(f"📁 Made OneDrive folder {path}")
    return f"Made {path}."


@tool("Save a new file in OneDrive: a Word document (name ending .docx, from text where lines "
      "starting '# ' or '## ' become headings) or a plain-text/Markdown file. Never replaces an "
      "existing file: if the name is taken, a number is added.",
      path={"type": "string", "description": "File path from the top of OneDrive, including the "
            "name, e.g. 'School/ELEC 324/Lab 4/Prelab.docx'"},
      text={"type": "string", "description": "The content, written out in full"})
def onedrive_save(path, text):
    if path.lower().endswith(".docx"):
        import docx
        doc = docx.Document()
        for line in text.splitlines():
            level = len(line) - len(line.lstrip("#"))
            if 0 < level <= 3 and line[level:level + 1] == " ":
                doc.add_heading(line[level + 1:], level)
            else:
                doc.add_paragraph(line)
        buffer = io.BytesIO()
        doc.save(buffer)
        data, kind = buffer.getvalue(), ("application/vnd.openxmlformats-officedocument."
                                         "wordprocessingml.document")
    else:
        data, kind = text.encode(), "text/plain"
    if (root := _local()) is not None:
        file = _local_path(root, path)
        if not file.parent.is_dir():
            raise ValueError(f"No folder {str(Path(path.strip('/')).parent)!r} in OneDrive: make it first")
        file = _free_name(file)
        file.write_bytes(data)
        notify.record(f"📄 Saved to OneDrive: {file.relative_to(root.resolve())}")
        return f"Saved {file.name} in OneDrive (it uploads from hyde by itself)."
    item = _graph("PUT", _item(path) + "/content", data=data, headers={"Content-Type": kind},
                  params={"@microsoft.graph.conflictBehavior": "rename"})
    where = item.get("webUrl", "")
    notify.record(f"📄 Saved to OneDrive: [{item['name']}]({where})" if where else
                  f"📄 Saved to OneDrive: {item['name']}")
    return f"Saved {item['name']} in OneDrive."


def login():
    """Device-code sign-in: works from any browser, including a phone."""
    if not config.ONEDRIVE_CLIENT_ID:
        raise SystemExit("Put ONEDRIVE_CLIENT_ID in .env first (see README: OneDrive setup)")
    r = requests.post(_login_url("devicecode"), timeout=15,
                      data={"client_id": config.ONEDRIVE_CLIENT_ID, "scope": SCOPES})
    r.raise_for_status()
    code = r.json()
    print(code["message"], flush=True)  # "To sign in, use a web browser to open ... enter the code ..."
    deadline = time.time() + code["expires_in"]
    while time.time() < deadline:
        time.sleep(code.get("interval", 5))
        r = requests.post(_login_url("token"), timeout=15, data={
            "client_id": config.ONEDRIVE_CLIENT_ID, "device_code": code["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        token = r.json()
        if token.get("error") == "authorization_pending":
            continue
        if "access_token" not in token:
            raise SystemExit(f"Sign-in failed: {token.get('error_description', token)}")
        _save({"access_token": token["access_token"], "refresh_token": token["refresh_token"],
               "expires_at": time.time() + token["expires_in"]})
        me = _graph("GET", "/me")
        print(f"Signed in as {me.get('userPrincipalName')}. Saved {TOKEN_FILE}.")
        print(onedrive_list(""))
        return
    raise SystemExit("The code expired; run login again.")


if __name__ == "__main__":
    if sys.argv[1:] == ["login"]:
        login()
    else:
        print(onedrive_list(" ".join(sys.argv[1:])))
