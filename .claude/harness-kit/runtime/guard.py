"""Advisory PreToolUse checks. Never execute the command under inspection."""
from datetime import datetime, timezone
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import shlex
import uuid
import time
import subprocess
import sys

sys.dont_write_bytecode = True
# github/github-mcp-server and the GitHub connector in Codex Apps.
MCP_MERGES = {"merge_pull_request", "enable_auto_merge"}
MCP_WRITES = {"create_or_update_file", "push_files", "delete_file",
              "create_file", "update_file", "update_ref"}
# Retain conservative checks for names accepted by the earlier candidate.
# This is not evidence of delivery on any particular server.
LEGACY_MERGES = {"merge_pr", "enable_pull_request_auto_merge", "merge_branch", "merge_branches"}


def git(cwd, *args):
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                            text=True, timeout=4)
    return result.stdout.strip() if result.returncode == 0 else ""


def bases(cwd):
    marker = cwd / ".claude/harness-kit/base-branch"
    names = os.getenv("HARNESS_BASE_BRANCH") or (
        marker.read_text().strip() if marker.is_file() else "")
    if not names:
        names = git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if names.startswith("origin/"):
            names = names[7:]
    return {n.strip() for n in (names or "main,master").split(",")}


def destination(ref):
    return re.sub("^refs/heads/", "", ref.lstrip("+").split(":")[-1])


def targets_base(ref, protected):
    target = destination(ref)
    return (ref == ":" or target in protected or
            ("*" in target and any(fnmatchcase(b, target) for b in protected)))


def api(tokens, protected):
    # Normalize both forms of gh options without reading referenced input files.
    tokens = [part for t in tokens for part in (
        t.split("=", 1) if t.startswith(("--field=", "--raw-field=", "--input=")) else
        [t[:2], t[2:].lstrip("=")] if len(t) > 2 and t[:2] in ("-f", "-F") else [t])]
    text = " ".join(tokens)
    if re.search(r"\b(mergePullRequest|enablePullRequestAutoMerge)\b", text):
        return "GraphQL merge"
    method = re.search(r"(?:-X|--method)[ =]*(GET|HEAD|PUT|POST|PATCH|DELETE)\b", text, re.I)
    write = (method[1].upper() not in ("GET", "HEAD") if method else
             any(x in ("-f", "-F", "--field", "--raw-field", "--input") for x in tokens))
    if not write:
        return None
    if re.search(r"/(?:merges|merge|(?:ccr/)?auto_merge)(?:[\s?]|$)", text):
        return "GitHub merge"
    if "/contents/" in text:
        branch = re.search(r"(?:^|\s)branch=([^\s]+)", text)
        if not branch or destination(branch[1]) in protected:
            return "GitHub contents"
    for ref in re.findall(r"/git/refs?/heads/([^\s?]+)|ref=refs/heads/([^\s]+)", text):
        if (ref[0] or ref[1]) in protected:
            return "GitHub base ref"


def operands(tokens, takes_value):
    it = iter(tokens)
    for word in it:
        if word in takes_value:
            next(it, None)
        elif word == "-" or not word.startswith("-"):
            yield word


