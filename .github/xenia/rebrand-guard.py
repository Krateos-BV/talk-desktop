#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 XeniaCloud
# SPDX-License-Identifier: MIT
"""Xenia Talk desktop rebrand guard (XEN-495, the talk-desktop half of XEN-476).

Fails when the tree carries upstream branding, ids or update sources back into
the Xenia Talk fork, which is what an upstream sync PR can do silently when a
conflict is resolved "take theirs" or when upstream adds a new file.

Most rules check the state of the tree, not the diff, so the same run is
meaningful on a sync PR, on any other PR and on a push to main. Everything the
guard knows about the fork is written down below as a rule; anything upstream
ships that the fork deliberately keeps sits in an explicit per-file baseline.
A new occurrence anywhere fails the run; raising a baseline is a reviewable
change to this file, never a silent pass.

One rule is about the diff: an upstream sync PR must not change the built-in
Talk pin (@nextcloud/talk in package.json). A pin change is a compatibility
question with the server's Talk version and goes in its own PR. That rule runs
only when the workflow passes --sync-base (head branch upstream-sync/*).

Usage:
    rebrand-guard.py                    check the working tree (tracked files only)
    rebrand-guard.py --sync-base REV    also check the built-in Talk pin against REV
    rebrand-guard.py --self-test        prove every rule fires on a planted regression

Standard library only, so it runs on any runner without a setup step.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from urllib.parse import urlparse

GUARD_FILES = {
    ".github/xenia/rebrand-guard.py",
    ".github/workflows/xenia-rebrand-guard.yml",
}

XENIA_HOST_SUFFIX = "xeniacloud.eu"

# Strict CalVer as the fork's releases use it: YY.M.D.N, no leading zeros.
# package.json must hold all four parts (the release tag is v + this value).
CALVER_RE = re.compile(r"^2[6-9]\.([1-9]|1[0-2])\.([1-9]|[12][0-9]|3[01])\.[0-9]+$")


# --------------------------------------------------------------------------
# Repository view. The self-test overlays mutated or extra files on top of the
# real tree, so every rule is exercised against realistic content.
# --------------------------------------------------------------------------
class Repo:
    def __init__(self, root: str, overlay: dict[str, str | None] | None = None):
        self.root = root
        self.overlay = overlay or {}
        out = subprocess.run(
            ["git", "-C", root, "ls-files", "-z"],
            check=True, capture_output=True,
        ).stdout.decode("utf-8", "surrogateescape")
        files = {p for p in out.split("\0") if p}
        for path, text in self.overlay.items():
            if text is None:
                files.discard(path)
            else:
                files.add(path)
        self._files = sorted(files)
        self._cache: dict[str, str | None] = {}

    def files(self) -> list[str]:
        return self._files

    def exists(self, path: str) -> bool:
        return path in self._files

    def read(self, path: str) -> str | None:
        """Text of a tracked file, or None if missing, binary or unreadable."""
        if path in self.overlay:
            return self.overlay[path]
        if path in self._cache:
            return self._cache[path]
        text = None
        full = os.path.join(self.root, path)
        try:
            if os.path.isfile(full) and not os.path.islink(full):
                with open(full, "rb") as fh:
                    data = fh.read()
                if b"\0" not in data[:8192]:
                    text = data.decode("utf-8", "replace")
        except OSError:
            text = None
        self._cache[path] = text
        return text

    def json(self, path: str):
        text = self.read(path)
        if text is None:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return None


@dataclass
class Finding:
    rule: str
    message: str
    path: str = ""
    line: int = 0


@dataclass
class Result:
    findings: list[Finding] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def fail(self, rule: str, message: str, path: str = "", line: int = 0) -> None:
        self.findings.append(Finding(rule, message, path, line))


def is_comment(line: str) -> bool:
    s = line.lstrip()
    return s.startswith(("#", "//", "/*", "*", "<!--"))


def host_of(url) -> str:
    if not isinstance(url, str):
        return ""
    return (urlparse(url).hostname or "").lower()


def is_xenia_url(url) -> bool:
    host = host_of(url)
    return host == XENIA_HOST_SUFFIX or host.endswith("." + XENIA_HOST_SUFFIX)


def is_krateos_repo(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"Krateos-BV/[A-Za-z0-9._-]+", value) is not None


# --------------------------------------------------------------------------
# Rule: .overrides/build.config.json is what makes the build "branded" at all
# (build/resolveBuildConfig.js). Without it every id, name and update source
# falls back to upstream's build/build.config.json.
# --------------------------------------------------------------------------
OVERRIDES = ".overrides/build.config.json"

OVERRIDE_RULES = {
    # key: (predicate, what it must be)
    "applicationName": (lambda v: v == "Xenia Talk", '"Xenia Talk"'),
    "domain": (is_xenia_url, "a xeniacloud.eu URL"),
    "enforceDomain": (lambda v: v is True, "true (the login only offers the Xenia server)"),
    # Exact values, not just the eu.xeniacloud prefix: winAppId seeds the MSI
    # upgrade code (resolveBuildConfig.js), so any change, even inside
    # eu.xeniacloud, breaks in-place upgrades of installed clients. The other
    # two are the macOS bundle id and the Flatpak/desktop-file id.
    "appleAppBundleId": (lambda v: v == "eu.xeniacloud.talk.mac", '"eu.xeniacloud.talk.mac"'),
    "linuxAppId": (lambda v: v == "eu.xeniacloud.talk", '"eu.xeniacloud.talk"'),
    "winAppId": (lambda v: v == "eu.xeniacloud.talk", '"eu.xeniacloud.talk" (MSI upgrade code)'),
    "updateRepository": (is_krateos_repo, "a Krateos-BV/* repository"),
    "helpUrl": (is_xenia_url, "a xeniacloud.eu URL"),
    "privacyUrl": (is_xenia_url, "a xeniacloud.eu URL"),
}


def check_overrides(repo: Repo, res: Result) -> None:
    rule = "branding-overrides"
    if not repo.exists(OVERRIDES):
        res.fail(rule, f"{OVERRIDES} is missing, so the build falls back to upstream's "
                       "Nextcloud Talk name, ids and update source", OVERRIDES)
        return
    cfg = repo.json(OVERRIDES)
    if not isinstance(cfg, dict):
        res.fail(rule, f"{OVERRIDES} is not a JSON object", OVERRIDES)
        return
    for key, (pred, want) in OVERRIDE_RULES.items():
        if key not in cfg or cfg[key] is None:
            res.fail(rule, f"{key} is not set (a null or missing key falls back to upstream), "
                           f"must be {want}", OVERRIDES)
        elif not pred(cfg[key]):
            res.fail(rule, f"{key} is {json.dumps(cfg[key])}, must be {want}", OVERRIDES)


# --------------------------------------------------------------------------
# Rule: package.json identity. productName and desktopName reach the OS
# (app name, Linux desktop-file id); repository and bugs reach the About and
# issue links.
# --------------------------------------------------------------------------
PACKAGE = "package.json"
PACKAGE_LOCK = "package-lock.json"


def url_of(value) -> str:
    if isinstance(value, dict):
        value = value.get("url")
    return value if isinstance(value, str) else ""


PACKAGE_RULES = {
    "productName": (lambda p: p.get("productName") == "Xenia Talk", '"Xenia Talk"'),
    "desktopName": (lambda p: isinstance(p.get("desktopName"), str)
                    and p["desktopName"].startswith("eu.xeniacloud."), "an eu.xeniacloud.* id"),
    "repository": (lambda p: "github.com/Krateos-BV/" in url_of(p.get("repository")),
                   "a github.com/Krateos-BV/* URL"),
    "bugs": (lambda p: "github.com/Krateos-BV/" in url_of(p.get("bugs")),
             "a github.com/Krateos-BV/* URL"),
}


def check_package(repo: Repo, res: Result) -> None:
    rule = "package-identity"
    pkg = repo.json(PACKAGE)
    if not isinstance(pkg, dict):
        res.fail(rule, f"{PACKAGE} is missing or not valid JSON", PACKAGE)
        return
    for key, (pred, want) in PACKAGE_RULES.items():
        if not pred(pkg):
            res.fail(rule, f"{key} is {json.dumps(pkg.get(key))}, must be {want}", PACKAGE)


# --------------------------------------------------------------------------
# Rule: CalVer version scheme. The release workflow fires on any v* tag and
# then requires tag == "v" + package.json version, so the CalVer scheme lives
# in package.json (and the lock file that npm ci checks it against). An
# upstream sync that takes upstream's "2.x.y" would make every installed client
# see the next Xenia release as a downgrade, or the other way round.
# --------------------------------------------------------------------------
RELEASE_WF = ".github/workflows/xenia-release.yml"
RELEASE_TAG_CHECK = 'if [ "$tag" != "$pkg" ]; then'


def check_calver(repo: Repo, res: Result) -> None:
    rule = "calver"
    pkg = repo.json(PACKAGE) or {}
    version = pkg.get("version") if isinstance(pkg, dict) else None
    if not isinstance(version, str) or not CALVER_RE.match(version):
        res.fail(rule, f"{PACKAGE} version is {json.dumps(version)}, not CalVer YY.M.D.N", PACKAGE)
    lock = repo.json(PACKAGE_LOCK)
    if isinstance(lock, dict):
        root_pkg = (lock.get("packages") or {}).get("") or {}
        for where, value in (("version", lock.get("version")),
                             ('packages[""].version', root_pkg.get("version"))):
            if value != version:
                res.fail(rule, f"{PACKAGE_LOCK} {where} is {json.dumps(value)}, but "
                               f"{PACKAGE} says {json.dumps(version)}", PACKAGE_LOCK)
    else:
        res.fail(rule, f"{PACKAGE_LOCK} is missing or not valid JSON", PACKAGE_LOCK)
    text = repo.read(RELEASE_WF)
    if text is None:
        res.fail(rule, f"{RELEASE_WF} is missing", RELEASE_WF)
    elif RELEASE_TAG_CHECK not in text:
        res.fail(rule, "the release workflow no longer refuses a tag that differs from the "
                       "package.json version", RELEASE_WF)


# --------------------------------------------------------------------------
# Rule: the update checker asks the repository the build config names.
# --------------------------------------------------------------------------
UPDATE_SERVICE = "src/app/githubRelease.service.ts"
UPDATE_FETCH = "https://api.github.com/repos/${BUILD_CONFIG.updateRepository}/releases"


def check_update_source(repo: Repo, res: Result) -> None:
    text = repo.read(UPDATE_SERVICE)
    if text is None or UPDATE_FETCH not in text:
        res.fail("update-source", "the update check no longer fetches releases from "
                                  "BUILD_CONFIG.updateRepository", UPDATE_SERVICE)


# --------------------------------------------------------------------------
# Rule: the login window. The server field is read-only and pre-filled only
# while enforceDomain comes from the build config; upstream's try.nextcloud.com
# placeholder stays hidden behind it.
# --------------------------------------------------------------------------
LOGIN_VUE = "src/authentication/renderer/AuthenticationApp.vue"
LOGIN_MARKERS = [
    ("const enforceDomain = Boolean(BUILD_CONFIG.domain && BUILD_CONFIG.enforceDomain)",
     "derives enforceDomain from the build config"),
    (":readonly=\"enforceDomain\"", "makes the server address read-only when enforced"),
]


def check_login(repo: Repo, res: Result) -> None:
    text = repo.read(LOGIN_VUE) or ""
    for marker, what in LOGIN_MARKERS:
        if marker not in text:
            res.fail("login-server-lock", f"the login window no longer {what}", LOGIN_VUE)


# --------------------------------------------------------------------------
# Rule: counted upstream strings. Each pattern has a per-file baseline of
# occurrences the fork knowingly keeps. More than the baseline, or a file not
# in it, fails. Comment lines are skipped.
# --------------------------------------------------------------------------
@dataclass
class CountRule:
    name: str
    pattern: re.Pattern
    scope: list[str]           # fnmatch globs over tracked paths
    baseline: dict[str, int]   # path -> occurrences allowed
    why: str
    exclude: list[str] = field(default_factory=list)


APP_SOURCES = ["src/*", "build/*", "forge.config.js", "webpack.*.js", ".overrides/*",
               "resources/*.desktop", "resources/*.plist", "resources/*.xml", "package.json"]

COUNT_RULES = [
    CountRule(
        name="login-nextcloud-link",
        pattern=re.compile(r"nextcloud\.com", re.I),
        scope=["src/*", ".overrides/*"],
        baseline={
            # try.nextcloud.com placeholder, shown only when enforceDomain is
            # false (never in the Xenia build, see login-server-lock).
            LOGIN_VUE: 1,
        },
        why="The app must not offer nextcloud.com sign-up, self-host or server links.",
    ),
    CountRule(
        name="upstream-update-source",
        pattern=re.compile(r"nextcloud-releases/talk-desktop|updates\.nextcloud\.(org|com)", re.I),
        scope=APP_SOURCES,
        baseline={
            # Upstream's default build config; the overrides replace it.
            "build/build.config.json": 1,
        },
        why="Installed Xenia clients must only poll Krateos-BV releases for updates.",
    ),
    CountRule(
        name="upstream-app-id",
        pattern=re.compile(r"com\.nextcloud", re.I),
        scope=APP_SOURCES,
        baseline={
            # Fallback when no domain is configured; the overrides set one.
            "build/resolveBuildConfig.js": 1,
        },
        why="App, bundle and package ids must stay under eu.xeniacloud.",
    ),
]


def in_scope(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, g) for g in globs)


def check_counts(repo: Repo, res: Result) -> None:
    for rule in COUNT_RULES:
        counts: dict[str, list[int]] = {}
        for path in repo.files():
            if path in GUARD_FILES or not in_scope(path, rule.scope):
                continue
            if rule.exclude and in_scope(path, rule.exclude):
                continue
            text = repo.read(path)
            if text is None:
                continue
            for no, line in enumerate(text.splitlines(), 1):
                if is_comment(line):
                    continue
                n = len(rule.pattern.findall(line))
                if n:
                    counts.setdefault(path, []).extend([no] * n)
        for path, lines in sorted(counts.items()):
            allowed = rule.baseline.get(path, 0)
            if len(lines) > allowed:
                res.fail(rule.name,
                         f"{len(lines)} occurrence(s) of /{rule.pattern.pattern}/ where the "
                         f"baseline allows {allowed}. {rule.why}",
                         path, lines[allowed])
        for path, allowed in sorted(rule.baseline.items()):
            have = len(counts.get(path, []))
            if have < allowed:
                res.notes.append(f"{rule.name}: {path} has {have} of {allowed} baselined "
                                 f"occurrences; lower the baseline in rebrand-guard.py.")


# --------------------------------------------------------------------------
# Rule: dead runner label. A job on ubuntu-latest-low never gets a runner in
# this org and queues forever, hiding the run's real conclusion. It is only
# harmless when the job itself is guarded to upstream's repository, or the
# whole workflow is disabled in this repo.
# --------------------------------------------------------------------------
DEAD_LABEL = "ubuntu-latest-low"
DISABLED_WORKFLOWS = {
    # State "disabled_manually" in Krateos-BV/talk-desktop (Actions API, 9 Dec 2026).
    ".github/workflows/block-unconventional-commits.yml",
    ".github/workflows/dependabot-approve-merge.yml",
    ".github/workflows/fixup.yml",
    ".github/workflows/lint-eslint.yml",
    ".github/workflows/lint-typescript.yml",
    ".github/workflows/reuse.yml",
    ".github/workflows/update-built-in-talk.yml",
}

# One upstream-only term. Only a positive (==) guard makes the job unreachable
# here; "!=" mentions the same names but runs the job in every fork.
UPSTREAM_TERM_RE = re.compile(
    r"""github\.repository\s*==\s*['"]nextcloud/[A-Za-z0-9._-]+['"]"""
    r"""|github\.repository_owner\s*==\s*['"]nextcloud['"]"""
)


