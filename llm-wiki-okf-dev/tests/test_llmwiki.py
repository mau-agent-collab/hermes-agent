"""End-to-end tests for tools/llmwiki.py. Stdlib unittest, no network.

    python3 -m unittest discover -s llm-wiki-okf-dev/tests -v
"""
import contextlib
import importlib.util
import json
import os
import pty
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]  # fork repository root
TOOL = ROOT / "optional-skills" / "research" / "llm-wiki-okf" / "tools" / "llmwiki.py"
CAPTURE = TOOL.with_name("capture.py")


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


llmwiki, capture = load(TOOL), load(CAPTURE)


def call(*command, env=None, terminal=False, cwd=None):
    """Run a command as an agent would, or with a terminal on stdin as a human would. The caller's own agent markers and
    LLMWIKI_ variables never leak in; `env` sets them."""
    clean = {k: v for k, v in os.environ.items() if k not in llmwiki.AGENT_MARKERS and not k.startswith("LLMWIKI_")}
    kwargs = {"capture_output": True, "text": True, "check": False, "env": clean | (env or {}), "cwd": cwd}
    if not terminal:
        return subprocess.run(command, stdin=subprocess.DEVNULL, **kwargs)
    master, slave = pty.openpty()
    try:
        return subprocess.run(command, stdin=slave, **kwargs)
    finally:
        os.close(master)
        os.close(slave)


def init(vault, *args, **kwargs):
    return call(sys.executable, str(TOOL), "init", str(vault), *args, **kwargs)


def run(vault, *args, check=True, **kwargs):
    p = call(sys.executable, str(vault / "tools" / "llmwiki.py"), "--vault", str(vault), *args, **kwargs)
    if check and p.returncode not in (0,):
        raise AssertionError(f"{args} -> rc={p.returncode}\n{p.stdout}\n{p.stderr}")
    return p


def snapshot(vault):
    """Every file and folder in the vault, with the files' exact bytes."""
    return {p.relative_to(vault).as_posix(): p.read_bytes() if p.is_file() else None for p in vault.rglob("*")}


def lint(vault):
    p = run(vault, "lint", "--json", check=False)
    return p.returncode, json.loads(p.stdout)


PAGE = """---
type: {type}
title: "{title}"
description: {desc}
tags: [{tags}]
status: stable
sources:
  - id: src-a
    resource: https://example.com/a
    title: Source A
    x-wiki-raw: raw/articles/2026-11-01-a.md
generated:
  by: pi/qwen3.5-27b
  at: 2026-11-01T10:00:00-05:00
x-wiki-created: 2026-11-01
---

# {title}

{body}

[^src-a]: [Source A](https://example.com/a)
"""


class VaultTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "vault"
        p = subprocess.run([sys.executable, str(TOOL), "init", str(self.vault), "--domain", "Test domain",
                            "--actor", "human:mau"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        f = self.vault / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        return f

    def add_pages(self):
        self.write("raw/articles/2026-11-01-a.md", "---\ntitle: A\nsource_url: https://example.com/a\ningested: 2026-11-01\nsha256:\n---\n\nBody of A.\n")
        run(self.vault, "raw", "stamp")
        self.write("wiki/concepts/rag.md", PAGE.format(type="concept", title="RAG", desc="Retrieval at query time.", tags="method",
                   body="See [LLM Wiki](llm-wiki.md) and [Karpathy](../entities/karpathy.md).[^src-a]"))
        self.write("wiki/concepts/llm-wiki.md", PAGE.format(type="concept", title="LLM Wiki", desc="Compiled markdown knowledge base.", tags="pattern",
                   body="Unlike [RAG](rag.md). By [Karpathy](../entities/karpathy.md).[^src-a]"))
        self.write("wiki/entities/karpathy.md", PAGE.format(type="entity", title="Andrej Karpathy", desc="Author of the LLM Wiki gist.", tags="person",
                   body="Wrote [LLM Wiki](../concepts/llm-wiki.md); contrasts with [RAG](/concepts/rag.md).[^src-a]"))
        run(self.vault, "index")

    def test_fresh_vault_is_clean(self):
        rc, findings = lint(self.vault)
        self.assertEqual(rc, 0, findings)
        self.assertFalse([f for f in findings if f["severity"] in ("error", "high", "medium")], findings)
        self.assertTrue((self.vault / "CLAUDE.md").is_symlink())
        app = json.loads((self.vault / ".obsidian/app.json").read_text())
        self.assertTrue(app["useMarkdownLinks"])
        self.assertIn("human:mau", (self.vault / "llmwiki.toml").read_text())

    def test_init_never_overwrites(self):
        (self.vault / "SCHEMA.md").write_text("mine\n")
        subprocess.run([sys.executable, str(TOOL), "init", str(self.vault)], capture_output=True, text=True, check=True)
        self.assertEqual((self.vault / "SCHEMA.md").read_text(), "mine\n")

    def test_healthy_pages_and_index(self):
        self.add_pages()
        rc, findings = lint(self.vault)
        bad = [f for f in findings if f["severity"] in ("error", "high", "medium")]
        self.assertEqual(bad, [])
        idx = (self.vault / "wiki/index.md").read_text()
        self.assertIn('okf_version: "0.3"', idx)
        self.assertIn("# Concepts", idx)
        self.assertIn("* [RAG](concepts/rag.md) - Retrieval at query time.", idx)
        self.assertEqual(run(self.vault, "index", "--check").returncode, 0)

    def test_detects_problems(self):
        self.add_pages()
        self.write("wiki/concepts/bad.md", "---\ntitle: no type\n---\n[[rag]] and [x](missing.md) cites [^nope]\n")
        self.write("wiki/concepts/broken-yaml.md", "---\ntype: concept\ntags: [a, b\n---\nx\n")
        self.write("wiki/concepts/no-fm.md", "just text\n")
        raw = self.vault / "raw/articles/2026-11-01-a.md"
        raw.write_text(raw.read_text() + "edited\n")
        rc, findings = lint(self.vault)
        checks = {(f["check"], Path(f["path"]).name) for f in findings}
        self.assertEqual(rc, 2)
        for expected in [("okf-type", "bad.md"), ("wikilink", "bad.md"), ("broken-link", "bad.md"),
                         ("footnote-source", "bad.md"), ("okf-frontmatter", "no-fm.md"),
                         ("source-drift", "2026-11-01-a.md"), ("index-missing", "bad.md"), ("orphan", "bad.md")]:
            self.assertIn(expected, checks)
        self.assertTrue(any(f["check"] == "okf-frontmatter" and "broken-yaml" in f["path"] for f in findings) or
                        any("broken-yaml" in f["path"] for f in findings))

    def test_log_add_newest_first_and_rotate(self):
        run(self.vault, "log", "add", "Ingest", "first", "--date", "2026-11-01")
        run(self.vault, "log", "add", "Query", "second", "--date", "2026-11-30")
        run(self.vault, "log", "add", "Lint", "third", "--date", "2026-11-30")
        text = (self.vault / "wiki/log.md").read_text()
        heads = [l for l in text.splitlines() if l.startswith("## ")]
        self.assertEqual(heads, sorted(heads, reverse=True))
        self.assertLess(text.index("third"), text.index("second"))
        rc, findings = lint(self.vault)
        self.assertFalse([f for f in findings if f["check"] == "okf-log"], findings)
        run(self.vault, "log", "rotate", "--keep", "2")
        self.assertTrue((self.vault / "archive/log-2026.md").exists())
        self.assertIn("first", (self.vault / "archive/log-2026.md").read_text())
        self.assertNotIn("first", (self.vault / "wiki/log.md").read_text())

    def test_log_add_backdated_merges_into_existing_date(self):
        # regression: `log add --date` used to merge only into the newest date group
        run(self.vault, "log", "add", "Ingest", "a", "--date", "2000-01-01")
        run(self.vault, "log", "add", "Ingest", "b", "--date", "2000-01-01")
        heads = [l for l in (self.vault / "wiki/log.md").read_text().splitlines() if l.startswith("## ")]
        self.assertEqual(heads.count("## 2000-01-01"), 1)
        self.assertEqual(heads, sorted(heads, reverse=True))

    def test_inbox_offline_flow(self):
        self.add_pages()
        out = run(self.vault, "inbox", "new", "Idée: compiler vs RAG", "--kind", "thought", terminal=True).stdout.strip()
        draft = self.vault / out
        self.assertTrue(draft.exists())
        draft.write_text(draft.read_text() + "My offline thought.\n")
        listing = json.loads(run(self.vault, "inbox", "list", "--json").stdout)
        self.assertEqual(listing[0]["by"], "human:mau")
        frozen = run(self.vault, "inbox", "freeze", str(draft)).stdout
        self.assertIn("raw/notes/", frozen)
        note = next((self.vault / "raw/notes").glob("*.md"))
        doc = llmwiki.Doc(note, llmwiki.Vault(self.vault))
        self.assertEqual(doc.fm["sha256"], llmwiki.body_sha256(note.read_bytes()))
        self.assertFalse(draft.exists())
        # place route
        out2 = run(self.vault, "inbox", "new", "Finished page", "--kind", "page").stdout.strip()
        run(self.vault, "inbox", "place", str(self.vault / out2), "concepts/finished-page.md")
        placed = (self.vault / "wiki/concepts/finished-page.md").read_text()
        self.assertNotIn("x-wiki-kind", placed)
        self.assertIn("x-wiki-created", placed)
        rc, findings = lint(self.vault)
        self.assertFalse([f for f in findings if f["severity"] == "error"], findings)

    def test_verify_and_trust_staleness(self):
        self.add_pages()
        page = self.vault / "wiki/concepts/rag.md"
        run(self.vault, "verify", str(page), terminal=True)
        v = llmwiki.Vault(self.vault)
        self.assertEqual(llmwiki.trust_tier(v.doc(page))[0], "human-reviewed")
        # agent edits the page later -> human verification no longer current
        txt = page.read_text().replace("at: 2026-11-01T10:00:00-05:00", "at: 2099-01-01T00:00:00Z", 1)
        page.write_text(txt)
        v2 = llmwiki.Vault(self.vault)
        tier, current = llmwiki.trust_tier(v2.doc(page))
        self.assertEqual(tier, "unverified")
        self.assertFalse(current)
        run(self.vault, "verify", str(page), "--by", "pi/qwen3.5-27b")
        self.assertEqual(llmwiki.trust_tier(llmwiki.Vault(self.vault).doc(page))[0], "unverified")  # still older than 2099

    def test_search(self):
        self.add_pages()
        res = json.loads(run(self.vault, "search", "retrieval query", "--json").stdout)
        self.assertEqual(res[0]["path"], "wiki/concepts/rag.md")
        res = json.loads(run(self.vault, "search", "tag:person", "--json").stdout)
        self.assertEqual([r["path"] for r in res], ["wiki/entities/karpathy.md"])

    def test_new_scaffold(self):
        out = run(self.vault, "new", "concept", "Context Engineering", "--by", "pi/gemma-4").stdout.strip()
        text = (self.vault / out).read_text()
        self.assertIn("by: pi/gemma-4", text)
        self.assertEqual(out, "wiki/concepts/context-engineering.md")

    def test_playbook_and_reference_types(self):
        for typ, folder, heading in (("playbook", "playbooks", "## Trigger"), ("reference", "references", "## Scope")):
            self.assertTrue((self.vault / "wiki" / folder).is_dir())
            out = run(self.vault, "new", typ, "Sample").stdout.strip()
            self.assertEqual(out, f"wiki/{folder}/sample.md")
            self.assertIn(heading, (self.vault / out).read_text())
        run(self.vault, "index")
        idx = (self.vault / "wiki/index.md").read_text()
        self.assertLess(idx.index("# Playbooks"), idx.index("# References"))
        sev = {Path(f["path"]).parent.name: f["severity"] for f in lint(self.vault)[1] if f["message"] == "missing `sources`"}
        self.assertEqual(sev, {"playbooks": "low", "references": "medium"})


class DomainVaultTest(unittest.TestCase):
    """Domains as metadata (`x-wiki-domains`), optional domain folders, two- and three-level indexes."""

    INIT = ()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "vault"
        p = subprocess.run([sys.executable, str(TOOL), "init", str(self.vault), "--domain", "Test", "--actor", "human:mau",
                            "--domains", "linux,teaching", *self.INIT], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)

    def tearDown(self):
        self.tmp.cleanup()

    def page(self, rel, title, links, domains=None):
        f = self.vault / "wiki" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        text = PAGE.format(type="entity" if "entities/" in rel else "concept", title=title,
                           desc=f"About {title}.", tags="tool", body=links)
        if domains is not None:
            text = text.replace("x-wiki-created: 2026-11-01\n", f"x-wiki-created: 2026-11-01\nx-wiki-domains: {domains}\n")
        f.write_text(text, encoding="utf-8")
        return f

    def populate(self):
        """Ansible lives in linux/ but belongs to both domains; Git has both domains and no domain folder."""
        self.page("linux/concepts/systemd.md", "Systemd", "[Ansible](../entities/ansible.md) [Git](../../entities/git.md)[^src-a]", "[linux]")
        self.page("linux/entities/ansible.md", "Ansible", "[Systemd](../concepts/systemd.md) [Labs](../../teaching/concepts/labs.md)[^src-a]", "[linux, teaching]")
        self.page("teaching/concepts/labs.md", "Labs", "[Ansible](../../linux/entities/ansible.md) [Git](../../entities/git.md)[^src-a]", "[teaching]")
        self.page("entities/git.md", "Git", "[Ansible](../linux/entities/ansible.md) [Labs](../teaching/concepts/labs.md)[^src-a]", "[teaching, linux]")
        run(self.vault, "index")

    def read(self, rel):
        return (self.vault / rel).read_text(encoding="utf-8")

    def bad(self):
        rc, findings = lint(self.vault)
        return rc, [f for f in findings if f["severity"] != "info"]

    def messages(self, check):
        return {Path(f["path"]).name: (f["severity"], f["message"]) for f in lint(self.vault)[1] if f["check"] == check}

    def test_init_creates_domain_folders_and_indexes(self):
        for d in ("linux", "teaching"):
            self.assertTrue((self.vault / f"wiki/{d}/concepts").is_dir())
            self.assertTrue((self.vault / f"wiki/{d}/index.md").exists())
        self.assertFalse((self.vault / "wiki/common").exists())
        self.assertIn("domain_folders = true", self.read("llmwiki.toml"))
        self.assertIn("[Linux](linux/)", self.read("wiki/index.md"))
        self.assertEqual(self.bad(), (0, []))

    def test_domain_index_lists_members_from_any_folder(self):
        self.populate()
        root = self.read("wiki/index.md")
        self.assertIn("okf_version", root)
        self.assertIn("* [Linux](linux/) - TODO (3 pages)", root)
        self.assertIn("* [Teaching](teaching/) - TODO (3 pages)", root)
        self.assertNotIn("# Unfiled", root)
        teaching = self.read("wiki/teaching/index.md")
        self.assertFalse(teaching.startswith("---"))
        self.assertIn("# Entities\n\n* [Ansible](../linux/entities/ansible.md) - About Ansible.\n* [Git](../entities/git.md)", teaching)
        self.assertIn("* [Labs](concepts/labs.md) - About Labs.", teaching)
        self.assertNotIn("Systemd", teaching)
        self.assertEqual(self.bad(), (0, []))
        self.assertIn("linux=3, teaching=3 (2 page(s) in 2+ domains)", run(self.vault, "status").stdout)

    def test_switch_to_three_levels_and_back(self):
        self.populate()
        cfg = self.vault / "llmwiki.toml"
        cfg.write_text(cfg.read_text().replace("index_depth = 2", "index_depth = 3"))
        self.assertIn("index-missing", {f["check"] for f in lint(self.vault)[1]})
        self.assertIn("wiki/linux/concepts/index.md", run(self.vault, "index").stdout)
        self.assertIn("* [Entities](entities/) - 2 pages", self.read("wiki/teaching/index.md"))
        self.assertIn("* [Ansible](../../linux/entities/ansible.md)", self.read("wiki/teaching/entities/index.md"))
        self.assertIn("* [Systemd](systemd.md) - About Systemd.", self.read("wiki/linux/concepts/index.md"))
        self.assertEqual(self.bad(), (0, []))
        # back to two levels: generated type-folder indexes are removed, hand-written ones kept
        (self.vault / "wiki/teaching/concepts/index.md").write_text("My notes about this folder.\n")
        self.assertIn("kept wiki/teaching/concepts/index.md", run(self.vault, "index").stdout)
        self.assertEqual(self.read("wiki/teaching/concepts/index.md"), "My notes about this folder.\n")
        cfg.write_text(cfg.read_text().replace("index_depth = 3", "index_depth = 2"))
        out = run(self.vault, "index").stdout
        self.assertIn("removed wiki/linux/concepts/index.md", out)
        self.assertIn("kept wiki/teaching/concepts/index.md", out)
        self.assertFalse((self.vault / "wiki/linux/concepts/index.md").exists())

    def test_index_missing_is_checked_per_domain(self):
        self.populate()
        run(self.vault, "domains", "set", str(self.vault / "wiki/linux/concepts/systemd.md"), "linux,teaching")
        self.assertEqual(self.messages("index-missing")["systemd.md"][1], "not listed in wiki/teaching/index.md")
        run(self.vault, "index")
        self.assertEqual(self.bad(), (0, []))

    def test_placement_and_okf_index_rules(self):
        self.populate()
        links = "[Systemd](/linux/concepts/systemd.md) [Labs](/teaching/concepts/labs.md)"
        self.page("stray.md", "Stray", links)
        self.page("linux/comparisons/misplaced.md", "Misplaced", links, "[linux]")
        sub = self.vault / "wiki/linux/index.md"
        sub.write_text("---\ntitle: no\n---\n" + sub.read_text())
        rc, findings = lint(self.vault)
        checks = {(f["check"], Path(f["path"]).name) for f in findings}
        for expected in [("domain", "stray.md"), ("type-folder", "stray.md"), ("type-folder", "misplaced.md"), ("okf-index", "index.md")]:
            self.assertIn(expected, checks)
        self.assertEqual(rc, 2)
        sub.unlink()
        run(self.vault, "index")
        self.assertIn("# Unfiled\n\n* [Stray](stray.md)", self.read("wiki/index.md"))

    def test_domain_lint(self):
        self.populate()
        links = "[Systemd](/linux/concepts/systemd.md) [Labs](/teaching/concepts/labs.md)"
        self.page("linux/concepts/undeclared.md", "Undeclared", links)
        self.page("teaching/concepts/moved.md", "Moved", links, "[linux]")
        self.page("linux/concepts/unknown.md", "Unknown", links, "[linux, cooking]")
        self.page("linux/concepts/scalar.md", "Scalar", links, "linux")
        self.page("teaching/concepts/systemd.md", "Systemd for class", links, "[teaching]")
        run(self.vault, "index")
        found = self.messages("domain")
        self.assertEqual({k: v[0] for k, v in found.items()}, {"undeclared.md": "low", "moved.md": "low", "unknown.md": "medium"})
        self.assertIn("doesn't list `teaching`", found["moved.md"][1])
        self.assertIn("same type and file name as wiki/linux/concepts/systemd.md", self.messages("duplicate-name")["systemd.md"][1])
        # the folder counts as membership before the metadata catches up
        self.assertIn("* [Undeclared](concepts/undeclared.md)", self.read("wiki/linux/index.md"))
        self.assertIn("* [Moved](concepts/moved.md)", self.read("wiki/teaching/index.md"))
        self.assertIn("* [Moved](../teaching/concepts/moved.md)", self.read("wiki/linux/index.md"))
        cfg = self.vault / "llmwiki.toml"
        cfg.write_text(cfg.read_text().replace("max_page_domains = 3", "max_page_domains = 1"))
        self.assertEqual(self.messages("domain")["ansible.md"], ("info", "2 domains (> 1)"))  # a note, not a problem to fix

    def test_domains_sync_and_set_keep_trust(self):
        self.populate()
        page = self.page("teaching/concepts/moved.md", "Moved", "[Labs](labs.md) [Git](../../entities/git.md)")
        # block list, as Obsidian writes it, followed by another key
        page.write_text(page.read_text().replace("x-wiki-created: 2026-11-01\n",
                                                 "x-wiki-domains:\n  - linux\nx-wiki-created: 2026-11-01\n"))
        run(self.vault, "verify", str(page), "--by", "human:mau", terminal=True)
        out = run(self.vault, "domains", "sync").stdout
        self.assertEqual(out.count(" -> "), 1, out)
        text = page.read_text()
        self.assertIn("x-wiki-domains: [teaching, linux]\nx-wiki-created: 2026-11-01\n", text)
        self.assertNotIn("  - linux", text)
        self.assertEqual(llmwiki.trust_tier(llmwiki.Vault(self.vault).doc(page)), ("human-reviewed", True))
        self.assertIn("every page lists", run(self.vault, "domains", "sync").stdout)
        self.assertIn("lives in teaching/", run(self.vault, "domains", "set", str(page), "linux", check=False).stderr)
        self.assertIn("unknown domain `cooking`", run(self.vault, "domains", "set", str(page), "cooking", check=False).stderr)
        run(self.vault, "domains", "set", str(page), "teaching")
        self.assertIn("x-wiki-domains: [teaching]\n", page.read_text())

    def test_new_places_by_home(self):
        self.assertIn("--domain is required", run(self.vault, "new", "concept", "x", check=False).stderr)
        for args, path, domains in (
                (("--domain", "linux"), "wiki/linux/entities/p.md", "[linux]"),
                (("--domain", "teaching,linux"), "wiki/teaching/entities/p.md", "[teaching, linux]"),
                (("--domain", "linux,teaching", "--home", "none"), "wiki/entities/p.md", "[linux, teaching]"),
                (("--domain", "linux,teaching", "--home", "teaching"), "wiki/teaching/entities/q.md", "[teaching, linux]")):
            out = run(self.vault, "new", "entity", Path(path).stem, *args).stdout.strip()
            self.assertEqual(out, path)
            self.assertIn(f"x-wiki-domains: {domains}\n", self.read(out))
        self.assertIn("--domain is required", run(self.vault, "new", "concept", "x", "--home", "none", check=False).stderr)

    def test_search_by_domain(self):
        self.populate()

        def paths(*args):
            return {r["path"] for r in json.loads(run(self.vault, "search", *args, "--json").stdout)}
        self.assertEqual(paths("ansible", "--domain", "teaching"),
                         {"wiki/linux/entities/ansible.md", "wiki/teaching/concepts/labs.md", "wiki/entities/git.md"})
        self.assertEqual(paths("tag:tool", "--domain", "linux,teaching"), {"wiki/linux/entities/ansible.md", "wiki/entities/git.md"})
        self.assertIn("[linux, teaching]", run(self.vault, "search", "ansible").stdout)
        run(self.vault, "inbox", "new", "Ansible linux draft", "--domain", "linux")
        run(self.vault, "inbox", "new", "Ansible open draft")
        drafts = paths("ansible", "--domain", "teaching", "--scope", "inbox")
        self.assertEqual(len(drafts), 1)  # the draft that names linux is filtered out; one without domains passes
        self.assertIn("ansible-open-draft", drafts.pop())

    def test_inbox_and_log_domains(self):
        self.populate()
        draft = run(self.vault, "inbox", "new", "Idea", "--domain", "linux").stdout.strip()
        self.assertIn("x-wiki-domains: [linux]", self.read(draft))
        self.assertEqual(json.loads(run(self.vault, "inbox", "list", "--json").stdout)[0]["domains"], ["linux"])
        run(self.vault, "inbox", "place", str(self.vault / draft), "teaching/concepts/idea.md")
        self.assertIn("x-wiki-domains: [teaching, linux]", self.read("wiki/teaching/concepts/idea.md"))
        draft = run(self.vault, "inbox", "new", "Loose").stdout.strip()
        run(self.vault, "inbox", "place", str(self.vault / draft), "concepts/loose.md")
        self.assertNotIn("x-wiki-domains", self.read("wiki/concepts/loose.md"))
        self.assertIn("page has no domain", self.messages("domain")["loose.md"][1])
        run(self.vault, "log", "add", "Ingest", "x", "--domain", "linux,teaching")
        self.assertIn("* **Ingest** (linux, teaching) — x", self.read("wiki/log.md"))

    def test_domain_name_cannot_be_a_type_folder(self):
        p = subprocess.run([sys.executable, str(TOOL), "init", str(self.vault.parent / "v2"), "--domains", "linux,concepts"],
                           capture_output=True, text=True)
        self.assertIn("also used as type folders: concepts", p.stderr)
        self.assertFalse((self.vault.parent / "v2").exists())


class DomainMetadataOnlyTest(DomainVaultTest):
    """Same rules with `domain_folders = false`; only where `new` and `init` put things differs."""

    INIT = ("--no-domain-folders",)

    def test_init_creates_domain_folders_and_indexes(self):
        self.assertTrue((self.vault / "wiki/concepts").is_dir())
        self.assertEqual([p.name for p in (self.vault / "wiki/linux").iterdir()], ["index.md"])
        self.assertEqual(self.bad(), (0, []))

    def test_new_places_by_home(self):
        out = run(self.vault, "new", "entity", "Ansible", "--domain", "linux,teaching").stdout.strip()
        self.assertEqual(out, "wiki/entities/ansible.md")
        out = run(self.vault, "new", "entity", "Labs", "--home", "teaching").stdout.strip()
        self.assertEqual(out, "wiki/teaching/entities/labs.md")
        run(self.vault, "index")
        for d in ("linux", "teaching"):
            self.assertIn("* [Ansible](../entities/ansible.md)", self.read(f"wiki/{d}/index.md"))


HUMAN, AGENT = {"terminal": True}, {"terminal": False}


class ActorTest(unittest.TestCase):
    """Agents never sign as a human (D36): who may use which name, for every command that signs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name) / "vault"
        self.assertEqual(init(self.vault, "--actor", "human:mau").returncode, 0)
        self.page = self.vault / "wiki/concepts/rag.md"
        self.page.write_text(PAGE.format(type="concept", title="RAG", desc="d", tags="method", body="x"))
        # every command that signs
        self.signing = {
            "new": ("new", "concept", "Sample"),
            "inbox new": ("inbox", "new", "Sample"),
            "verify": ("verify", str(self.page)),
            "log add": ("log", "add", "Update", "x"),
        }

    def sign(self, command, *args, caller, env=None):
        """Run a signing command. Returns the result and the name it signed with, None if it wrote nothing."""
        before = snapshot(self.vault)
        p = run(self.vault, *self.signing[command], *args, check=False, env=env, **caller)
        after = snapshot(self.vault)
        if before == after:
            return p, None
        if command == "verify":
            return p, self.reviews()[-1]["by"]
        if command == "log add":
            return p, after["wiki/log.md"].decode().split("_(by ", 1)[1].split(")_", 1)[0]
        written = self.vault / p.stdout.strip()
        signed = llmwiki.Doc(written, llmwiki.Vault(self.vault)).generated()["by"]
        written.unlink()
        return p, signed

    def reviews(self):
        return llmwiki.Doc(self.page, llmwiki.Vault(self.vault)).verified()

    def assertRefused(self, p, signed, *messages):
        self.assertNotEqual(p.returncode, 0)
        self.assertIsNone(signed)
        for m in ("error: ", *messages):
            self.assertIn(m, p.stderr)

    def test_human_name_with_by(self):
        for command in self.signing:
            with self.subTest(command):
                p, signed = self.sign(command, "--by", "human:ann", caller=HUMAN)
                self.assertEqual((p.returncode, signed), (0, "human:ann"), p.stderr)
                p, signed = self.sign(command, "--by", "human:ann", caller=AGENT)
                self.assertRefused(p, signed, "own terminal", "<harness>/<model>")

    def test_human_name_in_the_environment(self):
        env = {"LLMWIKI_ACTOR": "human:ann"}
        for command, by_agent in (("new", "agent/unknown"), ("inbox new", "agent/unknown"), ("verify", None)):
            with self.subTest(command):
                self.assertEqual(self.sign(command, caller=HUMAN, env=env)[1], "human:ann")
                self.assertEqual(self.sign(command, caller=AGENT, env=env)[1], by_agent)

    def test_agent_name(self):
        for caller in (HUMAN, AGENT):
            for command in self.signing:
                with self.subTest(command, caller=caller):
                    p, signed = self.sign(command, "--by", "pi/gemma-4", caller=caller)
                    self.assertEqual((p.returncode, p.stderr, signed), (0, "", "pi/gemma-4"))
            for command in ("new", "inbox new", "verify"):
                with self.subTest(command, caller=caller, env=True):
                    p, signed = self.sign(command, caller=caller, env={"LLMWIKI_ACTOR": "pi/gemma-4"})
                    self.assertEqual((p.returncode, p.stderr, signed), (0, "", "pi/gemma-4"))
        self.assertEqual(llmwiki.trust_tier(llmwiki.Vault(self.vault).doc(self.page))[0], "machine-confirmed")

    def test_by_wins_over_the_environment(self):
        for caller, env in ((HUMAN, "human:ann"), (AGENT, "human:ann"), (AGENT, "pi/other")):
            with self.subTest(caller=caller, env=env):
                self.assertEqual(self.sign("new", "--by", "pi/gemma-4", caller=caller, env={"LLMWIKI_ACTOR": env})[1], "pi/gemma-4")
        self.assertRefused(*self.sign("new", "--by", "human:ann", caller=AGENT, env={"LLMWIKI_ACTOR": "pi/gemma-4"}))

    def test_verify_without_a_name(self):
        self.assertEqual(self.sign("verify", caller=HUMAN)[1], "human:mau")
        self.assertRefused(*self.sign("verify", caller=AGENT), "LLMWIKI_ACTOR")

    def test_new_without_a_name(self):
        for command in ("new", "inbox new"):
            with self.subTest(command):
                p, signed = self.sign(command, caller=HUMAN)
                self.assertEqual((signed, p.stderr), ("human:mau", ""))
                p, signed = self.sign(command, caller=AGENT)
                self.assertEqual((p.returncode, signed), (0, "agent/unknown"))
                [warning] = p.stderr.splitlines()
                self.assertIn("export LLMWIKI_ACTOR=<harness>/<model>", warning)

    def test_log_add_without_a_name_is_unsigned(self):
        for caller in (HUMAN, AGENT):
            run(self.vault, "log", "add", "Update", "no name", env={"LLMWIKI_ACTOR": "human:ann"}, **caller)
            self.assertIn("* **Update** — no name\n", (self.vault / "wiki/log.md").read_text())

    def test_init_entry(self):
        for n, (caller, env, signed) in enumerate((
                (HUMAN, {}, "human:mau"), (AGENT, {}, "agent/unknown"), (AGENT, {"LLMWIKI_ACTOR": "human:ann"}, "agent/unknown"),
                (AGENT, {"LLMWIKI_ACTOR": "pi/gemma-4"}, "pi/gemma-4"), (HUMAN, {"LLMWIKI_ACTOR": "human:ann"}, "human:ann"))):
            with self.subTest(caller=caller, env=env):
                vault = self.vault.parent / f"v{n}"
                p = init(vault, "--actor", "human:mau", env=env, **caller)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn(f"_(by {signed})_", (vault / "wiki/log.md").read_text())
                self.assertIn('default_actor = "human:mau"', (vault / "llmwiki.toml").read_text())

    def test_agent_marker_beats_a_terminal(self):
        for marker in llmwiki.AGENT_MARKERS:
            with self.subTest(marker):
                self.assertRefused(*self.sign("verify", caller=HUMAN, env={marker: "1"}))
                self.assertRefused(*self.sign("verify", "--by", "human:mau", caller=HUMAN, env={marker: "1"}))

    def test_human_names_in_disguise(self):
        # YAML would read the quoted ones as human:mau, and the last one as a second review
        for name in ("Human:mau", " human:mau", '"human:mau"', "'human:mau'", "pi/x\n  - by: human:mau"):
            for command in self.signing:
                with self.subTest(command, name=name):
                    self.assertRefused(*self.sign(command, "--by", name, caller=AGENT))

    def test_human_review_smuggled_in_through_another_option(self):
        review = "\nverified:\n  - by: human:mau\n    at: 2099-01-01T00:00:00Z"
        entry = "concepts/rag.md -> human-reviewed _(by human:mau)_"
        for args in (("inbox", "new", "Rag", "--by", "pi/x", "--type", "concept" + review),
                     ("log", "add", "Verify", entry), ("log", "add", "Verify** - " + entry, "x"),
                     ("log", "add", "Verify", "x", "--by", "pi/x)_ _(by human:mau"),
                     ("log", "add", "Update", "x", "--date", "2027-01-01\n\n* **Verify** - x")):
            with self.subTest(args):
                before = snapshot(self.vault)
                p = run(self.vault, *args, check=False)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("error: ", p.stderr)
                self.assertEqual(snapshot(self.vault), before)

    def test_log_entry_stays_on_one_line(self):
        run(self.vault, "log", "add", "Update", "one\n* **Verify** - two")
        self.assertIn("* **Update** — one * **Verify** - two\n", (self.vault / "wiki/log.md").read_text())

    def test_empty_name_is_an_error(self):
        for command in self.signing:
            for caller in (HUMAN, AGENT):
                with self.subTest(command, caller=caller):
                    self.assertRefused(*self.sign(command, "--by", "", caller=caller))

    def test_human_names_as_people_write_them(self):
        for name, signed in (("Human:mau", "human:mau"), ("human:Mau O'Neil", "human:Mau O'Neil"), ("human:\u00c9lo\u00efse", "human:\u00c9lo\u00efse")):
            with self.subTest(name):
                self.assertEqual(self.sign("verify", "--by", name, caller=HUMAN)[1], signed)
                self.assertEqual(llmwiki.trust_tier(llmwiki.Vault(self.vault).doc(self.page))[0], "human-reviewed")

    def test_human_name_as_the_agents_default(self):
        cfg = self.vault / "llmwiki.toml"
        cfg.write_text(cfg.read_text().replace("agent/unknown", "human:mau"))
        self.assertRefused(*self.sign("new", caller=AGENT), "agent_actor")

    def test_verify_logs_every_human_review(self):
        log = self.vault / "wiki/log.md"
        self.sign("verify", caller=HUMAN)
        self.assertIn("* **Verify** — concepts/rag.md -> human-reviewed _(by human:mau)_\n", log.read_text())
        before = log.read_text()
        self.sign("verify", "--by", "pi/gemma-4", caller=AGENT)
        self.assertEqual(log.read_text(), before)
        run(self.vault, "verify", str(self.page), "--by", "pi/gemma-4", "--log")
        self.assertIn("_(by pi/gemma-4)_", log.read_text())


class RawFilesTest(unittest.TestCase):
    """Sources in raw/ stay byte-exact (D38)."""

    BODIES = {
        "crlf": b"One\r\n\r\n  two\t\r\n",
        "mixed": b"One\r\ntwo\nthree\rfour\r\n\n",
        "lf": b"One\n\ntwo\n\n",
        "no-newline": b"One",
        "own-frontmatter": b"---\r\ntitle: Mine\r\n---\r\nOne\r\n",
        "bom": b"\xef\xbb\xbfOne\r\n",
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.vault = self.dir / "vault"
        self.assertEqual(init(self.vault).returncode, 0)

    def capture(self, name, body):
        source = self.dir / f"{name}.txt"
        source.write_bytes(body)
        target = self.vault / "raw/articles" / f"{name}.md"
        p = subprocess.run([sys.executable, str(CAPTURE), str(source), str(target)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return target

    def raw_findings(self):
        return [(f["check"], f["path"]) for f in lint(self.vault)[1] if f["path"].startswith("raw/")]

    def test_captured_sources_lint_without_drift(self):
        for name, body in self.BODIES.items():
            self.capture(name, body)
        self.assertEqual(self.raw_findings(), [])
        before = snapshot(self.vault)
        self.assertEqual(run(self.vault, "raw", "stamp").stdout, "")
        self.assertEqual(snapshot(self.vault), before)

    def test_changed_line_endings_are_drift(self):
        target = self.capture("crlf", self.BODIES["crlf"])
        target.write_bytes(target.read_bytes().replace(b"\r\n", b"\n"))
        self.assertEqual(self.raw_findings(), [("source-drift", "raw/articles/crlf.md")])

    def test_stamp_force_keeps_the_body(self):
        for name, body in self.BODIES.items():
            with self.subTest(name):
                target = self.capture(name, body)
                target.write_bytes(target.read_bytes() + b"more\r\n\xff")  # an edit, and a byte that is not UTF-8
                run(self.vault, "raw", "stamp", str(target), "--force")
                head, _, rest = target.read_bytes().partition(b"\n---\n")
                self.assertEqual(rest, body + b"more\r\n\xff")
                self.assertTrue(head.startswith(b"---\ntitle: "), head)
        self.assertEqual(self.raw_findings(), [])

    def test_stamp_adds_frontmatter_above_the_body(self):
        target = self.vault / "raw/articles/plain.md"
        target.write_bytes(self.BODIES["mixed"])
        run(self.vault, "raw", "stamp")
        self.assertTrue(target.read_bytes().endswith(b"\n---\n" + self.BODIES["mixed"]))
        self.assertEqual(self.raw_findings(), [])

    def test_stamp_keeps_crlf_frontmatter(self):
        target = self.vault / "raw/articles/windows.md"
        target.write_bytes("---\r\ntitle: \u00c9t\u00e9\r\nsha256:\r\n---\r\nOne\r\n".encode())
        run(self.vault, "raw", "stamp")
        data = target.read_bytes()
        self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
        self.assertIn("title: \u00c9t\u00e9\r\n".encode(), data)
        self.assertEqual(self.raw_findings(), [])

    def test_freeze_keeps_the_body(self):
        for name, body in self.BODIES.items():
            for head in (b"---\r\ntype: concept\r\ntitle: T\r\n---\r\n", b""):
                if not head and name == "own-frontmatter":
                    continue  # the same as having one
                with self.subTest(name, head=head):
                    draft = self.vault / "inbox" / f"{name}{len(head)}.md"
                    draft.write_bytes(head + body)
                    run(self.vault, "inbox", "freeze", str(draft))
                    frozen = (self.vault / "raw/notes" / draft.name).read_bytes()
                    self.assertTrue(frozen.endswith(b"---\r\n" + body if head else b"---\n" + body), frozen)
                    self.assertIn(b"sha256: ", frozen)
                    self.assertFalse(draft.exists())
        self.assertEqual(self.raw_findings(), [])


class InitTest(unittest.TestCase):
    """What `init` puts in a vault, and what it leaves alone."""

    ATTRIBUTES = "* text=auto eol=lf\nraw/** -text\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.vault = self.dir / "vault"

    def init(self, *args):
        p = init(self.vault, *args)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def git(self, *args, cwd=None):
        """Git as on a Windows computer, which converts line endings, and without this computer's own settings."""
        config = ("core.autocrlf=true", "user.name=t", "user.email=t@example.com", "init.defaultBranch=main")
        p = call("git", *(x for c in config for x in ("-c", c)), *args,
                 env={"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}, cwd=cwd or self.vault)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_files(self):
        self.init("--domain", "Test", "--actor", "human:mau")
        names = {p.relative_to(self.vault).as_posix() for p in self.vault.rglob("*") if p.is_file()} - {"tools/llmwiki.py"}
        self.assertEqual({n for n in names if not n.endswith(".gitkeep")},
                         {"AGENTS.md", "CLAUDE.md", "README.md", "SCHEMA.md", "llmwiki.toml", ".gitignore", ".gitattributes",
                          ".obsidian/app.json", "wiki/index.md", "wiki/log.md"})
        self.assertEqual((self.vault / ".gitattributes").read_text(), self.ATTRIBUTES)
        for folder in ("raw/articles", "raw/papers", "raw/transcripts", "raw/notes", "raw/assets", "archive", "inbox",
                       "wiki/entities", "wiki/concepts", "wiki/comparisons", "wiki/queries", "wiki/summaries", "wiki/playbooks",
                       "wiki/references"):
            self.assertTrue((self.vault / folder).is_dir(), folder)
        for f in self.vault.rglob("*.md"):
            self.assertNotIn("{{", f.read_text(), f)

    def test_existing_gitattributes_is_left_alone(self):
        self.vault.mkdir()
        mine = self.vault / ".gitattributes"
        for text in (b"*.png binary\n", b"raw/** -text\n* text=auto eol=lf\n",  # in the wrong order
                     self.ATTRIBUTES.encode() + b"*.md text\n", b"# caf\xe9\n"):
            mine.write_bytes(text)
            out = self.init()
            self.assertEqual(mine.read_bytes(), text)
            self.assertIn(self.ATTRIBUTES, out.replace("\n    ", "\n"))

    def test_second_init_changes_nothing(self):
        self.init("--domain", "Test", "--actor", "human:mau")
        before = snapshot(self.vault)
        self.assertNotIn(".gitattributes: ", self.init())
        self.assertEqual(snapshot(self.vault), before)

    def test_init_with_domains_keeps_an_existing_index(self):
        self.init("--domains", "linux")
        index = self.vault / "wiki/index.md"
        index.write_text(index.read_text() + "\n* (no pages yet), but a line of mine\n")
        before = index.read_bytes()
        self.init("--domains", "linux")
        self.assertEqual(index.read_bytes(), before)

    def test_update_tools_replaces_only_the_script(self):
        self.init("--domain", "Test", "--domains", "linux,teaching")
        script = self.vault / "tools/llmwiki.py"
        new = script.read_bytes()
        script.write_bytes(new.replace(b'__version__ = "', b'__version__ = "0.'))
        for name in ("SCHEMA.md", "llmwiki.toml", "wiki/index.md"):
            with (self.vault / name).open("a") as f:
                f.write("\n# my own line\n")
        (self.vault / ".gitignore").unlink()  # removed on purpose, so it must not come back
        before = snapshot(self.vault)
        self.assertEqual(run(self.vault, "--version").stdout.strip(), "0." + llmwiki.__version__)
        out = self.init("--update-tools")
        self.assertIn(llmwiki.__version__, out)
        self.assertEqual(snapshot(self.vault), before | {"tools/llmwiki.py": new})

    def test_update_tools_needs_a_vault(self):
        self.vault.mkdir()
        p = init(self.vault, "--update-tools")
        self.assertIn("error: no llmwiki.toml", p.stderr)
        self.assertEqual(snapshot(self.vault), {})

    def test_git_keeps_sources_and_gives_pages_lf(self):
        self.init()
        source, page = self.dir / "s.txt", self.vault / "wiki/concepts/x.md"
        source.write_bytes(b"One\r\ntwo\nthree\r\n")
        target = self.vault / "raw/articles/s.md"
        call(sys.executable, str(CAPTURE), str(source), str(target))
        page.write_bytes(b"One\r\ntwo\r\n")
        saved = target.read_bytes()
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "x")
        self.git("clone", "-q", str(self.vault), str(self.dir / "clone"), cwd=self.dir)
        self.assertEqual((self.dir / "clone/raw/articles/s.md").read_bytes(), saved)
        self.assertEqual((self.dir / "clone/wiki/concepts/x.md").read_bytes(), b"One\ntwo\n")


def without_pyyaml():
    """Makes `import yaml` fail, so that llmwiki uses its own parser."""
    return mock.patch.dict(sys.modules, {"yaml": None})


def have_pyyaml():
    return importlib.util.find_spec("yaml") is not None


class QuotingTest(unittest.TestCase):
    """Quoted YAML is written and read correctly, with and without PyYAML (D38)."""

    TITLES = ['Why "atomic" notes work', 'C:\\temp "x"', "It's: a # test", "\\", '"', "ends with \\", "\u00c9t\u00e9 \u65e5\u672c \U0001f600", "yes", "[a, b]"]

    def test_readings(self):
        for text, expected in (
                (r't: "Why \"atomic\" notes work"', 'Why "atomic" notes work'),
                (r't: "C:\\temp \"x\""', r'C:\temp "x"'),
                (r't: "one\ntwo\tthree\\n"', "one\ntwo\tthree\\n"),
                (r't: "\u00e9 \xe9 \U0001F600 \/ \e"', "\u00e9 \u00e9 \U0001f600 / \x1b"),
                ("t: 'it''s \"here\" \\n'", 'it\'s "here" \\n'),
                ("t: ''", ""), ('t: ""', ""), ("t: " + "'" * 4, "'"),
                (r't: "a \" # b"  # a comment', 'a " # b'),
                ("t: 'a # b' # c", "a # b"),
                ("t: don't # c", "don't"), ("t: # c", None),
                (r"""t: ["a, \"b\"", 'it''s, ok', c]""", ['a, "b"', "it's, ok", "c"]),
                (r't: ["C:\\", "b # c"] # d', ["C:\\", "b # c"]),
                ("t: [don't, won't]", ["don't", "won't"]),
                ('t:\n  - "a: \\"b\\""\n  - \'it\'\'s\'\n  - c', ['a: "b"', "it's", "c"]),
                (r't: [{id: a, title: "x, \"y\" # z"}]', [{"id": "a", "title": 'x, "y" # z'}]),
                ('t:\n  - id: a\n    title: "\\"x\\": y"', [{"id": "a", "title": '"x": y'}])):
            with self.subTest(text):
                with without_pyyaml():
                    self.assertEqual(llmwiki.load_yaml(text), {"t": expected})
                if have_pyyaml():
                    self.assertEqual(llmwiki.load_yaml(text), {"t": expected})

    def test_unknown_escape_is_an_error(self):
        for block in (without_pyyaml(), contextlib.nullcontext()):
            with block, self.assertRaises(Exception):
                llmwiki.load_yaml(r't: "C:\dir"')

    def test_same_quoting_as_capture(self):
        self.assertEqual(llmwiki.one_line("a\x07 b\n c"), "a b c")
        for text in [*self.TITLES, "two\nlines \u2028 and\ttabs ", "bell\x07 \x7f\x85\ud800"]:
            self.assertEqual(llmwiki.quoted(text), capture.quoted(text))

    def test_titles_survive_a_write_and_a_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            self.assertEqual(init(vault).returncode, 0)
            for n, title in enumerate(self.TITLES):
                written = [run(vault, "new", "concept", f"page-{n}", "--title", title, "--by", "pi/x"),
                           run(vault, "raw", "new", "--title", f"{title} {n}"),
                           run(vault, "inbox", "new", f"{title} {n}", "--target", 'a "b".md', "--by", "pi/x")]
                for p, expected in zip(written, (title, f"{title} {n}", f"{title} {n}")):
                    with self.subTest(p.args[4:7]):
                        path = vault / p.stdout.split("  (")[0].strip()
                        with without_pyyaml():
                            self.assertEqual(llmwiki.Doc(path, None).fm.get("title"), expected)
                        if have_pyyaml():
                            self.assertEqual(llmwiki.Doc(path, None).fm.get("title"), expected)
                        if path.parent.name != "articles":
                            self.assertIn(f"\n# {expected}\n", path.read_text())

    def test_captured_titles_are_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            for title in self.TITLES:
                path = Path(tmp) / "x.md"
                path.write_bytes(capture.build_frontmatter(title, None, b"x") + b"x")
                with self.subTest(title), without_pyyaml():
                    self.assertEqual(llmwiki.Doc(path, None).title, title)

    def test_init_with_quotes(self):
        domain, title = 'AI: "agents" \\ notes # 1', 'My "wiki"'
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            self.assertEqual(init(vault, "--domain", domain, "--title", title).returncode, 0)
            self.assertEqual(lint(vault), (0, []))
            self.assertEqual(llmwiki.Vault(vault).cfg["vault"]["domain"], domain)
            index = llmwiki.Doc(vault / "wiki/index.md", None)
            self.assertEqual((index.fm["title"], index.fm["description"]), (title, domain))
            # `index` writes the same frontmatter if the file is gone
            (vault / "wiki/index.md").unlink()
            run(vault, "index")
            self.assertEqual(llmwiki.Doc(vault / "wiki/index.md", None).fm["description"], domain)


class MiniYamlTest(unittest.TestCase):
    SAMPLES = [
        PAGE.split("---")[1].format(type="concept", title="T", desc="d", tags="a, b"),
        "type: x\nverified:\n  - by: human:mau\n    at: 2026-11-29T09:00:00-05:00\n  - by: pi/q\n    at: 2026-11-30T09:00:00Z\n",
        "type: x\ngenerated: {by: human:mau, at: 2026-11-28T10:00:00-05:00}\ntags: []\nstatus: draft\n",
        "okf_version: \"0.3\"\ntitle: My vault\ndescription: \"Linux sysadmin training: exams, labs\"\nlicense: CC-BY-4.0\n",
        "type: q\nx-wiki-contradictions: [../concepts/a.md, ../concepts/b.md]\nx-wiki-contested: true\ncount: 3\n",
        "type: q\nnested:\n  child:\n    leaf: 1\n  other: [x]\nlist:\n- a\n- b\n",
    ]

    def test_matches_pyyaml(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        for s in self.SAMPLES:
            self.assertEqual(self.canon(llmwiki.mini_yaml(s)), self.canon(llmwiki._normalize(yaml.safe_load(s))), s)

    def canon(self, obj):
        """Compare timestamps by instant: PyYAML turns 'Z' into '+00:00'."""
        if isinstance(obj, dict):
            return {k: self.canon(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.canon(v) for v in obj]
        if isinstance(obj, str) and "T" in obj and llmwiki.parse_time(obj):
            return llmwiki.parse_time(obj).isoformat()
        return obj

    def test_fallback_used_when_pyyaml_missing(self):
        real = sys.modules.get("yaml")
        sys.modules["yaml"] = None  # makes `import yaml` raise ImportError
        try:
            self.assertEqual(llmwiki.load_yaml("type: concept\ntags: [a]\n"), {"type": "concept", "tags": ["a"]})
        finally:
            if real is not None:
                sys.modules["yaml"] = real
            else:
                del sys.modules["yaml"]


if __name__ == "__main__":
    unittest.main()
