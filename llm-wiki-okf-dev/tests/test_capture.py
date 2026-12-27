"""End-to-end tests for tools/capture.py. Stdlib unittest, no network: a stand-in `defuddle` is put on PATH.

    python3 -m unittest discover -s llm-wiki-okf-dev/tests -v
"""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # fork repository root
TOOL = ROOT / "optional-skills" / "research" / "llm-wiki-okf" / "tools" / "capture.py"


# Answers each call with the next reply in replies.json and records the arguments it was given.
FAKE_DEFUDDLE = """#!{python}
import json, pathlib, sys
here = pathlib.Path(__file__).parent
replies = json.loads((here / "replies.json").read_text())
calls = json.loads((here / "calls.json").read_text())
code, out, err = replies[len(calls)]
(here / "calls.json").write_text(json.dumps(calls + [sys.argv[1:]]))
sys.stdout.buffer.write(out.encode("utf-8"))
sys.stderr.write(err)
sys.exit(code)
"""


def page(content, title="A page"):
    """What `defuddle parse <url> --md --json` prints for a page."""
    return 0, json.dumps({"content": content, "title": title, "author": "Ann", "published": "2020-01-02"},
                         ensure_ascii=False, indent=2) + "\n", ""


class CaptureTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.wiki = self.dir / "wiki"
        (self.wiki / "raw").mkdir(parents=True)
        self.bin = self.dir / "bin"
        self.bin.mkdir()

    def capture(self, *args):
        return subprocess.run([sys.executable, str(TOOL), *map(str, args)], cwd=self.wiki, encoding="utf-8",
                              capture_output=True, check=False, env={**os.environ, "PATH": str(self.bin)})

    def defuddle(self, *replies):
        """Install the stand-in with these replies, one per expected call."""
        (self.bin / "replies.json").write_text(json.dumps(replies))
        (self.bin / "calls.json").write_text("[]")
        exe = self.bin / "defuddle"
        exe.write_text(FAKE_DEFUDDLE.replace("{python}", sys.executable))
        exe.chmod(0o755)

    def defuddle_calls(self):
        return json.loads((self.bin / "calls.json").read_text())

    def assertFailed(self, p, *messages):
        """A clear one-line error, a non-zero exit, and nothing new in the wiki."""
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertTrue(p.stderr.startswith("error: "), p.stderr)
        for m in messages:
            self.assertIn(m, p.stderr)
        self.assertEqual(p.stdout, "")
        self.assertEqual([x.name for x in self.wiki.rglob("*")], ["raw"])

    def raw_files(self):
        return [p for p in (self.wiki / "raw").rglob("*") if p.is_file()]


class LocalFileTest(CaptureTest):
    def test_body_is_copied_byte_for_byte_below_the_frontmatter(self):
        source = self.dir / "notes.md"
        source.write_bytes(b"alpha\n\n\n  beta\t\n\n")

        p = self.capture(source, "raw/articles/notes.md")

        self.assertEqual(p.returncode, 0, p.stderr)
        today = dt.date.today().isoformat()
        # sha256 of the literal above, from `sha256sum`
        digest = "e6e3e5abe26d0425f2d3f77c8e3a23c8264730a5c10dd5b22217fbb0f678c67a"
        self.assertEqual((self.wiki / "raw/articles/notes.md").read_bytes(),
                         f'---\ntitle: "notes.md"\ningested: {today}\nsha256: {digest}\n---\n'.encode()
                         + b"alpha\n\n\n  beta\t\n\n")

    def test_files_that_are_not_utf8_text_are_refused(self):
        cases = {
            "paper.pdf": (b"%PDF-1.4\nplain ascii", "is a PDF"),
            "image.md": (b"ab\x00cd", "is not UTF-8 text"),
            "latin1.txt": (b"caf\xe9", "is not UTF-8 text"),
            "empty.md": (b" \n", "is empty"),
        }
        for name, (data, reason) in cases.items():
            with self.subTest(name=name):
                (self.dir / name).write_bytes(data)
                self.assertFailed(self.capture(self.dir / name, "raw/articles/x.md"), name, reason)

    def test_missing_file_is_refused(self):
        self.assertFailed(self.capture(self.dir / "nope.md", "raw/articles/x.md"), "nope.md")


