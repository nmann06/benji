"""Course files in the owner's Google Drive, for onq_get_file.

"Saved from Chrome" is where the owner's browser saves downloads; Benji only looks in it, which
needs the drive.metadata.readonly scope (names, checksums and links, never contents). "Saved from
Benji" is Benji's own folder, made and filled under drive.file.
"""

import hashlib
import threading

from googleapiclient.discovery import build
from googleapiclient.http import MediaInMemoryUpload

from benji import google_auth

CHROME = "Saved from Chrome"
BENJI = "Saved from Benji"
OLD_BENJI = "Saved from Jarvis"  # its name before the rename, used while there's no new one
FOLDER_TYPE = "application/vnd.google-apps.folder"
FIELDS = "id,name,mimeType,md5Checksum,webViewLink"

_benji_folder = None
_lock = threading.Lock()  # so two saves at once don't make two folders


def _drive():
    # New client per call; see gmail._gmail.
    return build("drive", "v3", credentials=google_auth.credentials(), cache_discovery=False)


def _quote(text):
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _list(drive, q):
    files, page = [], None
    while True:
        r = drive.files().list(q=q + " and trashed = false", fields=f"nextPageToken,files({FIELDS})",
                               pageSize=1000, pageToken=page).execute()
        files += r["files"]
        page = r.get("nextPageToken")
        if not page:
            return files


def _tree(drive, folder_id):
    """Every file in a folder and its subfolders."""
    files = []
    for f in _list(drive, f"{_quote(folder_id)} in parents"):
        files += _tree(drive, f["id"]) if f["mimeType"] == FOLDER_TYPE else [f]
    return files


def _folder(drive, name):
    found = _list(drive, f"name = {_quote(name)} and mimeType = '{FOLDER_TYPE}' and 'root' in parents")
    return found[0]["id"] if found else None


def find(data, name):
    """Where a copy of these bytes already is: (folder name, file, note), or (None, None, note).
    The note says when Saved from Chrome couldn't be checked, or only has a different version."""
    md5 = hashlib.md5(data).hexdigest()
    drive = _drive()
    note = ""
    for folder in (CHROME, BENJI):
        if folder == CHROME and not google_auth.credentials().has_scopes([google_auth.DRIVE_METADATA]):
            note += (f"(Couldn't check {CHROME}: Benji needs to be signed in to Google again, "
                     "with `.venv/bin/python -m benji.google_auth` in ~/benji.) ")
            continue
        folder_id = _benji_id(drive) if folder == BENJI else _folder(drive, folder)
        files = _tree(drive, folder_id) if folder_id else []
        for f in files:
            if f.get("md5Checksum") == md5:
                return folder, f, note
        if any(f["name"] == name for f in files):
            note += (f"({folder} has a file called {name} too, but it's a different version "
                     "from the one on the course site now.) ")
    return None, None, note


def _benji_id(drive):
    global _benji_folder
    with _lock:
        if _benji_folder is None:
            _benji_folder = _folder(drive, BENJI) or _folder(drive, OLD_BENJI) or drive.files().create(
                body={"name": BENJI, "mimeType": FOLDER_TYPE}, fields="id").execute()["id"]
        return _benji_folder


def save(data, name, mime):
    """Upload a file into Saved from Benji; returns the new file."""
    drive = _drive()
    return drive.files().create(
        body={"name": name, "parents": [_benji_id(drive)]},
        media_body=MediaInMemoryUpload(data, mimetype=mime or "application/octet-stream"),
        fields=FIELDS).execute()
