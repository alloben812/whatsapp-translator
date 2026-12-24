"""Portable, content-bound review receipts for Git working trees."""
import argparse
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import unicodedata

sys.dont_write_bytecode = True
from budget import check_row, records, markdown, prose, parse_json

ALGORITHM = "sha256-nfc-v1"
SERVICE = {"runs", "receipt", "history"}
TITLES = {
    "Сейчас": "now", "Сделано, не повторять": "done", "Дальше": "next",
    "Решения владельца": "decisions", "Контракт": "contract", "Прогоны": "runs",
    "Квитанция": "receipt", "История": "history", "Now": "now", "Done": "done",
    "Next": "next", "Decisions": "decisions", "Contract": "contract",
    "Runs": "runs", "Receipt": "receipt", "History": "history",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def headings(text):
    for i, line, lang in markdown(text):
        if lang is not None:
            continue
        m = re.match(r"^#{1,2}\s+(.+)", line)
        if m:
            yield i, m[1].strip()
        elif re.match(r"^ {1,3}#{1,2}\s|^\s*={3,}\s*$", line):
            raise ValueError("use unindented ATX headings")


def sections(text, aliases=None):
    names = TITLES.copy()
    for title, key in (aliases or {}).items():
        if key not in TITLES.values() or (title in names and names[title] != key):
            raise ValueError("invalid heading map")
        names[title] = key
    lines = text.splitlines(keepends=True)
    titles = list(headings(text))
    if sum(bool(re.search("читать первым|read first", title, re.I))
           for _, title in titles) > 1:
        raise ValueError("duplicate entry point")
    result, protected = {}, lines[:titles[0][0]] if titles else []
    for j, (start, title) in enumerate(titles):
        end = titles[j + 1][0] if j + 1 < len(titles) else len(lines)
        key = names.get(re.sub(r"\s+\([^)]*\)$", "", title)) if lines[start].startswith("## ") else None
        content = "".join(lines[start + 1:end])
        if key:
            if key in result:
                raise ValueError("duplicate section: " + key)
            result[key] = content
        protected.append(lines[start])
        if key not in SERVICE:
            protected.append(content)
        else:
            if re.search(r"(?m)^\s*(?:#{1,6}\s+|[-=]{3,}\s*$)", prose(content)):
                raise ValueError("ambiguous service boundary")
            for row in records(content):
                check_row(row)
                if (key, row.get("kind")) not in (("runs","run"), ("receipt","receipt")):
                    raise ValueError("wrong service section")
    for key in ("now", "done", "next", "decisions", "contract"):
        if not result.get(key, "").strip():
            raise ValueError("missing or empty section: " + key)
    for row in records(result["contract"]):
        check_row(row)
        if row["kind"] != "budget":
            raise ValueError("only budgets in contract")
    return result["contract"].encode(), "".join(protected).encode()


def name(path):
    if not isinstance(path, str) or any(c in path for c in "\r\n\0\\"):
        raise ValueError("invalid path")
    if any(p in ("", ".", "..", ".git") for p in path.split("/")):
        raise ValueError("use repo-relative paths")
    return unicodedata.normalize("NFC", path)


def checked(root, path):
    name(path)
    p = root
    for part in path.split("/"):
        p = p / part
        if p.is_symlink():
            raise ValueError("symlink in scope: " + path)
    return p


def inventory(root, paths):
    pathspec = [name(p) for p in paths]
    if not pathspec or len(set(pathspec)) != len(pathspec):
        raise ValueError("empty/duplicate scope")
    raw = subprocess.check_output(["git", "-C", str(root), "ls-files", "-z",
                                   "--cached", "--others", "--exclude-standard"])
    tracked = set()
    if b".DS_Store\0" in raw:
        tracked = set(subprocess.check_output(["git", "-C", str(root), "ls-files", "-z",
                                               "--cached"]).split(b"\0"))
    found, matched, spellings = {}, set(), {}
    for item in raw.split(b"\0"):
        if not item:
            continue
        original = item.decode("utf-8")
        nfc = unicodedata.normalize("NFC", original)
        hits = [p for p in pathspec if nfc == p or nfc.startswith(p + "/")]
        if not hits:
            continue
        if nfc.split("/")[-1] == ".DS_Store" and item not in tracked and nfc not in pathspec:
            continue
        if nfc in found:
            raise ValueError("ambiguous Unicode name or unresolved index: " + nfc)
        # Reject collisions even when a case-insensitive filesystem resolves
        # both index entries to the same file. Include directory components.
        parts = nfc.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            if spellings.setdefault(prefix.casefold(), prefix) != prefix:
                raise ValueError("case collision: " + prefix)
        found[nfc] = checked(root, original)
        matched.update(hits)
    if matched != set(pathspec):
        raise ValueError("missing scope: " + str(set(pathspec) - matched))
    return found


def snapshot(root, spec_path):
    spec = parse_json(checked(root, spec_path).read_text(encoding="utf-8"))
    if set(spec) - {"task","contract","handoff","mode","paths","headings"}:
        raise ValueError("unsupported scope option")
    if not isinstance(spec["paths"], list):
        raise ValueError("expected a list of paths")
    if not isinstance(spec["task"],str) or not spec["task"].strip() or type(spec["contract"]) is not int or spec["contract"] <= 0:
        raise ValueError("invalid contract")
    handoff = checked(root, spec["handoff"])
    contract, projection = sections(handoff.read_text(encoding="utf-8"), spec.get("headings"))
    for row in records(contract.decode()):
        if row["task"] != spec["task"] or row["contract"] != spec["contract"]:
            raise ValueError("budget contract mismatch")
    mode = spec.get("mode", "projected")
    if mode not in ("projected", "full"):
        raise ValueError("invalid mode")
    files = inventory(root, spec["paths"])
    lines = []
    for path in sorted(files, key=lambda p: p.encode("utf-8")):
        f = files[path]
        if not f.is_file():
            raise ValueError("missing or unsupported: " + path)
        # Project only the declared path, never another file sharing its inode.
        body = projection if mode == "projected" and path == name(spec["handoff"]) else f.read_bytes()
        lines.append(digest(body) + "  " + path + "\n")
    canon = json.dumps(spec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return dict(v=1, kind="receipt", task=spec["task"], contract=spec["contract"],
                algorithm=ALGORITHM, contract_hash=digest(contract),
                scope_hash=digest(unicodedata.normalize("NFC", canon).encode()),
                manifest_hash=digest("".join(lines).encode())), "".join(lines)


def compare(expected, actual):
    for key in ("v", "kind", "task", "contract", "algorithm", "contract_hash",
                "scope_hash", "manifest_hash"):
        if type(expected[key]) is not type(actual[key]) or expected[key] != actual[key]:
            raise ValueError("устарела: " + key)


def verify(root, spec, row):
    check_row(row)
    current, manifest = snapshot(root, spec)
    compare(row, current)
    if row.get("verdict") != "PASS" or not isinstance(row.get("reviewer"),str) or not row["reviewer"].strip():
        raise ValueError("no reviewer PASS")
    date.fromisoformat(row["date"])
    if checked(root, row["manifest"]).read_bytes() != manifest.encode():
        raise ValueError("manifest mismatch")
    evidence = checked(root, row["evidence"]).read_bytes()
    review = parse_json(evidence)
    compare(review, current)
    if any(row[k] != review[k] for k in ("verdict", "reviewer", "date", "manifest")):
        raise ValueError("review metadata mismatch")
    if not evidence.strip() or digest(evidence) != row["evidence_hash"]:
        raise ValueError("evidence missing or changed")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("action", choices=["lint", "prepare", "issue", "check"])
    p.add_argument("file", help="handoff for lint, otherwise scope JSON")
    p.add_argument("record", nargs="?", help="snapshot JSON or receipt JSON")
    p.add_argument("--manifest")
    p.add_argument("--review", help="independent review JSON, not generated by this tool")
    args = p.parse_args()
    root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"],
                                        text=True).strip())
    if args.action == "lint":
        sections(checked(root, args.file).read_text(encoding="utf-8"))
        print("structure OK")
        return
    if args.action == "prepare":
        row, manifest = snapshot(root, args.file)
        with checked(root, args.manifest).open("xb") as out:
            out.write(manifest.encode())
        row["manifest"] = args.manifest
    else:
        row = parse_json(checked(root, args.record).read_text(encoding="utf-8"))
        if args.action == "check":
            verify(root, args.file, row)
            print("актуальна")
            return
        evidence = checked(root, args.review).read_bytes()
        review = parse_json(evidence)
        compare(row, review)
        row.update(reviewer=review["reviewer"], verdict=review["verdict"],
                   date=review["date"], evidence=args.review, evidence_hash=digest(evidence))
        verify(root, args.file, row)
    print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, TypeError, AttributeError, OSError, subprocess.CalledProcessError) as e:
        sys.exit("проверить невозможно: " + str(e))