class WebPageTest(CaptureTest):
    URL = "https://example.com/post?a=1&b=2"

    def test_page_is_saved_with_title_url_and_the_exact_body(self):
        self.defuddle(page("Caf\u00e9 \U0001f389\r\n\n\n  [x](https://example.com/y)  ", title="Coffee"))

        p = self.capture(self.URL, "raw/articles/coffee.md")

        self.assertEqual(p.returncode, 0, p.stderr)
        body = b"Caf\xc3\xa9 \xf0\x9f\x8e\x89\r\n\n\n  [x](https://example.com/y)  "
        today = dt.date.today().isoformat()
        digest = "863b6c56cfb7b0cc0b4fe56e5afb5575a5fd8f169a167961177f4620c0d1b57f"
        self.assertEqual((self.wiki / "raw/articles/coffee.md").read_bytes(),
                         f'---\ntitle: "Coffee"\nsource_url: "{self.URL}"\ningested: {today}\nsha256: {digest}\n---\n'
                         .encode() + body)
        self.assertEqual(self.defuddle_calls(), [["parse", self.URL, "--md", "--json"]])

    def test_titles_are_kept_as_one_quoted_yaml_line(self):
        cases = {
            """He said "hi" $(touch pwned) `id` it's: #1""": r"""He said \"hi\" $(touch pwned) `id` it's: #1""",
            r"C:\new": r"C:\\new",
            "Line one\nsha256: 0\n---\u2028end": "Line one sha256: 0 --- end",
            "bell\x07 and del\x7f": "bell and del",
            "Caf\u00e9 \U0001f389": "Caf\u00e9 \U0001f389",
        }
        for i, (title, quoted) in enumerate(cases.items()):
            with self.subTest(title=title):
                self.defuddle(page("text", title=title))
                p = self.capture(self.URL, f"raw/articles/{i}.md")
                self.assertEqual(p.returncode, 0, p.stderr)
                lines = (self.wiki / f"raw/articles/{i}.md").read_text(encoding="utf-8").split("\n")
                self.assertEqual(lines[1], f'title: "{quoted}"')
        self.assertFalse((self.wiki / "pwned").exists())

    def test_a_failed_fetch_is_retried_once_with_a_browser_user_agent(self):
        self.defuddle((1, "", "Error: Failed to fetch: 403 Forbidden\n"), page("text"))

        p = self.capture(self.URL, "raw/articles/x.md")

        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.wiki / "raw/articles/x.md").read_bytes().endswith(b"---\ntext"))
        first, second = self.defuddle_calls()
        self.assertEqual(second[:-1], first + ["-u"])
        self.assertRegex(second[-1], r"^Mozilla/5\.0 .*Chrome/")

    def test_a_page_that_fails_twice_leaves_no_file(self):
        failed = (1, "", f"Error: No content could be extracted from {self.URL}\n")
        self.defuddle(failed, failed)
        self.assertFailed(self.capture(self.URL, "raw/articles/x.md"), "No content could be extracted", "save or paste")
        self.assertEqual(len(self.defuddle_calls()), 2)

    def test_a_failure_without_a_message_names_the_exit_code(self):
        self.defuddle((3, "", ""), (3, "", ""))
        self.assertFailed(self.capture(self.URL, "raw/articles/x.md"), "defuddle exited with code 3")

    def test_unusable_output_leaves_no_file(self):
        for reply in ((0, "not json", ""), (0, "[]", ""), page(" \n"), page(None)):
            with self.subTest(reply=reply):
                self.defuddle(reply, reply)
                self.assertFailed(self.capture(self.URL, "raw/articles/x.md"), self.URL)

    def test_missing_defuddle_names_the_install_command(self):
        self.assertFailed(self.capture(self.URL, "raw/articles/x.md"), "npm install -g defuddle@0.19.13")

    def test_a_page_without_a_title_is_named_after_its_url(self):
        self.defuddle(page("text", title=""))
        self.assertEqual(self.capture(self.URL, "raw/articles/x.md").returncode, 0)
        self.assertIn(f'title: "{self.URL}"\n', (self.wiki / "raw/articles/x.md").read_text())

    def test_half_an_emoji_in_the_page_does_not_stop_the_capture(self):
        self.defuddle((0, '{"title": "t", "content": "a\\ud83cb"}', ""))
        self.assertEqual(self.capture(self.URL, "raw/articles/x.md").returncode, 0)
        self.assertTrue((self.wiki / "raw/articles/x.md").read_bytes().endswith(b"---\na?b"))

    def test_url_scheme_may_be_upper_case(self):
        self.defuddle(page("text"))
        self.assertEqual(self.capture("HTTPS://example.com/A", "raw/articles/x.md").returncode, 0)
        self.assertEqual(self.defuddle_calls()[0][1], "https://example.com/A")


