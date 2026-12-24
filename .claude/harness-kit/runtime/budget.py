"""Offline budget ledger. One fenced jsonl block per service section."""
import argparse
from collections import defaultdict
from datetime import date
import json
import math
from pathlib import Path
import re
import sys

UNITS = {"input_tokens", "output_tokens", "cache_read_tokens", "total_tokens",
         "calls", "minutes", "weekly_remaining_pct"}
KEY = ("task", "contract", "client", "scope")


def number(x):
    return type(x) in (int, float) and x >= 0 and (type(x) is int or math.isfinite(x))


def markdown(text):
    """Yield (line number, line, language). None marks prose, '' non-ledger code."""
    fence = None
    for i, line in enumerate(text.splitlines(keepends=True)):
        if fence:
            if re.fullmatch(r"[ \t]*" + fence[0] + r"{" + str(len(fence)) + r",}\s*", line):
                fence = None
            else:
                yield i, line, language
            continue
        marker = re.match(r"^[ \t]*(`{3,}|~{3,})(.*)", line)
        if marker:
            fence, info = marker.groups()
            language = (info.strip().split() or [""])[0].lower()
        else:
            yield i, line, None
    if fence:
        raise ValueError("unclosed fence")


def prose(text):
    return "".join(line for _, line, lang in markdown(text) if lang is None)


def parse_json(text):
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate JSON key")
        return fields
    return json.loads(text, object_pairs_hook=unique)


def records(text):
    for _, line, lang in markdown(text):
        if lang in {"jsonl", "harness-v1"} and line.strip():
            row = parse_json(line)
            if not isinstance(row, dict):
                raise ValueError("invalid row")
            yield row


def group(row):
    return tuple(row[k] for k in KEY)


def check_row(r):
    if type(r.get("v")) is not int or r.get("v") != 1 or r.get("kind") not in ("budget", "run", "receipt"):
        raise ValueError("unknown format")
    if r["kind"] == "receipt":
        if (not all(r.get(k) for k in ("task", "contract", "verdict", "reviewer", "date",
                                       "algorithm", "manifest", "evidence")) or
                not all(re.fullmatch("[0-9a-f]{64}", str(r.get(k, ""))) for k in
                        ("scope_hash", "contract_hash", "manifest_hash", "evidence_hash"))):
            raise ValueError("invalid receipt")
        return
    if not all(isinstance(r.get(k), str) and r[k].strip()
               for k in ("task", "client", "scope")):
        raise ValueError("missing task/client/scope")
    if not (r["kind"] == "run" and "contract" in r and r["contract"] is None) and (
            type(r.get("contract")) is not int or r["contract"] < 1):
        raise ValueError("missing contract version")
    if r["kind"] == "run":
        if not all(isinstance(r.get(k), str) and r[k] for k in ("run","source")) or type(r.get("attempt")) is not int:
            raise ValueError("missing run identity")
        if r.get("phase", "work") not in ("work", "review", "retry"):
            raise ValueError("invalid phase")
        if r["attempt"] < 1 or r.get("mode") not in ("delta", "cumulative", "unknown"):
            raise ValueError("invalid attempt/mode")
    else:
        reserve = r.get("reserve", {})
        if not isinstance(reserve, dict) or not all(type(v) is int and v >= 0 for v in reserve.values()):
            raise ValueError("invalid reserve")
        if set(reserve) - {"retry","review"} or reserve.get("retry", 0) > 1 or reserve.get("review", 0) > 1:
            raise ValueError("only one review and one retry")
        fallback = r.get("fallback")
        if fallback is not None and (not isinstance(fallback, dict) or
                set(fallback) != {"calls", "minutes"} or type(fallback["calls"]) is not int or
                not all(number(x) for x in fallback.values())):
            raise ValueError("invalid fallback")
    values = r.get("limits" if r["kind"] == "budget" else "usage")
    if not isinstance(values, dict) or not values:
        raise ValueError("missing units")
    for u, n in values.items():
        if u not in UNITS or not number(n) or (u == "calls" and type(n) is not int):
            raise ValueError("unknown unit or quantity")
        if u == "weekly_remaining_pct" and (r["kind"] == "budget" or n > 100):
            raise ValueError("weekly percentage is a snapshot")


def ledger(text):
    budgets, runs, groups, errors = {}, {}, defaultdict(list), []
    for i, r in enumerate(records(text), 1):
        try:
            check_row(r)
            if r["kind"] == "receipt":
                continue
            k = group(r)
            if r["kind"] == "budget":
                if k in budgets:
                    raise ValueError("duplicate budget")
                budgets[k] = r
                groups[k]
            else:
                key = k + (r["run"], r["attempt"], r["source"])
                if key in runs and runs[key] != r:
                    raise ValueError("conflicting duplicate")
                runs[key] = r
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(f"row {i}: unknown ({exc})")
    for r in runs.values():
        groups[group(r)].append(r)
    return budgets, groups, errors