def git_args(words, cwd):
    while words and words[0].startswith("-"):
        opt = words.pop(0)
        if opt in {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"}:
            if not words:
                break
            value = words.pop(0)
            if opt in ("-C", "--work-tree"):
                cwd = cwd / value
        elif opt.startswith("-C"):
            cwd = cwd / opt[2:]
        elif opt.startswith("--work-tree="):
            cwd = cwd / opt.split("=", 1)[1]
    return cwd.resolve()


def gh_args(words):
    # Global flags can occur on either side of "pr".
    result = []
    while words:
        token = words.pop(0)
        if token in ("-R", "--repo"):
            if words:
                words.pop(0)
        elif not token.startswith(("-R", "--repo=")):
            result.append(token)
            if token != "pr":
                break
    return result + words


def switched_branch(action, words, cwd, protected, history):
    """Infer a switch only where a checkout pathspec cannot masquerade as a branch."""
    names = list(operands(words, {"--conflict", "--pathspec-from-file"}))
    create = {"-b", "-B"} if action == "checkout" else {"-c", "-C", "--create", "--force-create"}
    for i, word in enumerate(words):
        if word == "--":
            break
        if word in create | {"--orphan"} and i + 1 < len(words):
            return destination(words[i + 1])
        if word[:2] in create and len(word) > 2:
            return destination(word[2:])
        if word.startswith(("--create=", "--force-create=", "--orphan=")):
            return destination(word.split("=", 1)[1])
    if action == "checkout" and (
            len(names) != 1 or ("--" in words and words.index("--") < len(words) - 1)
            or set(words) & {"-p", "--patch", "--pathspec-from-file"}
            or any(w.startswith("--pathspec-from-file=") for w in words)):
        return None
    if not names:
        return None
    candidate = destination(names[0])
    previous = re.fullmatch(r"@\{-(\d+)\}", candidate)
    if candidate == "-" or previous:
        index = int(previous[1]) if previous else 1
        if 1 <= index <= len(history):
            return history[-index]
        return git(cwd, "rev-parse", "--abbrev-ref", "@{-%d}" % (index-len(history))) or None
    if set(words) & {"--track", "-t"} and "/" in candidate:
        candidate = candidate.split("/", 1)[1]
    if (action == "switch" or candidate in protected or
            git(cwd, "show-ref", "--verify", "--hash", "refs/heads/" + candidate)):
        return candidate


def segments(command):
    # Treat newlines *outside* quoted GraphQL and messages as command boundaries.
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    words = []
    for token in lexer:
        if re.fullmatch(r"[;&|\n]+", token):
            if words:
                yield words
                words = []
        else:
            words.append(token)
    if words:
        yield words


def shell_reason(command, root, protected, directory=None):
    root = root.resolve()
    directory = directory or root
    branches, history = {}, {}
    try:
        commands = list(segments(command))
    except ValueError:
        commands = [chunk.split() for chunk in re.split(r"[\n;&|]+", command)]
    for words in commands:
        while words and re.match(r"^\w+=", words[0]):
            words.pop(0)
        if not words:
            continue
        exe = os.path.basename(words.pop(0))
        if exe == "cd" and words:
            directory = (directory / words[-1]).resolve()
        if exe == "gh":
            words = gh_args(words)
            if words[:2] == ["pr", "merge"]:
                return "gh pr merge"
            if words[:1] == ["api"]:
                reason = api(words, protected)
                if reason:
                    return reason
        if exe != "git":
            continue
        cwd = git_args(words, directory)
        if not words:
            continue
        action = words.pop(0)
        if action not in {"checkout", "switch", "push", "merge", "branch", "fetch", "update-ref"}:
            continue
        if cwd != root:
            top = git(cwd, "rev-parse", "--show-toplevel")
            if top:
                cwd = Path(top).resolve()
        if cwd != root:
            protected_here = protected | bases(cwd)
        else:
            protected_here = protected

        def current():
            return branches.get(cwd) or git(cwd, "branch", "--show-current")

        if action in ("switch", "checkout"):
            previous = history.setdefault(cwd, [])
            branch = switched_branch(action, words, cwd, protected_here, previous)
            active = current() if branch else None
            if branch and branch != active:
                previous.append(active)
                branches[cwd] = branch
        if action == "merge":
            if set(words) & {"--abort", "--quit"}:
                continue
            targets = list(operands(words, {"-m", "--message", "-s", "--strategy", "-X",
                                            "--strategy-option", "-F", "--file", "--into-name"}))
            if not targets:
                branch = current()
                if not branch or branch in protected_here:
                    return "git merge"
            for name in targets:
                if name not in protected_here and name not in {"origin/" + b for b in protected_here}:
                    return "git merge " + name
            if branches.get(cwd) in protected_here:
                return "git merge"
        if action == "push":
            if any(t in ("--mirror", "--force", "--force-with-lease", "--all", "--branches") or
                   re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", t) or
                   t.startswith(("+", "--force-with-lease=")) for t in words):
                return "force/bulk push"
            args = list(operands(words, {"-o", "--push-option", "--receive-pack", "--exec", "--repo"}))
            explicit_repo = any(t == "--repo" or t.startswith("--repo=") for t in words)
            refs = args if explicit_repo else args[1:]
            if any(targets_base(ref, protected_here) for ref in refs):
                return "push в основную ветку"
            if (not refs or "HEAD" in refs or "@" in refs or any(t.startswith("$(git") for t in args)) and current() in protected_here:
                return "push текущей основной ветки"
        if action in {"branch", "fetch", "update-ref"}:
            args = list(operands(words, {"-m"}))
            if action == "branch" and not set(words) & {"-f", "--force", "-D"}:
                continue
            if action == "fetch":
                args = [t for t in args[1:] if ":" in t]
            else:
                args = args[:1]
            if any(targets_base(t, protected_here) for t in args):
                return "git base ref"


def workflow(data, root):
    from budget import preflight, parse_json
    root = root.resolve()
    args = data.get("args") or {}
    if isinstance(args, str):
        args = parse_json(args)
    if not isinstance(args, dict) or not args.get("budgetFile"):
        return "Workflow: нет привязки к согласованному бюджету"
    path = (root / args["budgetFile"]).resolve()
    if root not in path.parents:
        return "budget outside this checkout"
    if args.get("client") != "claude":
        return "unexpected client"
    resume = data.get("resumeFromRunId")
    if ("resumeFromRunId" in data or "resumeFromRunId" in args or args.get("firstUncached", 1) != 1):
        if not isinstance(resume, str) or not resume.strip() or args.get("resumeFromRunId", resume) != resume:
            return "Workflow: missing or inconsistent tool resume id"
        if "usedCalls" not in args:
            return "Workflow: missing previous usage"
        args = dict(args, resumeFromRunId=data["resumeFromRunId"])
    reason = preflight(path.read_text(encoding="utf-8"), args, workflow=True)
    return "Workflow: " + reason if reason else None


def inspect(event, root):
    tool = event.get("tool_name", "")
    data = event.get("tool_input") or {}
    if tool == "Workflow":
        return workflow(data, root)
    if tool.startswith("mcp__"):
        server, _, operation = tool[5:].partition("__")
        if "github" not in server.lower() and not operation.lower().startswith("github_"):
            return None
        operation = operation.lower().removeprefix("github_")
        if operation in MCP_MERGES or operation in LEGACY_MERGES:
            return "GitHub MCP merge"
        if operation in MCP_WRITES or operation == "create_commit_on_branch":
            ref = data.get("branch_name") or data.get("branch") or data.get("ref")
            if not ref or data.get("force") or destination(ref) in bases(root):
                return "GitHub MCP protected write"
        return None
    return shell_reason(data.get("command") or data.get("cmd", ""), root, bases(root),
                        Path(event.get("cwd") or root))


def audit(root, client, event, decision):
    if os.getenv("HARNESS_SELFCHECK") == "1":
        return
    folder = git(root, "rev-parse", "--absolute-git-dir")
    if not folder:
        return
    # Only fixed metadata. Keep the last 128 KiB per worktree, including rotation.
    path = Path(folder) / "harness-events.jsonl"
    tool = event.get("tool_name")
    version = str(event.get("client_version", "unknown"))
    if not re.fullmatch(r"[0-9][0-9.a-z+-]{0,39}", version, re.I):
        version = "unknown"
    record = dict(event="PreToolUse", probe=uuid.uuid4().hex, client_version=version,
                  time=datetime.now(timezone.utc).isoformat(), client=client,
                  rule="budget" if tool == "Workflow" else "merge", decision=decision)
    # Correlate only the disposable probe, never persist the original command.
    if tool == "Bash":
        data = event.get("tool_input") or {}
        try:
            argv = shlex.split(data.get("command") or data.get("cmd") or "")
        except ValueError:
            argv = []
        if (len(argv) == 5 and argv[:2] == ["git", "-C"] and argv[3:] == ["merge", "canary"]):
            match = re.fullmatch(r"kit-probe-([a-f0-9]{32})", Path(argv[2]).parent.name)
            if match and Path(argv[2]).name == "target":
                record["probe"] = match[1]
    for old in (path, path.with_suffix(".previous")):
        if old.is_symlink():
            raise OSError("unexpected audit path")
        if old.is_file() and old.stat().st_mtime < time.time() - 30 * 86400:
            old.unlink()
    if path.is_file() and path.stat().st_size >= 65536:
        path.replace(path.with_suffix(".previous"))
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(record) + "\n")


def main():
    client = sys.argv[1]
    decision = "ask" if client == "claude" else "deny"
    try:
        event = json.load(sys.stdin)
        cwd = event.get("cwd") or os.getcwd()
        root = Path(git(cwd, "rev-parse", "--show-toplevel") or cwd).resolve()
        reason = inspect(event, root)
    except Exception:  # A missing/broken ledger must still produce a blocking decision.
        reason = "Не удалось проверить событие или загрузить обработчик бюджета"
        event = {}
        root = Path.cwd()
    if reason:
        prompt = ("Уточните лимит и подтвердите остаток до запуска."
                  if event.get("tool_name") == "Workflow" else
                  "Влитие передайте владельцу или Claude с ОК на PR и SHA."
                  if decision == "deny" else "Проверьте предмет и границы разрешения.")
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": decision,
            "permissionDecisionReason": reason + ". Нужно явное решение владельца. "
            + prompt}},
            ensure_ascii=False))
    try:
        if reason or event.get("tool_name") == "Workflow":
            audit(root, client, event, decision if reason else "pass")
    except (OSError, subprocess.SubprocessError):
        print("harness: audit unavailable", file=sys.stderr)
    return True  # The installed entry points require an explicit completion signal.


if __name__ == "__main__":
    main()
