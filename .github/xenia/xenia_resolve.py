#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 XeniaCloud
# SPDX-License-Identifier: MIT
"""Rule-based conflict resolver for the upstream sync (XEN-496).

Run inside a merge that stopped with conflicts (``git merge --no-commit``).
Every unmerged path that a rule in the rules file matches is resolved and
staged; every other unmerged path is left exactly as git left it, markers and
all, for a human. Nothing is guessed: a rule that cannot be applied to a path
(a binary file for ``ours-hunks``, a package.json key both sides changed that
no rule decides, a lockfile whose manifest is still conflicted) leaves that
path to a human too.

Ported from files-desktop (XEN-475) with two talk-desktop strategies added:
``package-json`` (a key-level three-way merge of package.json) and
``npm-lockfile`` (package-lock.json regenerated from the settled package.json).

Exit status: 0 when no unmerged path is left, 3 when some are, 2 on a usage
or rules-file error. A markdown report of what was done is written to
``--report`` when given, and always printed.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile

STRATEGIES = ("ours", "theirs", "ours-hunks", "package-json", "npm-lockfile")
EXIT_ALL_RESOLVED = 0
EXIT_USAGE = 2
EXIT_LEFT_FOR_HUMAN = 3
GITLINK_MODE = "160000"
DEFAULT_LOCK_COMMAND = ["npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"]


class RulesError(Exception):
    pass


class Unresolvable(Exception):
    pass


MISSING = object()


def glob_to_regex(pattern):
    """Translate a path glob: ** spans segments, * and ? stay within one."""
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _string_list(value):
    return isinstance(value, list) and value and all(isinstance(v, str) and v for v in value)


def load_rules(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise RulesError(f"cannot read rules file {path}: {exc}") from exc
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, list) or not rules:
        raise RulesError(f"{path}: 'rules' must be a non-empty list")
    compiled = []
    for n, rule in enumerate(rules, 1):
        if not isinstance(rule, dict):
            raise RulesError(f"{path}: rule {n} is not an object")
        take = rule.get("take")
        paths = rule.get("paths")
        if take not in STRATEGIES:
            raise RulesError(f"{path}: rule {n} has take={take!r}; expected one of {', '.join(STRATEGIES)}")
        if not _string_list(paths):
            raise RulesError(f"{path}: rule {n} needs a non-empty 'paths' list of strings")
        entry = {
            "paths": paths,
            "regexes": [glob_to_regex(p) for p in paths],
            "take": take,
            "why": rule.get("why", ""),
        }
        if take == "package-json":
            keep = rule.get("keep_ours", [])
            if not isinstance(keep, list) or not all(_string_list(k) for k in keep):
                raise RulesError(f"{path}: rule {n} 'keep_ours' must be a list of key paths (lists of strings)")
            sections = rule.get("upstream_wins", [])
            if not isinstance(sections, list) or not all(isinstance(s, str) and s for s in sections):
                raise RulesError(f"{path}: rule {n} 'upstream_wins' must be a list of top-level keys")
            entry["keep_ours"] = [tuple(k) for k in keep]
            entry["upstream_wins"] = set(sections)
        if take == "npm-lockfile":
            command = rule.get("command", DEFAULT_LOCK_COMMAND)
            if not _string_list(command):
                raise RulesError(f"{path}: rule {n} 'command' must be a non-empty list of strings")
            entry["command"] = command
        compiled.append(entry)
    return compiled


def match_rule(rules, path):
    for rule in rules:
        for pattern, regex in zip(rule["paths"], rule["regexes"]):
            if regex.match(path):
                return rule, pattern
    return None, None


def git(*args, input_bytes=None, check=True):
    proc = subprocess.run(["git", *args], input=input_bytes, capture_output=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.decode(errors='replace').strip()}")
    return proc


def unmerged_entries():
    """Map each unmerged path to {stage: (mode, sha)}."""
    out = git("ls-files", "-u", "-z").stdout.decode("utf-8", errors="surrogateescape")
    entries = {}
    for record in out.split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode, sha, stage = meta.split()
        entries.setdefault(path, {})[int(stage)] = (mode, sha)
    return entries


def take_side(path, stages, stage):
    """Resolve to one side's whole file; a side that deleted the path deletes it."""
    if stage in stages:
        git("checkout", "--theirs" if stage == 3 else "--ours", "--", path)
        git("add", "--", path)
        return "kept" if stage == 2 else "took upstream's"
    git("rm", "-q", "--cached", "--", path)
    if os.path.lexists(path):
        os.remove(path)
    return "deleted, as " + ("this fork" if stage == 2 else "upstream") + " did"


