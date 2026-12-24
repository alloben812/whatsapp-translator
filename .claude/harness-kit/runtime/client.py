"""Declarative Codex registration and diagnostics. No trust changes."""
from pathlib import Path
import hashlib
import json
import subprocess
import sys

MATCH = "^(Bash|mcp__.*github.*)$"
PREVIOUS = 'bash "$(git rev-parse --path-format=absolute --git-common-dir)/../.claude/hooks/harness/codex.sh" '
OLD = 'bash "$(git rev-parse --show-toplevel)/.claude/hooks/harness/session-start-harness.sh"'


def read_settings(path):
    """Validate all groups before changing files. Reject duplicate JSON keys."""
    from budget import parse_json
    p = Path(path)
    data = parse_json(p.read_text(encoding="utf-8").strip() or "{}") if p.exists() else {}
    if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
        raise ValueError("invalid settings object: " + str(path))
    for entries in data.get("hooks", {}).values():
        if not isinstance(entries, list) or any(
                not isinstance(e, dict) or not isinstance(e.get("hooks"), list) or
                any(not isinstance(h, dict) or not isinstance(h.get("command", ""), str)
                    for h in e["hooks"]) for e in entries):
            raise ValueError("invalid hook list: " + str(path))
    json.dumps(data, allow_nan=False)
    return data


def remove_added(text, fragment, separator):
    """Preserve the line boundary if the owner appended text after our block."""
    prefix, hit, suffix = text.partition(fragment)
    if not hit:
        return text
    prefix = prefix.removesuffix(separator)
    if prefix and suffix and not prefix.endswith(("\n", "\r")) and not suffix.startswith(("\n", "\r")):
        prefix += "\n"
    return prefix + suffix


def read_manifest(path):
    """An empty, truncated or ambiguous manifest cannot establish ownership."""
    manifest = {}
    p = Path(path)
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            digest, sep, rel = line.partition("  ")
            if (not sep or not rel or rel in manifest or len(digest) != 64 or
                    any(c not in "0123456789abcdef" for c in digest)):
                raise ValueError("invalid manifest entry")
            manifest[rel] = digest
        if ".claude/harness-kit/VERSION" not in manifest:
            raise ValueError("missing version in manifest")
    return manifest


def claude_command(name, legacy=False):
    path = '"$CLAUDE_PROJECT_DIR"/.claude/hooks/harness/' + name
    if not legacy and name in ("merge-guard.sh", "workflow-budget.sh", "kill-switch.sh"):
        return ('test -s ' + path + ' && bash ' + path +
                ' || { echo "harness: hook unavailable" >&2; exit 2; }')
    return "bash " + path


def dispatch(mode, legacy=False):
    # A linked worktree uses the main checkout's reviewed dispatcher. In a
    # submodule or separate git dir, the common dir is not the checkout.
    return ('work=$(git rev-parse --show-toplevel) && '
            'common=$(git rev-parse --path-format=absolute --git-common-dir) && '
            'here=$(git rev-parse --absolute-git-dir) && '
            '{ if [ "$common" = "$here" ]; then root=$work; '
            'else case "$common" in */.git) root=${common%/.git} ;; *) exit 2 ;; esac; fi; '
            + ('test -s "$root/.claude/hooks/harness/codex.sh" && ' if mode == "guard" and not legacy else '') +
            'bash "$root/.claude/hooks/harness/codex.sh" ' + mode +
            '; } || { echo "harness: cannot verify Git hook source" >&2; exit 2; }')


COMMANDS = {OLD, PREVIOUS + "start", PREVIOUS + "guard", dispatch("start"), dispatch("guard"),
            dispatch("guard", legacy=True)}


def contains_registration(data):
    return any(row.get("command") in COMMANDS for groups in data.get("hooks", {}).values()
               for group in groups for row in group["hooks"])


def registrations(guard):
    result = {"SessionStart": ("^(startup|resume|clear)$", dispatch("start"))}
    if guard:
        result["PreToolUse"] = (MATCH, dispatch("guard"))
    return result


def configure(data, guard):
    hooks = data.setdefault("hooks", {})
    previous = {}
    for event in ("SessionStart", "PreToolUse"):
        groups = []
        for item in hooks.get(event, []):
            for row in item["hooks"]:
                if row.get("command") in COMMANDS:
                    previous[event] = row
            kept = [x for x in item["hooks"] if x.get("command") not in COMMANDS]
            if kept or not item["hooks"]:
                groups.append(dict(item, hooks=kept))
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    for event, (matcher, command) in registrations(guard).items():
        handler = previous.get(event, {"timeout": 10}).copy()
        handler.update(type="command", command=command)
        hooks.setdefault(event, []).append({"matcher": matcher, "hooks": [handler]})


