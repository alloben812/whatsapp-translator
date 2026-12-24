"""Short-lived read hints, keyed by session within a checkout. No paths or text."""

import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import time
from pathlib import Path


def action(mode, repo, event):
    session = event.get("session_id")
    if not isinstance(session, str) or not session.strip():
        return False
    # Hook events may carry a separate subagent id in the same session.
    payload = json.dumps([session, event.get("agent_id")], separators=(",", ":"))
    key = hashlib.sha256(payload.encode()).hexdigest()
    window = int(os.getenv("EVIDENCE_WINDOW_MIN", "30")) * 60
    if window <= 0:
        return False
    path = Path(os.getenv("VERIFY_READ_LOG") or Path(repo) / ".claude/.evidence-reads")
    if path.parent.is_symlink():
        return False
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= os.O_RDONLY if mode == "check" else os.O_RDWR
    if mode == "record":
        flags |= os.O_CREAT
    try:
        fd = os.open(path, flags, 0o600)
    except FileNotFoundError:
        return mode == "clear"
    with os.fdopen(fd, "rb" if mode == "check" else "r+b") as f:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
        ):
            return False
        fcntl.flock(fd, fcntl.LOCK_SH if mode == "check" else fcntl.LOCK_EX)
        now = time.time()
        data = f.read(262145)
        if len(data) > 262144:
            return False
        try:
            old = json.loads(data or b"{}")
        except ValueError:
            # Older releases kept paths. Never accept their unscoped hints.
            old = {}
        hints = {
            k: t
            for k, t in (old.items() if isinstance(old, dict) else [])
            if re.fullmatch("[a-f0-9]{64}", k)
            and type(t) in (float, int)
            and 0 <= now - t < window
        }
        if mode == "check":
            return key in hints
        if mode == "clear":
            hints.pop(key, None)
        elif mode == "record":
            hints[key] = now
        else:
            return False
        encoded = json.dumps(hints, separators=(",", ":")).encode()
        if len(encoded) > 262144:
            return False
        f.seek(0)
        f.write(encoded)
        f.truncate()
        f.flush()
        return True


if __name__ == "__main__":
    try:
        ok = action(sys.argv[1], sys.argv[2], json.load(sys.stdin))
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        ok = False
    sys.exit(0 if ok else 1)