def blob(sha):
    return git("cat-file", "blob", sha).stdout


def regular_text_sides(stages):
    """Reason the three stages are unusable for a text merge, or None."""
    if 2 not in stages or 3 not in stages:
        return "one side deleted the file; this rule needs both sides"
    if stages[2][0] != stages[3][0]:
        return f"file mode differs ({stages[2][0]} vs {stages[3][0]})"
    if stages[2][0] not in ("100644", "100755"):
        return f"not a regular file (mode {stages[2][0]})"
    return None


def write_staged(path, content, mode):
    with open(path, "wb") as fh:
        fh.write(content)
    os.chmod(path, 0o755 if mode == "100755" else 0o644)
    git("add", "--", path)


def take_ours_hunks(path, stages):
    """git merge-file --ours on the three stages. Returns None if not applicable."""
    reason = regular_text_sides(stages)
    if reason:
        return None, reason
    ours = blob(stages[2][1])
    theirs = blob(stages[3][1])
    base = blob(stages[1][1]) if 1 in stages else b""
    if b"\0" in ours or b"\0" in theirs or b"\0" in base:
        return None, "binary file; ours-hunks is for text"
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for name, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            p = os.path.join(tmp, name)
            with open(p, "wb") as fh:
                fh.write(content)
            files.append(p)
        merged = git("merge-file", "-p", "--ours", *files, check=False)
        if merged.returncode < 0 or merged.returncode > 127:
            return None, f"git merge-file failed: {merged.stderr.decode(errors='replace').strip()}"
    write_staged(path, merged.stdout, stages[2][0])
    return "merged; conflicting hunks kept this fork's side", None


# --- package-json -----------------------------------------------------------

def _no_duplicate_keys(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key {key!r}")
        seen[key] = value
    return seen


def parse_json_object(raw, side):
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError) as exc:
        raise Unresolvable(f"{side} side is not valid JSON ({exc})") from exc
    if not isinstance(value, dict):
        raise Unresolvable(f"{side} side is not a JSON object")
    return value


def json_layout(raw):
    """The indent and trailing newline that reproduce ``raw`` exactly, or None."""
    text = raw.decode("utf-8")
    match = re.search(r"\n([ \t]+)\S", text)
    indent = match.group(1) if match else "  "
    for newline in ("\n", ""):
        rendered = dump_json(json.loads(text), indent, newline)
        if rendered == raw:
            return indent, newline
    return None


def dump_json(value, indent, newline):
    return (json.dumps(value, indent=indent, ensure_ascii=False) + newline).encode("utf-8")


def merged_key_order(ours, theirs, result_keys):
    """Upstream's key order; keys only this fork has go after their predecessor in ours."""
    order = [k for k in theirs if k in result_keys]
    previous = None
    for key in ours:
        if key in result_keys and key not in order:
            at = order.index(previous) + 1 if previous in order else 0
            order.insert(at, key)
        if key in order:
            previous = key
    order += [k for k in result_keys if k not in order]
    return order


class PackageJsonMerge:
    def __init__(self, keep_ours, upstream_wins):
        self.keep_ours = set(keep_ours)
        self.upstream_wins = upstream_wins
        self.kept = []
        self.took_theirs = []

    def pinned_below(self, path):
        return any(len(k) > len(path) and k[:len(path)] == path for k in self.keep_ours)

    def merge(self, base, ours, theirs, path=()):
        if path in self.keep_ours:
            if ours != theirs:
                self.kept.append(path)
            return ours
        if len(path) == 2 and path[0] in self.upstream_wins:
            # An entry of a dependency section: upstream's version, whatever this
            # fork had. An entry only this fork added stays; one upstream removed goes.
            if theirs is MISSING and base is MISSING:
                return ours
            if ours != theirs and ours is not MISSING and ours != base:
                self.took_theirs.append(path)
            return theirs
        dicts = isinstance(ours, dict) and isinstance(theirs, dict) and (base is MISSING or isinstance(base, dict))
        section = len(path) == 1 and path[0] in self.upstream_wins
        if not (dicts and (section or self.pinned_below(path))):
            if ours == theirs:
                return ours
            if ours == base:
                return theirs
            if theirs == base:
                return ours
        if dicts:
            base_d = base if isinstance(base, dict) else {}
            merged = {}
            for key in set(ours) | set(theirs) | set(base_d):
                value = self.merge(base_d.get(key, MISSING), ours.get(key, MISSING),
                                   theirs.get(key, MISSING), path + (key,))
                if value is not MISSING:
                    merged[key] = value
            return {k: merged[k] for k in merged_key_order(ours, theirs, merged)}
        raise Unresolvable("both sides changed " + "/".join(path or ("<root>",)) + " and no rule decides it")


