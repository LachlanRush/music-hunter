"""YouTube cookies uploaded in the app (thread #79): the PC's 256 kbps fetches need a signed-in cookies file
(`[quality] cookies_file`), which lapses every couple of weeks. Tapping the "YouTube cookies expired" notice uploads
a new one to the Pi; it waits there (`secrets/`, never in a snapshot, migrate or Sync) until the PC worker collects
it, and is deleted on the Pi once the PC has saved it. In local mode it goes straight to the cookies file."""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

from . import db
from . import config
from .config import CONFIG

MAX_BYTES = 1_000_000
DOMAINS = ("youtube.com", "google.com")
SIGNED_IN = ("SID", "__Secure-3PSID", "LOGIN_INFO")   # one of these on youtube.com: a signed-in session
HEADER = "# Netscape HTTP Cookie File\n"


def pending_file() -> Path:
    return config.ROOT / "secrets" / "youtube-cookies.upload.txt"


def clean(text: str) -> str:
    """The youtube.com / google.com lines of a cookies.txt (Netscape format), with its header. ValueError with a
    short reason if it isn't one, or isn't signed in."""
    if len(text.encode()) > MAX_BYTES:
        raise ValueError("That file is too big for a cookies file")
    keep, signed_in = [], False
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        f = line.split("\t")
        if len(f) != 7 or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        domain = f[0].removeprefix("#HttpOnly_").lstrip(".").lower()
        if not any(domain == d or domain.endswith("." + d) for d in DOMAINS):
            continue
        keep.append(line)
        if domain.endswith("youtube.com") and f[5] in SIGNED_IN and f[6]:
            signed_in = True
    if not keep:
        raise ValueError("That isn't a cookies.txt file with YouTube's cookies")
    if not signed_in:
        raise ValueError("Those cookies aren't signed in to YouTube")
    return HEADER + "\n".join(keep) + "\n"


def _write(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(file.parent, 0o700)
    tmp = file.with_name(file.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, file)


def upload(lib, text: str) -> str:
    """Check and keep an uploaded cookies file. Returns 'waiting' (for the PC) or 'saved' (local mode)."""
    text = clean(text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    lines = text.count("\n") - 1
    if CONFIG["worker"]["mode"] != "remote":
        from .analysis import Quality
        _write(Quality.cookies(), text)
        Quality.signed_in_at = None
        db.log_event(lib, "youtube_cookies_uploaded", hash=digest[:12], lines=lines, to="pc")
        return "saved"
    _write(pending_file(), text)
    db.set_setting(lib, "youtube_cookies_pending", {"hash": digest, "at": time.time()}, log=False)
    db.log_event(lib, "youtube_cookies_uploaded", hash=digest[:12], lines=lines, to="pi")
    return "waiting"


def pending(lib) -> tuple[str, str] | None:
    """(text, hash) of an uploaded file the PC hasn't collected yet."""
    s = db.get_setting(lib, "youtube_cookies_pending")
    if not s:
        return None
    try:
        return pending_file().read_text(), s["hash"]
    except OSError:
        db.set_setting(lib, "youtube_cookies_pending", None, log=False)
        return None


def collected(lib, digest: str) -> bool:
    """The PC has saved the file with this hash: the Pi's copy goes."""
    s = db.get_setting(lib, "youtube_cookies_pending")
    if not s or s.get("hash") != digest:
        return False
    pending_file().unlink(missing_ok=True)
    db.set_setting(lib, "youtube_cookies_pending", None, log=False)
    db.log_event(lib, "youtube_cookies_collected", hash=digest[:12])
    return True