def is_upstream_only(condition: str) -> bool:
    """True only if the job-level if: can never be true outside nextcloud/*.

    The whole expression must be a conjunction (&&) with at least one plain
    upstream-only term. Any || or ! (other than !=) could make it true here,
    for example "github.repository == 'nextcloud/x' || github.event_name ==
    'pull_request'" or "!(github.repository == 'nextcloud/x')" (XEN-494).
    """
    c = condition.strip()
    if len(c) >= 2 and c[0] == c[-1] and c[0] in "'\"" and "${{" in c:
        c = c[1:-1].strip()
    m = re.fullmatch(r"\$\{\{(.*)\}\}", c, re.S)
    if m:
        c = m.group(1).strip()
    if "||" in c or re.search(r"!(?!=)", c):
        return False
    for term in c.split("&&"):
        term = term.strip()
        while term.startswith("(") and term.endswith(")"):
            term = term[1:-1].strip()
        if UPSTREAM_TERM_RE.fullmatch(term):
            return True
    return False


def job_blocks(lines: list[str]) -> list[tuple[int, int]]:
    """(start, end) line indexes of each job under the top-level jobs: key."""
    try:
        jobs_at = next(i for i, l in enumerate(lines) if re.match(r"^jobs:\s*(#.*)?$", l))
    except StopIteration:
        return []
    indent = None
    starts: list[int] = []
    end_of_jobs = len(lines)
    for i in range(jobs_at + 1, len(lines)):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cur = len(line) - len(line.lstrip())
        if cur == 0:
            end_of_jobs = i
            break
        if indent is None:
            indent = cur
        if cur == indent and re.match(r"^\s*[A-Za-z0-9_-]+:\s*(#.*)?$", line):
            starts.append(i)
    return [(s, starts[k + 1] if k + 1 < len(starts) else end_of_jobs)
            for k, s in enumerate(starts)]