def take_package_json(path, stages, rule):
    reason = regular_text_sides(stages)
    if reason:
        return None, reason
    ours_raw, theirs_raw = blob(stages[2][1]), blob(stages[3][1])
    base_raw = blob(stages[1][1]) if 1 in stages else b"{}"
    try:
        ours = parse_json_object(ours_raw, "this fork's")
        theirs = parse_json_object(theirs_raw, "upstream's")
        base = parse_json_object(base_raw, "the merge base's")
        layout = json_layout(ours_raw)
        if layout is None:
            raise Unresolvable("this fork's file is not in the layout the resolver writes, so rewriting it would reformat it")
        merger = PackageJsonMerge(rule["keep_ours"], rule["upstream_wins"])
        merged = merger.merge(base, ours, theirs)
    except Unresolvable as exc:
        return None, str(exc)
    write_staged(path, dump_json(merged, *layout), stages[2][0])
    notes = []
    if merger.kept:
        notes.append("kept this fork's " + ", ".join(sorted("/".join(p) for p in merger.kept)))
    if merger.took_theirs:
        notes.append("took upstream's " + ", ".join(sorted("/".join(p) for p in merger.took_theirs)))
    return "key-level merge" + ("; " + "; ".join(notes) if notes else ""), None


# --- npm-lockfile -----------------------------------------------------------

def sha256_file(path):
    if not os.path.exists(path):
        return None
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


DEPENDENCY_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")


