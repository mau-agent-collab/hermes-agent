"""End-to-end tests for scripts/check-upstream.sh. Stdlib unittest plus `jq`, no network: a stand-in `gh` is put on PATH.

    python3 -m unittest discover -s llm-wiki-okf-dev/tests -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # fork repository root
SCRIPT = ROOT / "llm-wiki-okf-dev" / "scripts" / "check-upstream.sh"
SELF = ".github/workflows/okf-upstream-check.yml"

# Commits of upstream: OLD is before BASE; FIX and GRAPH are changes to the skill after it.
OLD, BASE, FIX, GRAPH, MAIN = "0" * 40, "b" * 40, "f" * 40, "a" * 40, "c" * 40

# A small GitHub: answers the calls the script makes from github.json and stores what they change.
FAKE_GH = """#!{python}
import json, os, pathlib, re, subprocess, sys
from urllib.parse import parse_qs, urlsplit
store = pathlib.Path(__file__).with_name("github.json")
hub = json.loads(store.read_text())
args, fields, opts, words = sys.argv[1:], {}, {}, []
while args:
    a = args.pop(0)
    if a == "-f":
        k, v = args.pop(0).split("=", 1)
        if k.endswith("[]"):
            fields.setdefault(k[:-2], []).append(v)
        else:
            fields[k] = v
    elif a in ("--jq", "-X", "-R", "--color"):
        opts[a] = args.pop(0)
    elif a.startswith("-"):
        opts[a] = True
    else:
        words.append(a)

def fail(status, message="Broken for this test"):
    print(json.dumps({"message": message, "status": str(status)}), end="")
    sys.exit(f"gh: {message} (HTTP {status})")

def answer(value):
    store.write_text(json.dumps(hub))
    if "--silent" in opts:
        return
    if "--jq" in opts:
        subprocess.run(["jq", "-r", opts["--jq"]], input=json.dumps(value), text=True, check=True)
    else:
        print(json.dumps(value))

if words[:2] == ["label", "create"]:
    hub["labels"].append(words[2])
    answer("")
    sys.exit()
assert words[0] == "api" and len(words) == 2, words
url = urlsplit(words[1])
query = {k: v[0] for k, v in parse_qs(url.query).items()}
method = opts.get("-X", "POST" if fields else "GET")
path = url.path
for broken, status in hub["broken"].items():
    if re.search(broken, path):
        fail(*status) if isinstance(status, list) else fail(status)
if path == "graphql":
    def tree(expression):
        oid = hub["trees"].get(expression.split(":")[0])
        return {"oid": oid} if oid else None
    answer({"data": {"repository": {"base": tree(fields["base"]), "main": tree(fields["main"])}}})
elif "/compare/" in path:
    answer({"merge_base_commit": {"sha": hub["base"]}})
elif m := re.search("/commits/(.+)$", path):
    sha = hub["main"] if m[1] == "main" else m[1]
    if sha not in hub["trees"]:
        fail(422, "No commit found for SHA: " + sha)
    answer({"sha": sha})
elif path.endswith("/commits"):
    answer(hub["history"][query["sha"]])
elif path.endswith("/issues") and method == "GET":
    answer([i for i in hub["issues"] if query["labels"] in [l["name"] for l in i["labels"]]
            and query["state"] in ("all", i["state"])])
elif path.endswith("/issues"):
    issue = {"number": len(hub["issues"]) + 1, "state": "open", "title": fields["title"], "body": fields["body"],
             "labels": [{"name": n} for n in fields["labels"]], "assignees": fields["assignees"], "comments": []}
    hub["issues"].append(issue)
    answer(issue)
elif m := re.search("/issues/([0-9]+)/comments$", path):
    hub["issues"][int(m[1]) - 1]["comments"].append(fields["body"])
    answer({})
elif m := re.search("/issues/([0-9]+)$", path):
    assert method == "PATCH", method
    hub["issues"][int(m[1]) - 1].update(fields)
    answer({})
elif path.endswith("/workflows"):
    answer({"workflows": hub["workflows"]})
elif m := re.search("/workflows/([0-9]+)/disable$", path):
    assert method == "PUT", method
    next(w for w in hub["workflows"] if w["id"] == int(m[1]))["state"] = "disabled_manually"
    answer("")
else:
    fail(404, "Not Found")