def total(rows, unit):
    """Sum independent runs. Cumulative snapshots replace previous readings."""
    if unit == "weekly_remaining_pct":
        return [r["usage"][unit] for r in rows if unit in r["usage"]]
    streams = defaultdict(list)
    seen = set()
    for r in rows:
        if unit not in r["usage"]:
            continue
        key = (r["run"], r["attempt"])
        if key in seen:
            return None  # two sources claim the same measurement
        seen.add(key)
        streams[r["run"], r["source"]].append(r)
    if len(seen) != len({(r["run"], r["attempt"]) for r in rows}):
        return None
    low = high = 0
    for stream in streams.values():
        a = b = 0
        for r in sorted(stream, key=lambda x: x["attempt"]):
            n = r["usage"][unit]
            if r["mode"] == "delta":
                a, b = a + n, b + n
            elif r["mode"] == "unknown":
                a, b = max(a, n), b + n
            else:
                if n < b:  # ambiguous reset: use another run id
                    return None
                a = b = n
        low += a
        high += b
    return [low, high]


def report(text):
    budgets, groups, errors = ledger(text)
    result, overall = [], defaultdict(list)
    for k, rows in groups.items():
        limits = budgets.get(k, {}).get("limits", {})
        units = set(limits).union(*(set(r["usage"]) for r in rows))
        usage = {u: total(rows, u) for u in sorted(units)}
        state = {}
        for u, cap in limits.items():
            pair = usage[u]
            state[u] = ("unknown" if errors or pair is None else
                        "over" if pair[0] > cap else "uncertain" if pair[1] > cap else "within")
        result.append(dict(zip(KEY, k), limits=limits, usage=usage, status=state,
                           estimate=budgets.get(k, {}).get("estimate", {})))
        overall[k[0], k[2], k[3]].extend(dict(r, run=(k[1], r["run"])) for r in rows)
    by_task = []
    for (task, client, scope), rows in overall.items():
        units = sorted({u for r in rows for u in r["usage"]})
        by_task.append(dict(task=task, client=client, scope=scope,
                            usage={u: total(rows, u) for u in units}))
    return dict(contracts=result, activity=by_task, unknown=errors)