def forget_changed_specs(lock_raw, manifest):
    """Drop the lock entries of direct dependencies whose spec the merged manifest changed.

    npm keeps a locked git dependency even when package.json now names another
    ref (it kept spreed v25.0.8 for a v25.0.6 pin in the XEN-496 replay), so
    every direct dependency whose spec differs from the lockfile's record is
    forgotten and npm resolves it afresh. Returns (bytes, names) or None.
    """
    layout = json_layout(lock_raw)
    try:
        lock = json.loads(lock_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    packages = lock.get("packages") if isinstance(lock, dict) else None
    if layout is None or lock.get("lockfileVersion") not in (2, 3) or not isinstance(packages, dict) \
            or not isinstance(packages.get(""), dict):
        return None
    root = packages[""]
    dropped = []
    for section in DEPENDENCY_SECTIONS:
        wanted = manifest.get(section) or {}
        recorded = root.get(section) or {}
        for name, spec in wanted.items():
            if recorded.get(name) != spec and packages.pop("node_modules/" + name, None) is not None:
                dropped.append(name)
    return dump_json(lock, *layout), sorted(set(dropped))


def regenerate_lockfile(path, stages, rule, unmerged_now):
    """Start from upstream's lockfile and let npm bring it in line with the merged package.json."""
    manifest = os.path.join(os.path.dirname(path), "package.json")
    if manifest in unmerged_now:
        return None, f"{manifest} is still conflicted; the lockfile is regenerated only from a settled package.json"
    if not os.path.isfile(manifest):
        return None, f"no {manifest} to regenerate from"
    start = stages.get(3) or stages.get(2)
    if start[0] not in ("100644", "100755"):
        return None, f"not a regular file (mode {start[0]})"
    start_raw = blob(start[1])
    try:
        with open(manifest, "rb") as fh:
            stale = forget_changed_specs(start_raw, json.loads(fh.read().decode("utf-8")))
    except (OSError, ValueError) as exc:
        return None, f"cannot read {manifest} or the starting lockfile: {exc}"
    if stale is None:
        return None, "the starting lockfile is not lockfileVersion 2 or 3 JSON in npm's layout"
    start_raw, dropped = stale
    with open(path, "wb") as fh:
        fh.write(start_raw)
    manifest_before = sha256_file(manifest)
    cwd = os.path.dirname(path) or "."
    try:
        proc = subprocess.run(rule["command"], cwd=cwd, capture_output=True, text=True, timeout=900)
        failure = None if proc.returncode == 0 else f"`{' '.join(rule['command'])}` exited {proc.returncode}: {proc.stderr.strip()[-400:]}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        failure = f"`{' '.join(rule['command'])}` could not run: {exc}"
    if failure is None and sha256_file(manifest) != manifest_before:
        failure = f"`{' '.join(rule['command'])}` changed {manifest}"
        git("checkout", "--", manifest)
    if failure is None:
        try:
            with open(path, "rb") as fh:
                json.loads(fh.read().decode("utf-8"))
        except (OSError, ValueError) as exc:
            failure = f"regenerated lockfile is not valid JSON ({exc})"
    if failure:
        git("checkout", "-m", "--", path)  # put the conflict markers back
        return None, failure
    git("add", "--", path)
    note = "; re-resolved " + ", ".join(dropped) if dropped else ""
    return "regenerated from upstream's lockfile and the merged package.json" + note, None


# --- driver -----------------------------------------------------------------

def resolve(rules):
    resolved, left, deferred = [], [], []
    for path, stages in sorted(unmerged_entries().items()):
        rule, pattern = match_rule(rules, path)
        if rule is None:
            left.append((path, "no rule matches"))
            continue
        if any(mode == GITLINK_MODE for mode, _ in stages.values()):
            left.append((path, f"submodule; rule '{pattern}' not applied"))
            continue
        take = rule["take"]
        if take == "npm-lockfile":
            deferred.append((path, stages, rule, pattern))  # after the manifests are settled
            continue
        if take == "ours":
            outcome, reason = take_side(path, stages, 2), None
        elif take == "theirs":
            outcome, reason = take_side(path, stages, 3), None
        elif take == "ours-hunks":
            outcome, reason = take_ours_hunks(path, stages)
        else:
            outcome, reason = take_package_json(path, stages, rule)
        if outcome is None:
            left.append((path, f"rule '{pattern}' ({take}) not applied: {reason}"))
            continue
        resolved.append((path, take, pattern, outcome))
    for path, stages, rule, pattern in deferred:
        outcome, reason = regenerate_lockfile(path, stages, rule, set(unmerged_entries()))
        if outcome is None:
            left.append((path, f"rule '{pattern}' (npm-lockfile) not applied: {reason}"))
            continue
        resolved.append((path, "npm-lockfile", pattern, outcome))
    return resolved, sorted(left)


def report_markdown(resolved, left, rules_path):
    lines = ["## Conflict resolver (XEN-496)", ""]
    lines.append(f"Rules: `{rules_path}`. {len(resolved)} conflicted file(s) resolved by rule, "
                 f"{len(left)} left for a human.")
    fence = "````"
    if resolved:
        lines += ["", "### Resolved by rule", "", fence + "text"]
        lines += [f"{path}  [{take}, rule {pattern}]  {outcome}" for path, take, pattern, outcome in resolved]
        lines.append(fence)
    if left:
        lines += ["", "### needs-human", "",
                  "These still carry conflict markers (or a delete/modify conflict). Resolve them on the sync branch.",
                  "", fence + "text"]
        lines += [f"{path}  ({reason})" for path, reason in left]
        lines.append(fence)
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rules", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "resolve-rules.json"))
    parser.add_argument("--report", help="also write the markdown report to this file")
    parser.add_argument("--check-rules", action="store_true", help="only validate the rules file")
    args = parser.parse_args(argv)
    try:
        rules = load_rules(args.rules)
    except RulesError as exc:
        print(f"xenia_resolve: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.check_rules:
        print(f"xenia_resolve: {len(rules)} rule(s) OK in {args.rules}")
        return EXIT_ALL_RESOLVED
    rules_path = os.path.abspath(args.rules)
    report_path = os.path.abspath(args.report) if args.report else None
    os.chdir(git("rev-parse", "--show-toplevel").stdout.decode().strip())
    resolved, left = resolve(rules)
    report = report_markdown(resolved, left, os.path.relpath(rules_path))
    print(report)
    if report_path:
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.write(report)
    return EXIT_LEFT_FOR_HUMAN if left else EXIT_ALL_RESOLVED


if __name__ == "__main__":
    sys.exit(main())