"""


REFUSED = 403, "Resource not accessible by integration"


def commit(sha, date, message):
    return {"sha": sha, "html_url": f"https://github.com/NousResearch/hermes-agent/commit/{sha}",
            "commit": {"message": message, "committer": {"date": f"{date}T10:00:00Z"}}}


class CheckUpstreamTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name)
        self.store = self.bin / "github.json"
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH.replace("{python}", sys.executable))
        gh.chmod(0o755)
        move = commit(OLD, "2026-10-28", "chore: move the skill")
        self.hub = {
            "base": BASE, "main": MAIN, "broken": {}, "issues": [], "labels": [],
            "trees": {BASE: "tree-1", MAIN: "tree-1", OLD: "tree-0"},
            "history": {BASE: [move], MAIN: [move], OLD: [move]},
            "workflows": [{"id": 7, "state": "active", "path": SELF}],
        }

    def upstream_changes(self, *commits, tree="tree-2"):
        """Upstream's main gets these commits to the skill, newest first."""
        self.hub["trees"][MAIN] = tree
        self.hub["history"][MAIN] = [*commits, *self.hub["history"][MAIN]]

    def check(self, *args):
        """Run the script; self.changed_github tells whether it changed anything."""
        self.store.write_text(json.dumps(self.hub))
        result = subprocess.run(["bash", str(SCRIPT), *args], encoding="utf-8", capture_output=True, check=False,
                                env={**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"})
        before, self.hub = self.hub, json.loads(self.store.read_text())
        self.changed_github = before != self.hub
        return result

    # --- run locally: prints only

    def test_unchanged_skill(self):
        r = self.check()
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("upstream unchanged", r.stdout)

    def test_changed_skill_is_reported_and_nothing_else_happens(self):
        self.hub["workflows"].append({"id": 1, "state": "active", "path": ".github/workflows/ci.yaml"})
        self.upstream_changes(commit(GRAPH, "2026-12-29", "feat: graph mode\n\nDetails."),
                              commit(FIX, "2026-12-28", "fix: a typo"))
        r = self.check()
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn(f"Newest change: {GRAPH}", r.stdout)
        self.assertIn(f"https://github.com/NousResearch/hermes-agent/compare/{BASE}...{MAIN}", r.stdout)
        self.assertIn("UPSTREAM §5", r.stdout)
        listed = [line for line in r.stdout.splitlines() if "/commit/" in line]
        self.assertEqual(len(listed), 2)  # not the move, which the base already has
        self.assertIn("2026-12-29 `feat: graph mode`", listed[0])
        self.assertIn("2026-12-28 `fix: a typo`", listed[1])
        self.assertFalse(self.changed_github)

    def test_removed_skill_says_so(self):
        self.upstream_changes(commit(GRAPH, "2026-12-29", "chore: move the skills"), tree=None)
        r = self.check()
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("moved or removed the `llm-wiki` skill", r.stdout)
        self.assertIn(f"Newest change: {GRAPH}", r.stdout)

    def test_base_can_be_passed_in(self):
        self.hub["history"][MAIN].insert(0, commit(BASE, "2026-11-28", "feat: the base"))
        r = self.check(OLD)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn(f"Newest change: {BASE}", r.stdout)
        self.assertIn(f"The fork's base: {OLD}", r.stdout)

    def test_failed_request_is_not_taken_for_an_answer(self):
        self.upstream_changes(commit(GRAPH, "2026-12-29", "feat: graph mode"))
        for request in ("/compare/", "/commits/main$", "^graphql$", "/commits$"):
            with self.subTest(request=request):
                self.hub["broken"] = {request: 502}
                r = self.check()
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(r.stdout, "")
                self.assertIn("HTTP 502", r.stderr)

    def test_base_without_the_skill_stops(self):
        self.hub["trees"][OLD] = None
        r = self.check(OLD)
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("does not exist at the base", r.stderr)

    def test_unexpected_arguments_are_refused(self):
        for args in ([OLD, "--workflow"], ["--base", OLD], ["--help"]):
            with self.subTest(args=args):
                r = self.check(*args)
                self.assertEqual((r.returncode, r.stdout), (2, ""))
                self.assertIn("usage:", r.stderr)

    # --- in the workflow: the upstream-sync issue

    def test_unchanged_skill_opens_no_issue(self):
        r = self.check("--workflow")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertIn("upstream unchanged", r.stdout)
        self.assertEqual(self.hub["issues"], [])

    def test_changed_skill_opens_one_issue(self):
        self.upstream_changes(commit(FIX, "2026-12-28", "fix: thanks @someone, `ls`"))
        r = self.check("--workflow")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        [issue] = self.hub["issues"]
        self.assertEqual(issue["labels"], [{"name": "upstream-sync"}])
        self.assertEqual(issue["assignees"], ["maubuschi"])
        self.assertIn(f"Newest change: {FIX}", issue["body"])
        self.assertIn("`fix: thanks @someone, ls`", issue["body"])  # in backticks, so it notifies nobody
        self.assertIn(f"Newest change: {FIX}", r.stdout)  # for the run summary
        self.assertIn("upstream-sync", self.hub["labels"])

    def test_same_change_is_reported_once(self):
        self.upstream_changes(commit(FIX, "2026-12-28", "fix: a typo"))
        self.check("--workflow")
        for state in ("open", "closed"):
            with self.subTest(state=state):
                self.hub["issues"][0]["state"] = state
                r = self.check("--workflow")
                self.assertEqual((r.returncode, r.stderr), (0, ""))
                self.assertFalse(self.changed_github)

    def test_new_change_updates_the_open_issue(self):
        self.upstream_changes(commit(FIX, "2026-12-28", "fix: a typo"))
        self.check("--workflow")
        self.upstream_changes(commit(GRAPH, "2026-12-29", "feat: graph mode"))
        r = self.check("--workflow")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        [issue] = self.hub["issues"]
        self.assertIn(f"Newest change: {GRAPH}", issue["body"])
        self.assertEqual(len(issue["comments"]), 1)  # editing the text alone notifies nobody
        self.assertIn(GRAPH, issue["comments"][0])

    def test_update_that_fails_halfway_is_repeated(self):
        self.upstream_changes(commit(FIX, "2026-12-28", "fix: a typo"))
        self.check("--workflow")
        self.upstream_changes(commit(GRAPH, "2026-12-29", "feat: graph mode"))
        self.hub["broken"] = {"/comments$": 502}
        self.assertNotEqual(self.check("--workflow").returncode, 0)
        self.hub["broken"] = {}
        self.check("--workflow")
        self.assertEqual(len(self.hub["issues"][0]["comments"]), 1)

    def test_new_change_after_a_closed_issue_opens_another(self):
        self.upstream_changes(commit(FIX, "2026-12-28", "fix: a typo"))
        self.check("--workflow")
        self.hub["issues"][0]["state"] = "closed"
        self.upstream_changes(commit(GRAPH, "2026-12-29", "feat: graph mode"))
        self.check("--workflow")
        self.assertEqual([i["state"] for i in self.hub["issues"]], ["closed", "open"])
        self.assertIn(f"Newest change: {FIX}", self.hub["issues"][0]["body"])
        self.assertIn(f"Newest change: {GRAPH}", self.hub["issues"][1]["body"])

    def test_issues_that_cannot_be_listed_stop_the_run(self):
        self.upstream_changes(commit(FIX, "2026-12-28", "fix: a typo"))
        self.hub["broken"] = {"/issues$": 502}
        r = self.check("--workflow")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.hub["issues"], [])

    # --- in the workflow: inherited workflows

    def inherit(self, *names):
        for n, name in enumerate(names, start=len(self.hub["workflows"]) + 100):
            self.hub["workflows"].append({"id": n, "state": "active", "path": f".github/workflows/{name}"})

    def active(self):
        return [w["path"].split("/")[-1] for w in self.hub["workflows"] if w["state"] == "active"]

    def test_every_other_active_workflow_is_disabled_and_listed(self):
        self.inherit("ci.yaml", "docker.yml", "old.yml")
        self.hub["workflows"][-1]["state"] = "disabled_inactivity"
        r = self.check("--workflow")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.assertEqual(self.active(), ["okf-upstream-check.yml"])
        self.assertIn("ci.yaml", r.stdout)
        self.assertIn("docker.yml", r.stdout)
        self.assertNotIn("old.yml", r.stdout)
        self.assertEqual(self.hub["issues"], [])

    def test_refused_token_lists_the_active_workflows_in_one_issue(self):
        self.inherit("ci.yaml", "docker.yml")
        self.hub["broken"] = {"/disable$": REFUSED}
        r = self.check("--workflow")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        [issue] = self.hub["issues"]
        self.assertEqual((issue["labels"], issue["assignees"]), ([{"name": "inherited-workflows"}], ["maubuschi"]))
        self.assertIn("`.github/workflows/ci.yaml` `.github/workflows/docker.yml`", issue["body"])
        self.assertIn("upstream unchanged", r.stdout)  # the check itself still ran

        self.check("--workflow")
        self.assertFalse(self.changed_github)  # the same list again: quiet
        self.hub["workflows"][2]["state"] = "disabled_manually"
        self.check("--workflow")
        self.assertNotIn("docker.yml", self.hub["issues"][0]["body"])
        self.hub["workflows"][1]["state"] = "disabled_manually"
        self.inherit("new.yml")
        self.check("--workflow")
        [issue] = self.hub["issues"]
        self.assertIn("`.github/workflows/new.yml`", issue["body"])
        self.assertNotIn("ci.yaml", issue["body"])

    def test_rate_limit_is_not_taken_for_a_refused_token(self):
        self.inherit("ci.yaml")
        self.hub["broken"] = {"/disable$": (403, "You have exceeded a secondary rate limit")}
        r = self.check("--workflow")
        self.assertEqual(r.returncode, 1)
        self.assertIn("rate limit", r.stderr)
        self.assertEqual(self.hub["issues"], [])

    def test_one_workflow_that_fails_does_not_leave_the_others_active(self):
        self.inherit("ci.yaml", "docker.yml", "nix.yml")
        self.hub["broken"] = {f"/{self.hub['workflows'][1]['id']}/disable$": 500}
        self.upstream_changes(commit(FIX, "2026-12-28", "fix: a typo"))
        r = self.check("--workflow")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.active(), ["okf-upstream-check.yml", "ci.yaml"])
        self.assertIn("ci.yaml", r.stderr)
        self.assertIn("HTTP 500", r.stderr)
        self.assertEqual(len(self.hub["issues"]), 1)  # upstream's change is still reported

    def test_workflows_that_cannot_be_listed_or_reported_fail_the_run(self):
        self.inherit("ci.yaml")
        for broken in ({"/workflows$": 403}, {"/disable$": REFUSED, "/issues$": 502}):
            with self.subTest(broken=broken):
                self.hub["broken"] = broken
                self.assertNotEqual(self.check("--workflow").returncode, 0)


if __name__ == "__main__":
    unittest.main()