def preflight(text, request, *, workflow=False):
    """Return reason for stopping, or None. Never grant permissions from the file."""
    budgets, groups, errors = ledger(text)
    k = group(request)
    b = budgets.get(k)
    if (not b or errors or type(k[1]) is not int or type(request.get("v", 1)) is not int or request.get("v", 1) != 1 or
            k[1] != max(v[1] or 0 for v in groups if v[0] == k[0])):
        return "unknown ledger or inactive contract"
    if not isinstance(b.get("approval"), str) or not b["approval"].strip():
        return "missing approval reference"
    if request.get("approval") != b["approval"]:
        return "approval does not match"
    # Reference must resolve outside the JSON block. Authentication stays with the operator.
    decisions = re.findall(r"(?ms)^## (?:Решения владельца|Decisions)[ \t]*\r?\n(.*?)(?=^#{1,2} |\Z)", prose(text))
    if len(decisions) != 1 or not re.fullmatch(r"[A-Za-z0-9._-]+", b["approval"]):
        return "missing dated owner decision"
    dates = re.findall(r"(?m)^- " + re.escape(b["approval"]) + r" (\S+) \S", decisions[0])
    if len(dates) != 1 or not re.fullmatch(r"\d{4}-\d\d-\d\d", dates[0]):
        return "missing dated owner decision"
    try:
        date.fromisoformat(dates[0])
    except ValueError:
        return "invalid decision date"
    limits = b["limits"]
    estimate = request.get("estimate", {})
    if "calls" not in limits or not isinstance(estimate, dict):
        return "missing calls or estimate"
    rows = groups[k]
    if any(total(rows, u) is None for u in limits):
        fallback = b.get("fallback")
        if not fallback:
            return "unknown usage without fallback"
        # A missing measurement cannot undo known spending. Only genuine gaps
        # may use the fallback. Conflicts between sources still need a review.
        known = {}
        for unit, cap in limits.items():
            if total(rows, unit) is not None:
                known[unit] = cap
                continue
            partial = total([r for r in rows if unit in r["usage"]], unit)
            extra = estimate.get(unit, 0)
            if partial is None or not number(extra):
                return "ambiguous " + unit
            if partial[1] + extra > cap:
                return "over " + unit
        limits = known
        for u, cap in fallback.items():
            limits[u] = min(cap, limits.get(u, cap))
    reserve = dict(b.get("reserve", {}))
    if reserve and any("phase" not in r and "calls" in r["usage"] for r in rows):
        return "missing run phase; reconcile review slots"
    spent = set()
    for r in rows:
        phase = r.get("phase")
        if reserve and phase in ("review", "retry") and "calls" in r["usage"]:
            if (not reserve.get(phase) or r["usage"]["calls"] != 1 or r["mode"] != "delta"
                    or (phase == "retry" and "review" not in spent)):
                return "inconsistent review history"
            reserve[phase] -= 1
            spent.add(phase)
    phase = request.get("phase", "work")
    if phase not in ("work", "review", "retry"):
        return "invalid phase"
    if phase == "retry" and "review" not in spent:
        return "review required before retry"
    if phase in ("review", "retry"):
        if not reserve.get(phase) or estimate.get("calls") != 1:
            return "review slot unavailable"
        reserve[phase] -= 1
    replay = any(k in request for k in ("resumeFromRunId", "positions", "firstUncached"))
    if workflow or replay or "maxAgents" in request or "usedCalls" in request:
        maximum, used = request.get("maxAgents"), request.get("usedCalls", 0)
        paid = total(rows, "calls")
        if (type(maximum) is not int or type(used) is not int or type(estimate.get("calls")) is not int
                or not paid or not 0 <= used <= paid[0] or not 0 < maximum - used <= estimate["calls"]):
            return "missing or inconsistent call limit"
    if replay:
        positions = request.get("positions")
        start = request.get("firstUncached", 1)
        if (type(positions) is not int or type(start) is not int or not 1 <= start <= positions or
                start - 1 > used or positions - start + 1 > maximum - used):
            return "insufficient replay estimate"
        if start > 1:
            run_id = request.get("resumeFromRunId")
            history = total([r for r in rows if r["run"] == run_id], "calls")
            if not isinstance(run_id, str) or not run_id.strip() or not history or history[0] < start - 1:
                return "cached prefix not supported by the run ledger"
    for unit, cap in limits.items():
        pair, n = total(rows, unit), estimate.get(unit)
        if pair is None or not number(n) or n <= 0:
            return "unknown " + unit
        extra = sum(reserve.values()) if unit == "calls" else 0
        if unit == "calls" and type(n) is not int:
            return "invalid calls"
        if pair[1] + n + extra > cap:
            return "over " + unit
    return None


def legacy(text):
    """Read a historic single 'runs' table without guessing units or versions."""
    columns = None
    sums, unknown = defaultdict(float), 0
    for line in text.splitlines():
        if not line.startswith("|"):
            columns = None
            continue
        fields = [c.strip() for c in line.strip("|").split("|")]
        if columns is None:
            columns = next((i for i, c in enumerate(fields) if c.lower() in ("токены", "tokens")), None)
            continue
        if (columns >= len(fields) or re.fullmatch(r":?-{3,}:?", fields[columns]) or
                any(re.fullmatch("итого|total|summary", f, re.I) for f in fields)):
            continue
        cell = fields[columns].replace(",", ".")
        parts = cell.split("/")
        units = ("output_tokens", "input_tokens", "cache_read_tokens")
        if len(parts) == 1 and re.search(r"\s(всего|total)$", cell, re.I):
            parts = [cell.rsplit(None, 1)[0]]
            units = ("total_tokens",)
        matches = [re.fullmatch(r"\s*(\d+(?:\.\d+)?)[Mm]\s*", s) for s in parts]
        if len(parts) != len(units) or not all(matches):
            unknown += 1
            continue
        for unit, m in zip(units, matches):
            sums[unit] += round(float(m[1]) * 1_000_000)
    return {"observed": dict(sums), "unknown": unknown}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("file", type=Path)
    p.add_argument("--legacy", action="store_true")
    p.add_argument("--request", type=parse_json, default=argparse.SUPPRESS)
    a = p.parse_args()
    try:
        data = a.file.read_text(encoding="utf-8")
        result = legacy(data) if a.legacy else report(data)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if hasattr(a, "request"):
            if not isinstance(a.request, dict):
                sys.exit("expected a request object")
            reason = preflight(data, a.request, workflow="budgetFile" in a.request)
            if reason:
                sys.exit(reason)
        if result["unknown"]:
            sys.exit(2)
    except (ValueError, TypeError, OSError, KeyError) as err:
        sys.exit(f"unknown: {err}")
