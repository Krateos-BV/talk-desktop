#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 XeniaCloud
# SPDX-License-Identifier: MIT
"""Self-test for xenia_resolve.py (XEN-496).

Synthetic cases run in throwaway repositories. The replay case re-runs the real
v2.3.5 upstream sync merge (f3a2feab, XEN-397: the 18 Nov Talk conflicts, 5
files) and checks the rule-covered files against what the human committed:
README.md and package.json byte-identical, package-lock.json regenerated with
the built-in Talk pin kept at the human's commit and every direct dependency
locked at the human's version. It needs the full history (a shallow clone has
no merge base and yields different conflicts), npm, and the npm registry and
GitHub; it is skipped, loudly, when the history or npm is missing (set
XENIA_RESOLVE_REQUIRE_REPLAY=1 to make that a failure, as CI does).
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True  # no __pycache__ next to the script
HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "xenia_resolve.py")
RULES = os.path.join(HERE, "resolve-rules.json")
sys.path.insert(0, HERE)
import xenia_resolve  # noqa: E402

REPLAY_SHORT = "f3a2feab6f30596880d5a2e47b622c4bdd591055"
TALK_PIN_COMMIT = "eed360d176edcb6888dad60965cb694e6bf62ae3"  # spreed v25.0.6, kept by the human
MARKER = "<" * 7 + " "


def run(cwd, *args, check=True):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=check)


class Repo:
    def __init__(self):
        self.path = tempfile.mkdtemp(prefix="xenia-resolve-")
        run(self.path, "git", "init", "-q", "-b", "main")
        run(self.path, "git", "config", "user.name", "test")
        run(self.path, "git", "config", "user.email", "test@example.invalid")
        run(self.path, "git", "config", "commit.gpgsign", "false")

    def write(self, rel, content):
        full = os.path.join(self.path, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(content if isinstance(content, bytes) else content.encode())

    def read(self, rel):
        with open(os.path.join(self.path, rel), "rb") as fh:
            return fh.read().decode()

    def commit(self, msg):
        run(self.path, "git", "add", "-A")
        run(self.path, "git", "commit", "-q", "-m", msg)

    def remove(self, rel):
        run(self.path, "git", "rm", "-q", rel)

    def resolve(self, rules=None):
        args = [sys.executable, SCRIPT]
        if rules is not None:
            rules_file = os.path.join(self.path, ".git", "rules.json")
            with open(rules_file, "w") as fh:
                json.dump({"rules": rules}, fh)
            args += ["--rules", rules_file]
        return run(self.path, *args, check=False)

    def unmerged(self):
        return sorted(set(run(self.path, "git", "diff", "--name-only", "--diff-filter=U").stdout.split()))

    def cleanup(self):
        shutil.rmtree(self.path, ignore_errors=True)


def conflicted_repo(files_base, files_ours, files_theirs, delete_ours=(), delete_theirs=()):
    """Build base -> main (ours) and base -> upstream (theirs), then merge upstream into main."""
    repo = Repo()
    for rel, content in files_base.items():
        repo.write(rel, content)
    repo.commit("base")
    run(repo.path, "git", "branch", "upstream")
    for rel, content in files_ours.items():
        repo.write(rel, content)
    for rel in delete_ours:
        repo.remove(rel)
    repo.commit("ours")
    run(repo.path, "git", "checkout", "-q", "upstream")
    for rel, content in files_theirs.items():
        repo.write(rel, content)
    for rel in delete_theirs:
        repo.remove(rel)
    repo.commit("theirs")
    run(repo.path, "git", "checkout", "-q", "main")
    merged = run(repo.path, "git", "merge", "--no-commit", "--no-ff", "upstream", check=False)
    assert merged.returncode != 0, "fixture should conflict"
    return repo


def pkg(**fields):
    return json.dumps(fields, indent=2) + "\n"


BASE_PKG = {
    "name": "talk-desktop", "version": "2.3.4", "private": True,
    "bugs": {"url": "https://github.com/nextcloud/talk-desktop/issues"},
    "scripts": {"build": "forge", "lint": "eslint"},
    "dependencies": {"@nextcloud/talk": "github:nextcloud-releases/spreed#v25.0.6", "semver": "^7.8.5",
                     "vue": "^3.5.43", "@vueuse/core": "^15.0.0", "old": "^1.0.0"},
    "devDependencies": {"patch-package": "^8.0.1", "webpack": "^5.112.0"},
    "productName": "Nextcloud Talk",
}
OURS_PKG = dict(BASE_PKG, version="26.11.19.0",
                bugs={"url": "https://github.com/Krateos-BV/talk-desktop/issues"},
                scripts={"build": "forge", "postinstall": "node ./scripts/apply-patches.mjs", "lint": "eslint"},
                dependencies=dict(BASE_PKG["dependencies"], **{"@vueuse/core": "^14.4.0", "xenia-only": "^1.0.0"}),
                productName="Xenia Talk", talk={"stable": "v25.0.0"})
THEIRS_PKG = dict(BASE_PKG, version="2.3.5",
                  scripts={"build": "forge", "lint": "eslint --fix"},
                  dependencies={"@mdi/js": "^7.4.47",
                                "@nextcloud/talk": "github:nextcloud-releases/spreed#v25.0.8",
                                "semver": "^7.8.6", "vue": "^3.5.45", "@vueuse/core": "^15.0.0"},
                  devDependencies={"webpack": "^5.112.2"})


class PackageJsonTests(unittest.TestCase):
    def setUp(self):
        self.repo = conflicted_repo({"package.json": pkg(**BASE_PKG), "README.md": "nc\n", "src/a.js": "1\n"},
                                    {"package.json": pkg(**OURS_PKG), "README.md": "xenia\n", "src/a.js": "2\n"},
                                    {"package.json": pkg(**THEIRS_PKG), "README.md": "nc 2\n", "src/a.js": "3\n"})

    def tearDown(self):
        self.repo.cleanup()

    def shipped_package_rule(self):
        with open(RULES) as fh:
            return [r for r in json.load(fh)["rules"] if r["take"] == "package-json"]

    def test_shipped_rule_merges_package_json(self):
        result = self.repo.resolve(self.shipped_package_rule() + [{"paths": ["README.md"], "take": "ours"}])
        self.assertEqual(result.returncode, xenia_resolve.EXIT_LEFT_FOR_HUMAN, result.stdout + result.stderr)
        self.assertEqual(self.repo.unmerged(), ["src/a.js"])
        merged = json.loads(self.repo.read("package.json"))
        self.assertEqual(merged["version"], "26.11.19.0")                              # keep_ours
        self.assertEqual(merged["bugs"], OURS_PKG["bugs"])                             # keep_ours
        self.assertEqual(merged["scripts"]["postinstall"], OURS_PKG["scripts"]["postinstall"])
        self.assertEqual(merged["scripts"]["lint"], "eslint --fix")                   # only upstream changed it
        self.assertEqual(merged["dependencies"]["@nextcloud/talk"],
                         "github:nextcloud-releases/spreed#v25.0.6")                  # the pin is ours
        self.assertEqual(merged["dependencies"]["@vueuse/core"], "^15.0.0")           # upstream's version wins
        self.assertEqual(merged["dependencies"]["semver"], "^7.8.6")
        self.assertEqual(merged["dependencies"]["xenia-only"], "^1.0.0")              # fork-only entry stays
        self.assertEqual(merged["dependencies"]["@mdi/js"], "^7.4.47")                # upstream-only entry lands
        self.assertNotIn("old", merged["dependencies"])                               # upstream removed it
        self.assertEqual(merged["devDependencies"], {"patch-package": "^8.0.1", "webpack": "^5.112.2"})
        self.assertEqual(merged["productName"], "Xenia Talk")                         # only we changed it
        self.assertEqual(merged["talk"], {"stable": "v25.0.0"})
        # Upstream's key order; ours-only keys after their predecessor in ours.
        self.assertEqual(list(merged["dependencies"]),
                         ["@mdi/js", "@nextcloud/talk", "semver", "vue", "@vueuse/core", "xenia-only"])
        self.assertEqual(list(merged["scripts"]), ["build", "postinstall", "lint"])
        self.assertEqual(list(merged)[-1], "talk")
        self.assertTrue(self.repo.read("package.json").endswith("}\n"))
        self.assertIn("took upstream's dependencies/@vueuse/core", result.stdout)

    def test_pin_is_kept_even_when_only_upstream_moved_it(self):
        # Nothing else in dependencies differs on our side: the section must still be
        # merged key by key, or upstream's v25.0.8 would arrive with the section.
        rule = self.shipped_package_rule()[0]
        rule["upstream_wins"] = []
        rule["keep_ours"] = [["dependencies", "@nextcloud/talk"]]
        repo = conflicted_repo({"package.json": pkg(**BASE_PKG)},
                               {"package.json": pkg(**dict(BASE_PKG, version="26.1.1.0"))},
                               {"package.json": pkg(**dict(BASE_PKG, version="2.3.5", dependencies=THEIRS_PKG["dependencies"]))})
        try:
            rule["keep_ours"].append(["version"])
            result = repo.resolve([rule])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            merged = json.loads(repo.read("package.json"))
            self.assertEqual(merged["dependencies"]["@nextcloud/talk"], "github:nextcloud-releases/spreed#v25.0.6")
            self.assertEqual(merged["dependencies"]["semver"], "^7.8.6")
            self.assertEqual(merged["version"], "26.1.1.0")
        finally:
            repo.cleanup()

    def test_both_sides_changing_another_key_is_left_for_a_human(self):
        repo = conflicted_repo({"package.json": pkg(**BASE_PKG)},
                               {"package.json": pkg(**dict(BASE_PKG, productName="Xenia Talk", version="26.1.1.0"))},
                               {"package.json": pkg(**dict(BASE_PKG, productName="Nextcloud Talk 2", version="2.3.5"))})
        try:
            before = repo.read("package.json")
            result = repo.resolve(self.shipped_package_rule())
            self.assertEqual(result.returncode, xenia_resolve.EXIT_LEFT_FOR_HUMAN)
            self.assertEqual(repo.unmerged(), ["package.json"])
            self.assertEqual(repo.read("package.json"), before)  # markers untouched
            self.assertIn(MARKER, before)
            self.assertIn("both sides changed productName", result.stdout)
        finally:
            repo.cleanup()

    def test_layout_is_preserved_and_odd_layouts_are_refused(self):
        tabbed = {k: json.dumps(v, indent="\t") + "\n" for k, v in
                  (("b", BASE_PKG), ("o", dict(BASE_PKG, version="26.1.1.0")), ("t", dict(BASE_PKG, version="2.3.5", scripts={"build": "x"})))}
        repo = conflicted_repo({"package.json": tabbed["b"]}, {"package.json": tabbed["o"]}, {"package.json": tabbed["t"]})
        try:
            self.assertEqual(repo.resolve(self.shipped_package_rule()).returncode, 0)
            self.assertIn('\n\t"version": "26.1.1.0"', repo.read("package.json"))
            self.assertIn('"build": "x"', repo.read("package.json"))
        finally:
            repo.cleanup()
        squashed = conflicted_repo({"package.json": json.dumps(BASE_PKG)},
                                   {"package.json": json.dumps(dict(BASE_PKG, version="26.1.1.0"))},
                                   {"package.json": json.dumps(dict(BASE_PKG, version="2.3.5"))})
        try:
            result = squashed.resolve(self.shipped_package_rule())
            self.assertEqual(result.returncode, xenia_resolve.EXIT_LEFT_FOR_HUMAN)
            self.assertIn("would reformat it", result.stdout)
        finally:
            squashed.cleanup()


LOCK_BASE = {"name": "x", "version": "1", "lockfileVersion": 3, "requires": True,
             "packages": {"": {"name": "x", "version": "1", "dependencies": {"a": "^1.0.0", "t": "github:o/t#v1"}},
                          "node_modules/a": {"version": "1.0.0"}, "node_modules/t": {"version": "1.0.0"}}}


def lock(**root_deps):
    data = json.loads(json.dumps(LOCK_BASE))
    data["packages"][""]["dependencies"].update(root_deps)
    return json.dumps(data, indent=2) + "\n"


class LockfileTests(unittest.TestCase):
    def test_forget_changed_specs_drops_only_changed_direct_dependencies(self):
        raw = lock(t="github:o/t#v2").encode()
        out, dropped = xenia_resolve.forget_changed_specs(raw, {"dependencies": {"a": "^1.0.0", "t": "github:o/t#v1"}})
        self.assertEqual(dropped, ["t"])
        data = json.loads(out)
        self.assertIn("node_modules/a", data["packages"])
        self.assertNotIn("node_modules/t", data["packages"])
        self.assertIsNone(xenia_resolve.forget_changed_specs(b'{"lockfileVersion": 1}\n', {}))

    def lock_repo(self, manifest_conflicts):
        theirs_pkg = {"name": "x", "version": "2", "dependencies": {"a": "^1.0.0", "t": "github:o/t#v2"}}
        ours_pkg = {"name": "x", "version": "1" if not manifest_conflicts else "26", "dependencies": {"a": "^1.0.0", "t": "github:o/t#v1"}}
        if manifest_conflicts:
            theirs_pkg["productName"] = "N2"
            ours_pkg["productName"] = "X"
        return conflicted_repo(
            {"package.json": pkg(name="x", version="0", dependencies={"a": "^1.0.0", "t": "github:o/t#v0"}), "package-lock.json": lock(t="github:o/t#v0")},
            {"package.json": pkg(**ours_pkg), "package-lock.json": lock(t="github:o/t#v1")},
            {"package.json": pkg(**theirs_pkg), "package-lock.json": lock(t="github:o/t#v2")})

    PACKAGE_RULE = {"paths": ["package.json"], "take": "package-json", "keep_ours": [["version"], ["dependencies", "t"]],
                    "upstream_wins": ["dependencies"]}
    # Stands in for npm: records that the manifest was settled and the stale entry gone.
    FAKE_NPM = [sys.executable, "-c",
                "import json; p=json.load(open('package.json')); l=json.load(open('package-lock.json'));"
                "l['packages']['']['dependencies']=p['dependencies'];"
                "l['packages']['node_modules/t']={'version':'1.0.1','seen':'node_modules/t' not in l['packages']};"
                "json.dump(l, open('package-lock.json','w'), indent=2)"]

    def test_lockfile_waits_for_a_settled_package_json(self):
        repo = self.lock_repo(manifest_conflicts=True)
        try:
            result = repo.resolve([dict(self.PACKAGE_RULE, keep_ours=[["dependencies", "t"]]),
                                   {"paths": ["package-lock.json"], "take": "npm-lockfile", "command": self.FAKE_NPM}])
            self.assertEqual(result.returncode, xenia_resolve.EXIT_LEFT_FOR_HUMAN)
            self.assertEqual(repo.unmerged(), ["package-lock.json", "package.json"])
            self.assertIn("package.json is still conflicted", result.stdout)
        finally:
            repo.cleanup()

    def test_lockfile_is_regenerated_after_package_json(self):
        repo = self.lock_repo(manifest_conflicts=False)
        try:
            # Lockfile rule listed first on purpose: it must still run after package.json.
            result = repo.resolve([{"paths": ["package-lock.json"], "take": "npm-lockfile", "command": self.FAKE_NPM},
                                   self.PACKAGE_RULE])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(repo.unmerged(), [])
            data = json.loads(repo.read("package-lock.json"))
            self.assertEqual(data["packages"][""]["dependencies"]["t"], "github:o/t#v1")
            self.assertEqual(data["packages"]["node_modules/t"], {"version": "1.0.1", "seen": True})
            self.assertIn("re-resolved t", result.stdout)
        finally:
            repo.cleanup()

    def test_failed_command_puts_the_markers_back(self):
        repo = self.lock_repo(manifest_conflicts=False)
        try:
            result = repo.resolve([self.PACKAGE_RULE, {"paths": ["package-lock.json"], "take": "npm-lockfile",
                                                       "command": [sys.executable, "-c", "raise SystemExit(7)"]}])
            self.assertEqual(result.returncode, xenia_resolve.EXIT_LEFT_FOR_HUMAN)
            self.assertEqual(repo.unmerged(), ["package-lock.json"])
            self.assertIn(MARKER, repo.read("package-lock.json"))
            self.assertIn("exited 7", result.stdout)
        finally:
            repo.cleanup()


class SideTests(unittest.TestCase):
    def test_ours_theirs_and_delete_modify(self):
        repo = conflicted_repo({"README.md": "r\n", "l10n/a.js": "a\n", "src/x.js": "x\n"},
                               {"README.md": "r fork\n", "l10n/a.js": "a fork\n", "src/x.js": "x fork\n"},
                               {"l10n/a.js": "a v2\n", "src/x.js": "x v2\n"},
                               delete_theirs=["README.md"])
        try:
            result = repo.resolve([{"paths": ["README.md"], "take": "ours"}, {"paths": ["l10n/**"], "take": "theirs"}])
            self.assertEqual(result.returncode, xenia_resolve.EXIT_LEFT_FOR_HUMAN)
            self.assertEqual(repo.unmerged(), ["src/x.js"])
            self.assertEqual(repo.read("README.md"), "r fork\n")
            self.assertEqual(repo.read("l10n/a.js"), "a v2\n")
            self.assertIn("src/x.js  (no rule matches)", result.stdout)
        finally:
            repo.cleanup()


class GlobAndRulesTests(unittest.TestCase):
    def test_globs(self):
        g = xenia_resolve.glob_to_regex
        self.assertTrue(g("l10n/**").match("l10n/a/b.js"))
        self.assertFalse(g("README.md").match("doc/README.md"))
        self.assertFalse(g("package.json").match("build/package.json"))
        self.assertTrue(g("**/package.json").match("package.json"))

    def test_shipped_rules_file_is_valid(self):
        rules = xenia_resolve.load_rules(RULES)
        self.assertEqual([r["take"] for r in rules], ["ours", "package-json", "npm-lockfile"])
        pkg_rule = rules[1]
        for key in (("name",), ("version",), ("bugs",), ("repository",),
                    ("dependencies", "@nextcloud/talk"), ("devDependencies", "patch-package")):
            self.assertIn(key, pkg_rule["keep_ours"])
        self.assertIn("dependencies", pkg_rule["upstream_wins"])

    def test_bad_rules_are_rejected(self):
        for bad in ([{"paths": ["a"], "take": "guess"}],
                    [{"paths": ["a"], "take": "package-json", "keep_ours": ["version"]}],
                    [{"paths": ["a"], "take": "npm-lockfile", "command": "npm install"}]):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump({"rules": bad}, fh)
            try:
                with self.assertRaises(xenia_resolve.RulesError):
                    xenia_resolve.load_rules(fh.name)
            finally:
                os.unlink(fh.name)


def repo_root():
    proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=HERE, capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else None


def have_commit(root, rev):
    return subprocess.run(["git", "cat-file", "-e", rev + "^{commit}"], cwd=root, capture_output=True).returncode == 0


class ReplayXen397Test(unittest.TestCase):
    """Replays the real conflicted v2.3.5 sync merge f3a2feab (XEN-397, 5 conflicted files)."""

    def test_replay(self):
        root = repo_root()
        present = root and all(have_commit(root, REPLAY_SHORT + s) for s in ("", "^1", "^2"))
        shallow = root and run(root, "git", "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
        npm = shutil.which("npm")
        if not present or shallow or not npm:
            why = f"replay needs full history (commit {REPLAY_SHORT} and parents, not shallow) and npm on PATH"
            if os.environ.get("XENIA_RESOLVE_REQUIRE_REPLAY") == "1":
                self.fail(why)
            self.skipTest(why)
        merge = run(root, "git", "rev-parse", REPLAY_SHORT + "^{commit}").stdout.strip()
        work = tempfile.mkdtemp(prefix="xenia-replay-")
        try:
            run(root, "git", "worktree", "add", "-q", "--detach", work, merge + "^1")
            # Identity through -c, never `git config`: a worktree shares the checkout's
            # config, so that would rewrite the developer's own user.name.
            merged = run(work, "git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                         "merge", "--no-commit", "--no-ff", merge + "^2", check=False)
            self.assertNotEqual(merged.returncode, 0, "the replayed merge should conflict")
            before = set(run(work, "git", "diff", "--name-only", "--diff-filter=U").stdout.split("\n")) - {""}
            self.assertEqual(before, {"README.md", "package.json", "package-lock.json",
                                      "src/app/githubRelease.service.ts", "src/main.js"},
                             "git merge output:\n" + merged.stdout + merged.stderr)
            untouched = {p: run(work, "git", "hash-object", p).stdout for p in ("src/app/githubRelease.service.ts", "src/main.js")}

            result = run(work, sys.executable, SCRIPT, "--rules", RULES, check=False)
            print(result.stdout)
            self.assertEqual(result.returncode, xenia_resolve.EXIT_LEFT_FOR_HUMAN, result.stdout + result.stderr)
            after = set(run(work, "git", "diff", "--name-only", "--diff-filter=U").stdout.split("\n")) - {""}
            self.assertEqual(before - after, {"README.md", "package.json", "package-lock.json"})
            for path, digest in untouched.items():
                self.assertEqual(run(work, "git", "hash-object", path).stdout, digest, f"{path} was touched")
                with open(os.path.join(work, path)) as fh:
                    self.assertIn(MARKER, fh.read())

            # README.md and package.json: exactly what the human committed.
            for path in ("README.md", "package.json"):
                ours = run(work, "git", "hash-object", path).stdout.strip()
                human = run(root, "git", "rev-parse", f"{merge}:{path}").stdout.strip()
                self.assertEqual(ours, human, f"{path} differs from the human resolution")

            # package-lock.json: regenerated, so compared on what matters rather than
            # bytes (npm's version and the registry's state change incidental fields).
            with open(os.path.join(work, "package-lock.json")) as fh:
                lock = json.load(fh)
            human = json.loads(run(root, "git", "show", f"{merge}:package-lock.json").stdout)
            manifest = json.loads(run(root, "git", "show", f"{merge}:package.json").stdout)
            root_entry = lock["packages"][""]
            self.assertEqual(root_entry["version"], manifest["version"])
            for section in xenia_resolve.DEPENDENCY_SECTIONS:
                self.assertEqual(root_entry.get(section), manifest.get(section), section)
            talk = lock["packages"]["node_modules/@nextcloud/talk"]
            self.assertTrue(talk["resolved"].endswith("#" + TALK_PIN_COMMIT), talk["resolved"])
            self.assertEqual(talk["version"], "25.0.6")
            for section in ("dependencies", "devDependencies"):
                for name in manifest[section]:
                    key = "node_modules/" + name
                    self.assertEqual(lock["packages"][key].get("version"), human["packages"][key].get("version"), key)
            extra = sorted(set(lock["packages"]) ^ set(human["packages"]))
            print(f"replay: lockfile entries differing from the human's in presence: {len(extra)} {extra[:10]}")
        finally:
            run(root, "git", "worktree", "remove", "--force", work, check=False)
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