def job_condition(lines: list[str], start: int, end: int) -> str | None:
    """The job-level if: of a job block (a step-level if: does not stop the job queueing)."""
    prop_indent = None
    for line in lines[start + 1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cur = len(line) - len(line.lstrip())
        if prop_indent is None:
            prop_indent = cur
        if cur != prop_indent:
            continue
        m = re.match(r"^\s*if:\s*(.*?)\s*$", line)
        if m:
            value = m.group(1)
            # Block scalars (if: | or if: >) are not parsed: treated as unguarded.
            return None if value[:1] in ("|", ">") else re.sub(r"\s+#.*$", "", value)
    return None


def check_runner_label(repo: Repo, res: Result) -> None:
    rule = "dead-runner-label"
    for path in repo.files():
        if not fnmatch.fnmatchcase(path, ".github/workflows/*.y*ml") or path in GUARD_FILES:
            continue
        if path in DISABLED_WORKFLOWS:
            continue
        text = repo.read(path)
        if text is None or DEAD_LABEL not in text:
            continue
        lines = text.splitlines()
        blocks = job_blocks(lines)
        for i, line in enumerate(lines):
            if DEAD_LABEL not in line or line.lstrip().startswith("#"):
                continue
            block = next(((s, e) for s, e in blocks if s <= i < e), None)
            cond = job_condition(lines, *block) if block else None
            if not (cond and is_upstream_only(cond)):
                res.fail(rule, f"job uses runner label {DEAD_LABEL}, which never gets a runner "
                               "here, and its job-level if: does not keep it to upstream. Use "
                               "ubuntu-latest, guard the job with only "
                               "github.repository == 'nextcloud/talk-desktop' (&& is fine, "
                               "|| and ! are not), or disable the workflow and list it in "
                               "DISABLED_WORKFLOWS", path, i + 1)


# --------------------------------------------------------------------------
# Rule (sync PRs only): the built-in Talk pin. Which Talk version the desktop
# app bundles must match what the Xenia server runs; that is tested on its own
# and changed in its own PR, never carried in by an upstream sync.
# --------------------------------------------------------------------------
TALK_DEP = "@nextcloud/talk"
TALK_LOCK_KEY = "node_modules/@nextcloud/talk"


def talk_pin(pkg, lock) -> tuple:
    spec = ((pkg or {}).get("dependencies") or {}).get(TALK_DEP) if isinstance(pkg, dict) else None
    entry = ((lock or {}).get("packages") or {}).get(TALK_LOCK_KEY) if isinstance(lock, dict) else None
    entry = entry or {}
    return spec, entry.get("version"), entry.get("resolved")


def git_show_json(root: str, rev: str, path: str):
    out = subprocess.run(["git", "-C", root, "show", f"{rev}:{path}"],
                         capture_output=True)
    if out.returncode != 0:
        raise RuntimeError(f"cannot read {path} at {rev}: "
                           f"{out.stderr.decode(errors='replace').strip()}")
    return json.loads(out.stdout.decode("utf-8"))


def check_talk_pin(repo: Repo, res: Result, base_pkg, base_lock) -> None:
    rule = "talk-pin-in-sync"
    before = talk_pin(base_pkg, base_lock)
    after = talk_pin(repo.json(PACKAGE), repo.json(PACKAGE_LOCK))
    names = (f"{PACKAGE} dependencies[\"{TALK_DEP}\"]",
             f"{PACKAGE_LOCK} \"{TALK_LOCK_KEY}\" version",
             f"{PACKAGE_LOCK} \"{TALK_LOCK_KEY}\" resolved")
    for name, old, new, path in zip(names, before, after, (PACKAGE, PACKAGE_LOCK, PACKAGE_LOCK)):
        if old != new:
            res.fail(rule, f"this upstream sync changes {name} from {json.dumps(old)} to "
                           f"{json.dumps(new)}. Keep the base's built-in Talk pin here and change "
                           "it in its own PR after testing it against the server's Talk", path)


TREE_CHECKS = [check_overrides, check_package, check_calver, check_update_source,
               check_login, check_counts, check_runner_label]


def run(repo: Repo, sync_base: tuple | None = None) -> Result:
    res = Result()
    for check in TREE_CHECKS:
        check(repo, res)
    if sync_base is not None:
        check_talk_pin(repo, res, *sync_base)
    return res


# --------------------------------------------------------------------------
# Self-test: plant one regression at a time on top of the real tree and
# require the named rule to fire. A guard that cannot fail is worse than no
# guard (XNT-197), so the check job runs this first.
# --------------------------------------------------------------------------
def sub(repo: Repo, path: str, old: str, new: str) -> dict[str, str]:
    text = repo.read(path)
    if text is None or old not in text:
        raise RuntimeError(f"self-test fixture is stale: '{old}' not found in {path}")
    return {path: text.replace(old, new, 1)}


def append(repo: Repo, path: str, extra: str) -> dict[str, str]:
    text = repo.read(path)
    if text is None:
        raise RuntimeError(f"self-test fixture is stale: {path} not found")
    return {path: text + extra}


def json_set(repo: Repo, path: str, mutate) -> dict[str, str]:
    data = repo.json(path)
    if not isinstance(data, dict):
        raise RuntimeError(f"self-test fixture is stale: {path} is not a JSON object")
    mutate(data)
    return {path: json.dumps(data, indent=2) + "\n"}


def set_key(key, value):
    def mutate(d):
        d[key] = value
    return mutate


def del_key(key):
    def mutate(d):
        d.pop(key, None)
    return mutate


def set_talk_dep(value):
    def mutate(d):
        d.setdefault("dependencies", {})[TALK_DEP] = value
    return mutate


def set_lock_talk(field_name, value):
    def mutate(d):
        d.setdefault("packages", {}).setdefault(TALK_LOCK_KEY, {})[field_name] = value
    return mutate


def workflow(name: str, condition: str | None, step_condition: str | None = None) -> str:
    job_if = f"    if: {condition}\n" if condition else ""
    step_if = f"        if: {step_condition}\n" if step_condition else ""
    return (f"name: {name}\non: pull_request\njobs:\n  lint:\n{job_if}"
            f"    runs-on: ubuntu-latest-low\n    steps:\n      - run: true\n{step_if}")


GUARDED_WORKFLOWS = {
    "plain ==": "github.repository == 'nextcloud/talk-desktop'",
    "inside ${{ }}": "${{ github.repository == 'nextcloud/talk-desktop' }}",
    "owner ==": "github.repository_owner == 'nextcloud'",
    "== && other": "github.repository == 'nextcloud/talk-desktop' && github.event.pull_request.draft == false",
    "other != && ==": "github.event_name != 'schedule' && github.repository_owner == 'nextcloud'",
}

UNGUARDED_WORKFLOW_CASES = [
    ("no if:", None, None),
    ("negated guard (!=)", "github.repository != 'nextcloud/talk-desktop'", None),
    ("owner negated (!=)", "github.repository_owner != 'nextcloud'", None),
    ("guard || other (XEN-494)",
     "github.repository == 'nextcloud/talk-desktop' || github.event_name == 'pull_request'", None),
    ("!(guard) (XEN-494)", "${{ !(github.repository == 'nextcloud/talk-desktop') }}", None),
    ("guard only on a step", None, "github.repository == 'nextcloud/talk-desktop'"),
    ("this fork's own name", "github.repository == 'Krateos-BV/talk-desktop'", None),
]


def self_test(root: str) -> int:
    base = Repo(root)
    lock_entry = ((base.json(PACKAGE_LOCK) or {}).get("packages") or {}).get(TALK_LOCK_KEY) or {}
    cases = [
        # branding-overrides
        ("overrides file removed", "branding-overrides", lambda: {OVERRIDES: None}),
        ("app name back to Nextcloud Talk", "branding-overrides",
         lambda: json_set(base, OVERRIDES, set_key("applicationName", "Nextcloud Talk"))),
        ("macOS bundle id back to com.nextcloud", "branding-overrides",
         lambda: json_set(base, OVERRIDES, set_key("appleAppBundleId", "com.nextcloud.talk.mac"))),
        ("Linux app id dropped (falls back to upstream)", "branding-overrides",
         lambda: json_set(base, OVERRIDES, del_key("linuxAppId"))),
        ("Windows app id changed (MSI upgrade code)", "branding-overrides",
         lambda: json_set(base, OVERRIDES, set_key("winAppId", "eu.xeniacloud.talk.desktop"))),
        ("update repository back to nextcloud-releases", "branding-overrides",
         lambda: json_set(base, OVERRIDES, set_key("updateRepository", "nextcloud-releases/talk-desktop"))),
        ("server domain no longer enforced", "branding-overrides",
         lambda: json_set(base, OVERRIDES, set_key("enforceDomain", False))),
        ("server domain back to nextcloud.com", "branding-overrides",
         lambda: json_set(base, OVERRIDES, set_key("domain", "https://try.nextcloud.com"))),
        ("help URL back to nextcloud.com", "branding-overrides",
         lambda: json_set(base, OVERRIDES, set_key("helpUrl", "https://nextcloud.com/talk/"))),
        # package-identity
        ("productName back to Nextcloud Talk", "package-identity",
         lambda: json_set(base, PACKAGE, set_key("productName", "Nextcloud Talk"))),
        ("desktopName back to com.nextcloud", "package-identity",
         lambda: json_set(base, PACKAGE, set_key("desktopName", "com.nextcloud.talk.desktop"))),
        ("repository back to nextcloud/talk-desktop", "package-identity",
         lambda: json_set(base, PACKAGE, set_key("repository", {
             "type": "git", "url": "https://github.com/nextcloud/talk-desktop"}))),
        # calver
        ("package.json version back to upstream 2.x", "calver",
         lambda: json_set(base, PACKAGE, set_key("version", "2.3.5"))),
        ("package.json version without build number", "calver",
         lambda: json_set(base, PACKAGE, set_key("version", "26.12.9"))),
        ("lock file version out of step", "calver",
         lambda: json_set(base, PACKAGE_LOCK, set_key("version", "2.3.5"))),
        ("release tag check removed", "calver",
         lambda: sub(base, RELEASE_WF, RELEASE_TAG_CHECK, 'if false; then')),
        # update-source
        ("update check hard-coded to upstream", "update-source",
         lambda: sub(base, UPDATE_SERVICE, UPDATE_FETCH,
                     "https://api.github.com/repos/nextcloud-releases/talk-desktop/releases")),
        ("upstream release repo in source", "upstream-update-source",
         lambda: append(base, "src/main.js",
                        "\nconst UPSTREAM = 'https://github.com/nextcloud-releases/talk-desktop'\n")),
        # login
        ("login server field editable again", "login-server-lock",
         lambda: sub(base, LOGIN_VUE, ':readonly="enforceDomain"', ':readonly="false"')),
        ("enforceDomain hard-coded off", "login-server-lock",
         lambda: sub(base, LOGIN_VUE, LOGIN_MARKERS[0][0], "const enforceDomain = false")),
        ("sign-up link added to the login window", "login-nextcloud-link",
         lambda: append(base, LOGIN_VUE,
                        '\n<a href="https://nextcloud.com/sign-up/">Sign up</a>\n')),
        ("self-host link added to the welcome window", "login-nextcloud-link",
         lambda: {"src/welcome/SelfHost.vue":
                  '<template><a href="https://nextcloud.com/install/">Self-host</a></template>\n'}),
        # ids in code
        ("com.nextcloud id hard-coded in source", "upstream-app-id",
         lambda: append(base, "src/main.js", "\napp.setAppUserModelId('com.nextcloud.talk')\n")),
        ("com.nextcloud id in forge config", "upstream-app-id",
         lambda: append(base, "forge.config.js", "\nconst LEGACY_ID = 'com.nextcloud.talk.mac'\n")),
    ]
    for label, cond, step_cond in UNGUARDED_WORKFLOW_CASES:
        wf = workflow("selftest-plant", cond, step_cond)
        cases.append((f"ubuntu-latest-low job, {label}", "dead-runner-label",
                      lambda wf=wf: {".github/workflows/xenia-selftest-plant.yml": wf}))

    failures = 0
    total = 0

    def key(f: Finding) -> tuple:
        return (f.rule, f.path, f.message)

    clean = run(base)
    clean_keys = {key(f) for f in clean.findings}
    clean_rules = {f.rule for f in clean.findings}
    if clean.findings:
        print(f"note: this tree already has {len(clean.findings)} finding(s) "
              f"({', '.join(sorted(clean_rules))}); the check step reports them.")
    else:
        print("ok   tree as checked out has no findings")

    # Negative cases: an upstream-only job on ubuntu-latest-low must pass.
    for label, cond in GUARDED_WORKFLOWS.items():
        total += 1
        got = run(Repo(root, {".github/workflows/upstream-guarded.yml": workflow("g", cond)}))
        if any(f.path.endswith("upstream-guarded.yml") for f in got.findings):
            print(f"FAIL upstream-only job ({label}) was flagged for ubuntu-latest-low")
            failures += 1
        else:
            print(f"ok   upstream-only job ({label}) passes")

    # Tree cases: the self-test proves the rules fire; whether this tree is
    # clean is the check step's job, so only findings the plant adds count.
    for label, want_rule, make in cases:
        total += 1
        try:
            overlay = make()
        except RuntimeError as exc:
            if want_rule in clean_rules:
                print(f"ok   {label}: already flagged in this tree")
                continue
            print(f"FAIL {label}: {exc}")
            failures += 1
            continue
        got = run(Repo(root, overlay))
        added = sorted({f.rule for f in got.findings if key(f) not in clean_keys})
        if want_rule in added:
            print(f"ok   {label} -> {', '.join(added)}")
        elif want_rule in clean_rules and any(f.rule == want_rule for f in got.findings):
            # This tree already carries the same regression, flagged by the
            # same rule; the plant cannot add a new finding on top of it.
            print(f"ok   {label}: already flagged in this tree")
        else:
            print(f"FAIL {label}: expected rule '{want_rule}' to fire, new findings: "
                  f"{added or 'none'}")
            failures += 1

    # Sync-PR cases: the base is this tree itself, so an unchanged pin passes
    # and each planted pin change must fire.
    sync_base = (base.json(PACKAGE), base.json(PACKAGE_LOCK))
    total += 1
    if any(f.rule == "talk-pin-in-sync" for f in run(base, sync_base).findings):
        print("FAIL sync PR with the base's own Talk pin was flagged")
        failures += 1
    else:
        print("ok   sync PR keeping the Talk pin passes")
    pin_cases = [
        ("sync PR bumps the @nextcloud/talk spec", lambda: json_set(
            base, PACKAGE, set_talk_dep("github:nextcloud-releases/spreed#v99.0.0"))),
        ("sync PR changes the locked Talk version", lambda: json_set(
            base, PACKAGE_LOCK, set_lock_talk("version", "99.0.0"))),
        ("sync PR changes the locked Talk commit", lambda: json_set(
            base, PACKAGE_LOCK, set_lock_talk("resolved", (lock_entry.get("resolved") or "x") + "0"))),
    ]
    for label, make in pin_cases:
        total += 1
        got = run(Repo(root, make()), sync_base)
        if any(f.rule == "talk-pin-in-sync" for f in got.findings):
            print(f"ok   {label} -> talk-pin-in-sync")
        else:
            print(f"FAIL {label}: expected rule 'talk-pin-in-sync' to fire")
            failures += 1

    print(f"\nSelf-test: {total - failures}/{total} passed.")
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    root = subprocess.run(["git", "rev-parse", "--show-toplevel"], check=True,
                          capture_output=True, text=True).stdout.strip()
    if "--self-test" in argv:
        return self_test(root)
    sync_base = None
    if "--sync-base" in argv:
        i = argv.index("--sync-base")
        if i + 1 >= len(argv):
            print("--sync-base needs a revision", file=sys.stderr)
            return 2
        rev = argv[i + 1]
        sync_base = (git_show_json(root, rev, PACKAGE), git_show_json(root, rev, PACKAGE_LOCK))
        print(f"Upstream sync PR: checking the built-in Talk pin against {rev}.")
    res = run(Repo(root), sync_base)
    checks = len(TREE_CHECKS) + (1 if sync_base is not None else 0)
    gha = os.environ.get("GITHUB_ACTIONS") == "true"
    for note in res.notes:
        print(f"::notice::{note}" if gha else f"note: {note}")
    if not res.findings:
        print(f"Rebrand guard: clean ({checks} checks, {len(COUNT_RULES)} counted patterns).")
        return 0
    for f in res.findings:
        loc = f"{f.path}:{f.line}" if f.line else f.path
        print(f"[{f.rule}] {loc}: {f.message}")
        if gha:
            where = (f"file={f.path}" + (f",line={f.line}" if f.line else "")) if f.path else ""
            print(f"::error {where}::[{f.rule}] {f.message}")
    print(f"\nRebrand guard: {len(res.findings)} regression(s). Fix them on this branch "
          "before merging (XEN-495).")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