class ExistingFileTest(CaptureTest):
    URL = "https://example.com/post"

    def setUp(self):
        super().setUp()
        self.target = self.wiki / "raw/articles/x.md"
        self.defuddle(page("one\r\ntwo"))
        self.capture(self.URL, "raw/articles/x.md")
        # An older capture: the date must survive a check.
        self.target.write_bytes(self.target.read_bytes().replace(dt.date.today().isoformat().encode(), b"2020-01-02"))
        self.before = self.target.read_bytes()

    def test_same_body_is_reported_unchanged_and_not_written(self):
        self.defuddle(page("one\r\ntwo", title="New title"))
        p = self.capture(self.URL, "raw/articles/x.md")
        self.assertEqual((p.returncode, p.stdout.split(":")[0]), (0, "unchanged"))
        self.assertEqual(self.target.read_bytes(), self.before)

    def test_different_body_is_reported_changed_and_not_written(self):
        self.defuddle(page("one\ntwo"))
        p = self.capture(self.URL, "raw/articles/x.md")
        self.assertEqual((p.returncode, p.stdout.split(":")[0]), (0, "changed"))
        self.assertIn("--replace", p.stdout)
        self.assertEqual(self.target.read_bytes(), self.before)

    def test_replace_overwrites(self):
        self.defuddle(page("three"))
        p = self.capture(self.URL, "raw/articles/x.md", "--replace")
        self.assertEqual((p.returncode, p.stdout.split(":")[0]), (0, "saved"))
        self.assertTrue(self.target.read_bytes().endswith(b"---\nthree"))
        self.assertEqual(self.raw_files(), [self.target])

    def test_failed_replace_keeps_the_old_file(self):
        self.defuddle((1, "", "Error: no\n"), (1, "", "Error: no\n"))
        self.assertEqual(self.capture(self.URL, "raw/articles/x.md", "--replace").returncode, 1)
        self.assertEqual(self.target.read_bytes(), self.before)

    def test_local_file_with_its_own_frontmatter(self):
        source = self.dir / "own.md"
        source.write_bytes(b"---\ntitle: Mine\n---\nbody\n")
        self.assertEqual(self.capture(source, "raw/articles/own.md").stdout.split(":")[0], "saved")
        self.assertTrue((self.wiki / "raw/articles/own.md").read_bytes().endswith(b"---\n" + source.read_bytes()))
        self.assertEqual(self.capture(source, "raw/articles/own.md").stdout.split(":")[0], "unchanged")

    def test_a_file_saved_straight_into_raw_can_be_given_its_frontmatter(self):
        self.target.write_bytes(b"saved by hand\n")
        p = self.capture(self.target, self.target)
        self.assertEqual(p.stdout.split(":")[0], "unchanged")
        self.assertIn("no frontmatter", p.stdout)
        self.assertEqual(self.target.read_bytes(), b"saved by hand\n")

        self.assertEqual(self.capture(self.target, self.target, "--replace").returncode, 0)
        self.assertRegex(self.target.read_bytes(), rb"(?s)\A---\ntitle: .*\nsha256: \w{64}\n---\nsaved by hand\n\Z")

    def test_a_captured_file_given_as_its_own_source_is_unchanged(self):
        p = self.capture(self.target, self.target)
        self.assertRegex(p.stdout, r"\Aunchanged: .*nothing written\n\Z")


class TargetTest(CaptureTest):
    def setUp(self):
        super().setUp()
        self.source = self.dir / "a.md"
        self.source.write_text("text")

    def test_only_markdown_files_inside_an_existing_raw_folder_are_written(self):
        for target in ("concepts/x.md", "raw/../x.md", "raw/articles/x.txt", "sub/raw/articles/x.md", "raw"):
            with self.subTest(target=target):
                self.assertFailed(self.capture(self.source, target, "--replace"), "raw/")

    def test_absolute_target_works_from_any_folder(self):
        self.assertEqual(self.capture(self.source, self.wiki / "raw/papers/a.md").returncode, 0)
        self.assertEqual(self.raw_files(), [self.wiki / "raw/papers/a.md"])

    def test_raw_may_be_a_symlink(self):
        (self.wiki / "raw").rmdir()
        (self.dir / "sources").mkdir()
        (self.wiki / "raw").symlink_to(self.dir / "sources")
        self.assertEqual(self.capture(self.source, "raw/articles/a.md").returncode, 0)
        self.assertTrue((self.dir / "sources/articles/a.md").is_file())

    def test_a_write_that_fails_is_a_clear_error(self):
        (self.wiki / "raw/articles").write_text("a file where the folder should be")
        p = self.capture(self.source, "raw/articles/a.md")
        self.assertEqual(p.returncode, 1)
        self.assertRegex(p.stderr, r"\Aerror: could not write raw/articles/a\.md: .+\n\Z")


if __name__ == "__main__":
    unittest.main()