def root_of(work):
    def resolve(option):
        value = subprocess.check_output(["git", "-C", str(work), "rev-parse",
                                         "--path-format=absolute", option], text=True)
        return Path(value.strip()).resolve()
    common = resolve("--git-common-dir")
    if common == resolve("--absolute-git-dir"):
        return resolve("--show-toplevel")
    if common.name != ".git":
        raise ValueError("linked tree with nonstandard main checkout, no trusted dispatcher")
    return common.parent


def diagnose(work):
    root = root_of(work)
    kit = Path(".claude/harness-kit")
    local = work / kit
    installed = root / kit
    config = root / ".codex/hooks.json"
    flags = (local / "flags").read_text().splitlines()
    codex = "--codex" in flags or "--codex-guard" in flags
    required = "--codex-guard" in flags and "--no-merge-guard" not in flags
    print("Codex: checkout", work, "hook source", root, "config", config)
    for checkout in {work, root}:
        manifest = checkout / kit / "manifest"
        if checkout == root and root != work and not config.is_file():
            continue
        lines = manifest.read_text(encoding="utf-8").splitlines()
        if not lines:
            raise ValueError("empty manifest")
        for line in lines:
            digest, rel = line.split("  ", 1)
            path = (checkout / rel).resolve()
            if checkout not in path.parents or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("manifest mismatch " + rel)
    if "--no-merge-guard" in flags:
        print("merge guard explicitly disabled")
    claude = work / ".claude/settings.json"
    read_settings(claude)
    print("Claude: checking configuration only. For local evidence use tests/probe.py --status.")
    for path in (claude, local / "runtime/guard.py", local / "runtime/budget.py"):
        print(path.name, hashlib.sha256(path.read_bytes()).hexdigest())
    if not config.is_file():
        if (work / ".codex/hooks.json").exists():
            print("NOT PROTECTED: checkout has registration but root does not")
            return False
        print("NOT PROTECTED: text only")
        return not codex and not (work / ".claude/hooks/harness/codex.sh").exists()
    data = read_settings(config)
    if not codex and not (work / ".claude/hooks/harness/codex.sh").exists() and not contains_registration(data):
        print("Codex: text only, unrelated settings preserved")
        return True
    if config.read_bytes() != (work / ".codex/hooks.json").read_bytes():
        raise ValueError("checkout and root registrations differ")
    if (local / "flags").read_bytes() != (installed / "flags").read_bytes():
        raise ValueError("checkout and root flags differ")
    if (local / "manifest").read_bytes() != (installed / "manifest").read_bytes():
        raise ValueError("checkout and root manifests differ")
    handlers = data.get("hooks", {})
    registered = [(ev, group.get("matcher"), h.get("type"), h.get("command"))
                  for ev, groups in handlers.items() for group in groups for h in group["hooks"]
                  if h.get("command") in COMMANDS]
    expected = registrations(required)
    if len(registered) != len(expected):
        raise ValueError("missing, unexpected or duplicate Codex registration")
    if codex and "--no-agents-block" not in flags and not (work/"AGENTS.md").exists():
        raise ValueError("missing AGENTS.md")
    for event, (matcher, command) in expected.items():
        if (event, matcher, "command", command) not in registered:
            print("NOT PROTECTED: missing registration", event)
            return False
    if not (root / ".claude/hooks/harness/codex.sh").is_file():
        print("NOT PROTECTED: missing dispatcher")
        return False
    print("working version", (local / "VERSION").read_text().strip(),
          "root version", (installed / "VERSION").read_text().strip())
    if (local / "VERSION").read_bytes() != (installed / "VERSION").read_bytes():
        print("NOT PROTECTED: versions differ, probe required")
        return False
    print("merge guard:", "configured (live trust and enforcement unverified)"
          if required else "not requested; check effective root configuration")
    for path in (config, root / ".claude/hooks/harness/codex.sh", installed / "runtime/guard.py"):
        print(path.name, hashlib.sha256(path.read_bytes()).hexdigest())
    return True


if __name__ == "__main__":
    try:
        sys.exit(0 if diagnose(Path(sys.argv[1]).resolve()) else 1)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit("NOT PROTECTED: " + str(exc))
