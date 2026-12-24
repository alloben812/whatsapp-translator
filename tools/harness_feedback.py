"""Optional local pilot diary. No network, model calls or free text."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

VERSION = "1.2.1-lab.1"
ROLES = ("owner", "author", "reviewer", "receiver")
CLIENTS = ("codex", "claude", "other")
EVENTS = (
    "accepted",
    "reworked",
    "rejected",
    "repeat",
    "bad_handoff",
    "good_handoff",
    "false_stop",
    "missed_stop",
    "false_pass",
    "wrong_model",
    "budget",
    "privacy",
    "missing_hook",
    "friction",
    "rollback",
)
KINDS = ("code", "document", "research", "other")
SEVERE = ("privacy", "missed_stop", "false_pass", "budget", "wrong_model")
NAME = "harness-pilot-121.jsonl"


def gitdir():
    path = subprocess.check_output(
        ["git", "rev-parse", "--absolute-git-dir"], text=True
    ).strip()
    directory = Path(path)
    if (
        not directory.is_absolute()
        or directory.resolve() != directory
        or not directory.is_dir()
    ):
        raise ValueError("invalid Git directory")
    return directory


def open_local(path, write=False):
    flags = (
        os.O_NOFOLLOW
        | os.O_NONBLOCK
        | (os.O_APPEND | os.O_CREAT | os.O_WRONLY if write else os.O_RDONLY)
    )
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > 4 * 1024 * 1024
        ):
            raise ValueError("expected private, regular pilot file under 4 MiB")
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        return os.fdopen(fd, "ab" if write else "rb")
    except Exception:
        os.close(fd)
        raise


def valid(row):
    return (
        type(row) is dict
        and set(row) == {"day", "kit", "role", "client", "event", "kind", "minutes"}
        and row["kit"] == VERSION
        and row["role"] in ROLES
        and row["client"] in CLIENTS
        and row["event"] in EVENTS
        and row["kind"] in KINDS
        and type(row["day"]) is str
        and datetime.strptime(row["day"], "%Y-%m-%d").date().isoformat() == row["day"]
        and (
            row["minutes"] is None
            or (
                row["role"] == "owner"
                and type(row["minutes"]) is int
                and 0 <= row["minutes"] <= 1440
            )
        )
    )


def summary(directory):
    events, roles, clients, counts, days = (
        Counter(),
        Counter(),
        Counter(),
        Counter(),
        Counter(),
    )
    corrupt = 0
    minutes = []
    try:
        f = open_local(directory / NAME)
    except FileNotFoundError:
        return {"records": 0, "events": {}, "invalid": 0, "stop_signals": 0}
    with f:
        for raw in f:
            try:
                r = json.loads(raw)
                if not valid(r):
                    raise ValueError()
            except (ValueError, TypeError, RecursionError):
                corrupt += 1
                continue
            events[r["event"]] += 1
            roles[r["role"]] += 1
            clients[r["client"]] += 1
            counts[r["kind"]] += 1
            days[r["day"]] += 1
            if r["minutes"] is not None:
                minutes.append(r["minutes"])
    return dict(
        records=sum(events.values()),
        events=dict(events),
        roles=dict(roles),
        clients=dict(clients),
        kinds=dict(counts),
        days=dict(days),
        invalid=corrupt,
        stop_signals=sum(events[k] for k in SEVERE),
        owner_minutes=sum(minutes) if minutes else None,
        owner_samples=len(minutes),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True, dest="mode")
    sub.add_parser("summary")
    one = sub.add_parser("add")
    one.add_argument("role", choices=ROLES)
    one.add_argument("client", choices=CLIENTS)
    one.add_argument("kind", choices=KINDS)
    one.add_argument("event", choices=EVENTS)
    one.add_argument("--minutes", type=int)
    a = parser.parse_args()
    directory = gitdir()
    if a.mode == "summary":
        print(json.dumps(summary(directory), sort_keys=True))
        return
    row = dict(
        day=datetime.now(timezone.utc).date().isoformat(),
        kit=VERSION,
        role=a.role,
        client=a.client,
        event=a.event,
        kind=a.kind,
        minutes=a.minutes,
    )
    if not valid(row) or (
        a.event in ("accepted", "reworked", "rejected") and a.role != "owner"
    ):
        parser.error(
            "Only the owner may supply an acceptance decision or 0–1440 minutes"
        )
    record = (json.dumps(row, separators=(",", ":")) + "\n").encode()
    with open_local(directory / NAME, True) as f:
        f.write(record)
        f.flush()
        os.fsync(f.fileno())
    print(
        "Recorded locally. Pause the affected step and inform the owner."
        if a.event in SEVERE
        else "Recorded locally."
    )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        sys.exit("Local pilot log unavailable: " + type(e).__name__)
