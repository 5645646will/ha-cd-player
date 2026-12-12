"""Disc information kept across restarts: MusicBrainz result and cover.

One JSON file and one cover image per disc id, under the add-on's
persistent /data folder, so a disc seen before is recognised instantly,
even without network access.
"""

import json
import os
import re
import shutil
import threading

ROOT = os.environ.get("DISC_STORE", "/data/discs")
_lock = threading.Lock()


def _safe(disc_id):
    # MusicBrainz disc ids use [A-Za-z0-9._-]; never let one escape ROOT.
    if not disc_id or not re.fullmatch(r"[A-Za-z0-9._-]+", disc_id) or disc_id in (".", ".."):
        raise ValueError(f"invalid disc id: {disc_id!r}")
    return disc_id


def _path(disc_id, name):
    return os.path.join(ROOT, _safe(disc_id), name)


def load_identity(disc_id):
    try:
        with open(_path(disc_id, "musicbrainz.json"), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def save_identity(disc_id, identity):
    path = _path(disc_id, "musicbrainz.json")
    with _lock:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(identity, handle, ensure_ascii=False)
        os.replace(tmp, path)


def load_files(disc_id):
    """Header info of a data disc's audio files, {path: info}, or None."""
    try:
        with open(_path(disc_id, "files.json"), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def save_files(disc_id, files):
    path = _path(disc_id, "files.json")
    with _lock:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(files, handle, ensure_ascii=False)
        os.replace(path + ".tmp", path)


def load_cover(disc_id):
    """(content_type, bytes) or None."""
    for name, content_type in (("cover.jpg", "image/jpeg"), ("cover.png", "image/png")):
        try:
            with open(_path(disc_id, name), "rb") as handle:
                return content_type, handle.read()
        except OSError:
            continue
    return None


def save_cover(disc_id, content_type, data):
    name = "cover.png" if "png" in (content_type or "") else "cover.jpg"
    path = _path(disc_id, name)
    with _lock:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "wb") as handle:
            handle.write(data)
        os.replace(path + ".tmp", path)


def usage():
    """{'discs': n, 'bytes': total size} of the store."""
    discs, total = 0, 0
    try:
        entries = list(os.scandir(ROOT))
    except OSError:
        return {"discs": 0, "bytes": 0}
    for entry in entries:
        if not entry.is_dir():
            continue
        discs += 1
        for root, _dirs, files in os.walk(entry.path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
    return {"discs": discs, "bytes": total}


def purge():
    with _lock:
        shutil.rmtree(ROOT, ignore_errors=True)


def delete_cover(disc_id):
    """Forget the saved cover, e.g. when another edition is chosen."""
    with _lock:
        for name in ("cover.jpg", "cover.png"):
            try:
                os.remove(_path(disc_id, name))
            except OSError:
                pass


def delete_identity(disc_id):
    with _lock:
        try:
            os.remove(_path(disc_id, "musicbrainz.json"))
        except OSError:
            pass


SETTINGS_FILE = os.environ.get("SETTINGS_FILE", "/data/settings.json")


def load_settings():
    """Settings changed on the add-on page (not in the add-on options)."""
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    with _lock:
        directory = os.path.dirname(SETTINGS_FILE)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(SETTINGS_FILE + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(settings, handle, ensure_ascii=False)
        os.replace(SETTINGS_FILE + ".tmp", SETTINGS_FILE)
