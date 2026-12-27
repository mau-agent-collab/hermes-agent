"""End-to-end tests for tools/capture.py. Stdlib unittest, no network: a stand-in `defuddle` is put on PATH.

    python3 -m unittest discover -s llm-wiki-okf-dev/tests -v
"""
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # fork repository root
TOOL = ROOT / "optional-skills" / "research" / "llm-wiki-okf" / "tools" / "capture.py"


# Answers each call with the next reply in replies.json and records the arguments and piped input it was given.
FAKE_DEFUDDLE = """#!{python}
import json, pathlib, sys
here = pathlib.Path(__file__).parent
replies = json.loads((here / "replies.json").read_text())
calls = json.loads((here / "calls.json").read_text())
code, out, err = replies[len(calls)]
(here / "calls.json").write_text(json.dumps(calls + [sys.argv[1:]]))
if sys.argv[2] == "-":
    (here / "stdin").write_bytes(sys.stdin.buffer.read())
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

    def piped(self):
        """What the stand-in was given on standard input."""
        return (self.bin / "stdin").read_bytes().decode("utf-8")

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


class FailedPageStepsTest(CaptureTest):
    URL = "https://example.com/post?a=1&b=$(touch pwned)"

    def test_the_error_gives_the_next_steps_in_order_with_the_real_command(self):
        failed = (1, "", "Error: No content could be extracted\n")
        self.defuddle(failed, failed)
        p = self.capture(self.URL, "raw/articles/my page.md")
        self.assertFailed(p, "No content could be extracted")
        complete, clipper, paste = (p.stderr.index(s) for s in ('"Webpage, Complete"', "Obsidian Web Clipper", "3. "))
        self.assertLess(complete, clipper)
        self.assertLess(clipper, paste)
        command = next(line for line in p.stderr.splitlines() if "python3 " in line)
        self.assertEqual(shlex.split(command[command.index("python3 "):]),
                         ["python3", str(TOOL), "<saved file>", "raw/articles/my page.md", "--url", self.URL])

    def test_only_the_last_line_of_defuddles_complaint_is_shown(self):
        failed = (1, "", "TypeError: x\n    at get head (/a/b.js:1:2)\nError: No content\n")
        self.defuddle(failed, failed)
        p = self.capture(self.URL, "raw/articles/x.md")
        self.assertFailed(p, ": No content.")
        self.assertNotIn("b.js", p.stderr)


class AddressTest(CaptureTest):
    """--url, for local files that are not HTML."""

    def setUp(self):
        super().setUp()
        self.source = self.dir / "clipping.md"
        self.source.write_bytes(b'---\ntitle: "Mine"\nsource: "https://example.com/a"\n---\r\nbody\n')
        self.target = self.wiki / "raw/articles/c.md"

    def test_the_address_is_written_and_the_file_is_copied_exactly(self):
        p = self.capture(self.source, self.target, "--url", "HTTPS://example.com/a")
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        head, body = self.target.read_bytes().split(b"---\n", 2)[1:]
        self.assertIn(b'title: "clipping.md"\nsource_url: "https://example.com/a"\n', head)
        self.assertEqual(body, self.source.read_bytes())

    def test_a_text_file_without_an_address_gets_no_note(self):
        self.assertEqual(self.capture(self.source, self.target).stdout, f"saved: {self.target}\n")

    def test_only_web_addresses_are_accepted(self):
        for url in ("example.com/a", "file:///tmp/a.html", "ftp://example.com/a", "https://", ""):
            with self.subTest(url=url):
                self.assertFailed(self.capture(self.source, self.target, "--url", url), "--url")

    def test_a_url_source_takes_no_address(self):
        self.defuddle(page("text"))
        self.assertFailed(self.capture("https://example.com/a", self.target, "--url", "https://example.com/a"), "--url")
        self.assertEqual(self.defuddle_calls(), [])

    def test_an_address_missing_from_the_saved_copy_is_not_dropped_silently(self):
        self.capture(self.source, self.target)
        before = self.target.read_bytes()
        args = (self.source, self.target, "--url", "https://example.com/a")
        p = self.capture(*args)
        self.assertRegex(p.stdout, r"\Aunchanged: .*not this address.*--replace")
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(self.capture(*args, "--replace").returncode, 0)
        self.assertRegex(self.capture(*args).stdout, r"\Aunchanged: .*nothing written\n\Z")


class SavedPageTest(CaptureTest):
    URL = "https://example.com/a?x=1&y=2"
    HTML = "<!DOCTYPE html>\r\n<html><head><title>T</title></head><body><nav>menu</nav>Caf\u00e9</body></html>"

    def save(self, html=HTML, name="page.html"):
        path = self.dir / name
        path.write_bytes(html.encode("utf-8"))
        return path

    def saved(self):
        return (self.wiki / "raw/articles/x.md").read_text(encoding="utf-8")

    def test_the_extracted_text_and_title_are_saved_not_the_html(self):
        self.defuddle(page("Caf\u00e9 text", title="Real title"))
        source = self.save()

        p = self.capture(source, "raw/articles/x.md", "--url", self.URL)

        self.assertEqual((p.returncode, p.stdout), (0, "saved: raw/articles/x.md\n"), p.stderr)
        self.assertRegex(self.saved(), r'\A---\ntitle: "Real title"\nsource_url: "https://example\.com/a\?x=1&y=2"\n'
                                       r"ingested: .*\nsha256: \w{64}\n---\nCaf\u00e9 text\Z")
        self.assertEqual(self.defuddle_calls(), [["parse", "-", "--md", "--json"]])
        self.assertEqual(self.piped(), '<base href="https://example.com/a?x=1&amp;y=2">' + self.HTML)
        self.assertEqual(source.read_bytes(), self.HTML.encode("utf-8"))

    def test_quotes_in_the_address_cannot_leave_the_base_tag(self):
        self.defuddle(page("text"))
        self.capture(self.save(), "raw/articles/x.md", "--url", 'https://example.com/"><p>x')
        self.assertTrue(self.piped().startswith('<base href="https://example.com/&quot;&gt;&lt;p&gt;x"><!DOCTYPE'))

    def test_a_page_with_its_own_base_keeps_it(self):
        cases = {"https://other.org/z/": "https://other.org/z/", "/docs/": "https://example.com/docs/",
                 "": "https://example.com/a?x=1&amp;y=2", "about:blank": "https://example.com/a?x=1&amp;y=2",
                 "http://[": "https://example.com/a?x=1&amp;y=2"}
        for own, base in cases.items():
            with self.subTest(own=own):
                self.defuddle(page("text"))
                source = self.save(self.HTML.replace("<title>", f'<base target="_top"><base href="{own}"><title>'))
                p = self.capture(source, "raw/articles/x.md", "--replace", "--url", self.URL)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertTrue(self.piped().startswith(f'<base href="{base}"><!DOCTYPE'), self.piped())
                self.assertIn(f'source_url: "{self.URL}"\n', self.saved())

    def test_html_is_recognised_by_extension_or_by_its_start(self):
        cases = {
            "a.html": "<p>x", "a.HTM": "<p>x", "a.xhtml": "<?xml version='1.0'?><p>x",
            "b.txt": "<!DocType HTML><p>x", "c.md": "\ufeff \n<!-- a\n--> <!-- b --><HTML lang=en>", "d": "<html>",
        }
        for name, html in cases.items():
            with self.subTest(name=name):
                self.defuddle(page("text"))
                p = self.capture(self.save(html, name), "raw/articles/x.md", "--replace")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertTrue(self.saved().endswith("---\ntext"))
                self.assertEqual(self.piped(), html.removeprefix("\ufeff"))

    def test_text_that_only_mentions_html_is_copied(self):
        for i, text in enumerate(("Use <html> here", "<htmlish>", "<!-- <html> --> text", "<!-- x -->" * 60 + "text")):
            with self.subTest(text=text[:30]):
                p = self.capture(self.save(text, "a.md"), f"raw/articles/{i}.md")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertTrue((self.wiki / f"raw/articles/{i}.md").read_text().endswith("---\n" + text))

    def test_a_page_without_text_asks_for_a_paste(self):
        self.defuddle((1, "", "Error: No content could be extracted from stdin\n"))
        self.assertFailed(self.capture(self.save(), "raw/articles/x.md"), "page.html", "paste")
        self.assertEqual(len(self.defuddle_calls()), 1)

    def test_missing_defuddle_names_the_install_command(self):
        self.assertFailed(self.capture(self.save(), "raw/articles/x.md"), "npm install -g defuddle@0.19.13")

    def test_a_page_without_a_title_is_named_after_its_address_or_file(self):
        for args, title in ((("--url", self.URL), self.URL), ((), "page.html")):
            with self.subTest(title=title):
                self.defuddle(page("text", title=""))
                self.capture(self.save(), "raw/articles/x.md", "--replace", *args)
                self.assertIn(f'title: "{title}"\n', self.saved())

    def test_html_that_is_not_utf8_is_refused(self):
        source = self.dir / "old.html"
        source.write_bytes(b"<html>caf\xe9")
        self.assertFailed(self.capture(source, "raw/articles/x.md"), "is not UTF-8 text")

    def test_the_address_the_browser_wrote_is_used(self):
        marked = self.HTML.replace("\r\n", "\r\n<!-- saved from url=(0029)https://example.com/a?x=1&y=2 -->\r\n")
        for args, url in (((), self.URL), (("--url", "https://example.com/b"), "https://example.com/b")):
            with self.subTest(url=url):
                self.defuddle(page("text"))
                p = self.capture(self.save(marked), "raw/articles/x.md", "--replace", *args)
                self.assertEqual(p.stdout, "saved: raw/articles/x.md\n")
                self.assertIn(f'source_url: "{url}"\n', self.saved())

    def test_other_saved_from_comments_are_not_used(self):
        comment = "<!-- saved from url=({}){} -->"
        for html in (comment.format("0014", "about:internet") + self.HTML,
                     comment.format("0020", "file:///home/me/a.html") + self.HTML,
                     self.HTML.replace("menu", comment.format("0021", "https://example.com/b"))):
            with self.subTest(html=html):
                self.defuddle(page("text"))
                p = self.capture(self.save(html), "raw/articles/x.md", "--replace")
                self.assertIn("\nnote: ", p.stdout)
                self.assertNotIn("source_url", self.saved())

    def test_without_an_address_the_note_asks_for_it(self):
        self.defuddle(page("text"))
        p = self.capture(self.save(), "raw/articles/x.md")
        self.assertRegex(p.stdout, r"\Asaved: raw/articles/x\.md\nnote: .*[Aa]sk the user.*--replace --url")
        self.assertNotIn("source_url", self.saved())
        self.assertEqual(self.piped(), self.HTML)

    def test_a_canonical_address_is_only_suggested(self):
        url = "https://example.com/canon?a=1&b=$(touch pwned)'"
        link = '<link href="https://example.com/canon?a=1&amp;b=$(touch&#32;pwned)\'" rel="x CANONICAL">'
        # A space can't be part of an address, so the first link is skipped.
        link += link.replace("&#32;", "%20").replace("canon?", "canon2?")
        self.defuddle(page("text"))
        source = self.save(self.HTML.replace("</head>", link + "</head>"), "my page.html")
        p = self.capture(source, "raw/articles/x.md")
        self.assertNotIn("source_url", self.saved())
        command = next(line for line in p.stdout.splitlines() if "python3 " in line)
        self.assertEqual(shlex.split(command[command.index("python3 "):]),
                         ["python3", str(TOOL), str(source), "raw/articles/x.md", "--replace", "--url",
                          url.replace("canon?", "canon2?").replace(" ", "%20")])

    def test_unusable_canonical_links_are_ignored(self):
        for tag in ('<link rel="canonical" href="/a">', '<link rel="canonical">', "<link rel>", "<![odd[ x ]]>",
                    '<script>"<link rel=canonical href=https://example.com/s>"</script>'):
            with self.subTest(tag=tag):
                self.defuddle(page("text"))
                p = self.capture(self.save(self.HTML.replace("</head>", tag + "</head>")), "raw/articles/x.md", "--replace")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertNotIn("python3 ", p.stdout)

    def test_single_file_pages_are_refused(self):
        blink = "From: <Saved by Blink>\r\nSnapshot-Content-Location: https://example.com/\r\nMIME-Version: 1.0\r\n"
        for name, text in (("a.mhtml", "x"), ("a.MHT", "x"), ("a.txt", blink)):
            with self.subTest(name=name):
                self.assertFailed(self.capture(self.save(text, name), "raw/articles/x.md"), name, '"Webpage, Complete"')


class BrowserChangesTest(CaptureTest):
    """What the browser changed in a saved page is undone in what defuddle reads, never in the user's file."""
    URL = "https://example.com/wiki/Cards"
    COMMENT = f"<!-- saved from url=(0030){URL} -->"
    IMAGES_NOTE = "note: images that are only on the user's disk were left out"

    def repaired(self, html, *args, comment=COMMENT):
        """What defuddle is given for this page, without the <base> in front. The output is kept in self.stdout."""
        source = self.dir / "My page.html"
        text = f"<!DOCTYPE html>\r\n{comment}\r\n<html><body>\n{html}</body></html>"
        source.write_bytes(text.encode("utf-8"))
        self.defuddle(page("text"))
        p = self.capture(source, "raw/articles/x.md", "--replace", *args)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(source.read_bytes(), text.encode("utf-8"))
        self.stdout = p.stdout
        before, after = text.split(html)
        self.base, piped = self.piped().split("<!DOCTYPE", 1)
        piped = "<!DOCTYPE" + piped
        self.assertTrue(piped.startswith(before) and piped.endswith(after), piped)
        return piped[len(before):len(piped) - len(after)]

    def test_a_link_within_the_page_gets_its_short_form_back(self):
        target = '<li id="cite_note-Haark\u00f6tter-7">\n<a name="a&amp;b">x</a>'
        self.assertEqual(
            self.repaired(f'<p>\u00e9\r\n<a class="r" href="{self.URL}#cite_note-Haark%C3%B6tter-7" hidden>7</a> '
                          f'<a href="{self.URL}#a&amp;b">8</a>{target}'),
            f'<p>\u00e9\r\n<a class="r" href="#cite_note-Haark\u00f6tter-7" hidden>7</a> <a href="#a&amp;b">8</a>{target}')

    def test_other_links_stay_as_they_are(self):
        target = '<p id="n1">x</p><meta name="n2">'
        for href in ("https://example.com/wiki/Other#n1", "https://example.com/wiki/Cards?a=1#n1",
                     "https://example.org/wiki/Cards#n1", self.URL + "#gone", self.URL + "#n2", self.URL + "#", self.URL,
                     "/wiki/Cards#n1", "#n1"):
            with self.subTest(href=href):
                html = f'<a href="{href}">x</a>{target}'
                self.assertEqual(self.repaired(html), html)

    def test_links_in_comments_and_scripts_are_not_touched(self):
        link = f'<a href="{self.URL}#n1">x</a>'
        html = f'<!-- {link} --><script>"{link}"</script><p id="n1">'
        self.assertEqual(self.repaired(html), html)

    def test_this_page_is_the_address_in_the_comment_or_else_the_given_one(self):
        link, target = '<a href="{}#n1">x</a>', '<p id="n1">x</p>'
        for comment, url, this_page in ((self.COMMENT, "https://m.example.com/wiki/Cards", self.URL),
                                        ("", "HTTPS://example.com/b#old", "https://example.com/b")):
            with self.subTest(comment=comment):
                html = link.format(this_page) + link.format("https://m.example.com/wiki/Cards") + target
                self.assertEqual(self.repaired(html, "--url", url, comment=comment),
                                 link.format("") + link.format("https://m.example.com/wiki/Cards") + target)

    def test_an_address_with_a_double_hyphen_is_recognised(self):
        # Chrome writes "--" as "-%2D" in its comment, because "--" can end one.
        comment = "<!-- saved from url=(0024)https://example.com/a-%2Db-%2D-c -->"
        self.assertEqual(self.repaired('<a id="n" href="https://example.com/a--b---c#n">x</a>', comment=comment),
                         '<a id="n" href="#n">x</a>')
        self.assertIn('source_url: "https://example.com/a--b---c"\n', (self.wiki / "raw/articles/x.md").read_text())

    def test_a_local_image_gets_the_largest_web_address_in_its_srcset(self):
        cases = {
            "//e.org/500.png?a=1&amp;b=2 2x": "//e.org/500.png?a=1&amp;b=2",
            "https://e.org/w_9,c_1/a.png 400w,https://e.org/b.png 1200w, https://e.org/c.png 800w": "https://e.org/b.png",
            "https://e.org/a.png, https://e.org/b.png 1.5x": "https://e.org/b.png",
            "./My page_files/a.png 3x, /img/b.png 2x, data:image/gif;base64,R0 4x": "/img/b.png",
        }
        for srcset, address in cases.items():
            with self.subTest(srcset=srcset):
                self.assertEqual(self.repaired(f'<img alt="A" src="./My page_files/a.png" srcset="{srcset}">'),
                                 f'<img alt="A" src="{address}">')
                self.assertEqual(self.stdout, "saved: raw/articles/x.md\n")

    def test_a_local_image_can_get_its_web_address_from_data_src(self):
        local, web = 'src="./My page_files/a.png"', 'data-src="/img/a.png?a=1&amp;b=2"'
        self.assertEqual(self.repaired(f"<img {local} {web}>"), f'<img src="/img/a.png?a=1&amp;b=2" {web}>')
        self.assertEqual(self.stdout, "saved: raw/articles/x.md\n")
        self.assertEqual(self.repaired(f'<img {local} srcset="p_files/b.png 800w" {web}>'),
                         f'<img src="/img/a.png?a=1&amp;b=2" {web}>')
        self.assertEqual(self.repaired(f'<img {local} srcset="/img/b.png 2x" {web}>'), f'<img src="/img/b.png" {web}>')
        for unusable in ("data:image/gif;base64,R0", "p_files/a.png", ""):
            with self.subTest(unusable=unusable):
                self.assertEqual(self.repaired(f'<p><img {local} data-src="{unusable}"></p>'), "<p></p>")
                self.assertIn(self.IMAGES_NOTE, self.stdout)

    def test_a_local_image_without_a_web_address_is_left_out_with_a_note(self):
        (self.dir / "logo 1.png").write_bytes(b"x")
        for attributes in ('src="./My page_files/a.png"', 'src="My%20page_files/a.png?x"', 'src="./C# 100%_files/a.png"',
                           'src="logo%201.png"', 'src="p_files/a.png" srcset="p_files/b.png 2x"',
                           'srcset="p_files/b.png 800w"', 'src="p_files/a.png" srcset=""'):
            with self.subTest(attributes=attributes):
                self.assertEqual(self.repaired(f"<p>a<img {attributes}>b</p>"), "<p>ab</p>")
                self.assertRegex(self.stdout, rf"\Asaved: raw/articles/x\.md\n{self.IMAGES_NOTE}[^\d\n]*\n\Z")

    def test_images_that_are_not_local_stay_as_they_are(self):
        (self.dir / "logo.png").write_bytes(b"x")
        for attributes in ('src="https://e.org/a_files/a.png"', 'src="//e.org/a_files/a.png"', 'src="/a_files/a.png"',
                           'src="img/a.png" srcset="b.png 2x"', 'src="data:image/gif;base64,R0"', 'src="http://["', "src", "",
                           f'src="{self.dir}/logo.png"', 'src="show?f=a_files/a.png"', 'src="%00.png"'):
            with self.subTest(attributes=attributes):
                self.assertEqual(self.repaired(f"<img {attributes}>"), f"<img {attributes}>")
                self.assertNotIn("note:", self.stdout)

    def test_the_sources_of_a_picture_count_as_its_srcset(self):
        web, local = '<source srcset="https://e.org/a.webp 1x">', '<source srcset="p_files/a.webp 1x">'
        image = '<img src="p_files/a.png">'
        self.assertEqual(self.repaired(f"<picture>{web}{image}</picture>"),
                         f'<picture>{web}<img src="https://e.org/a.webp"></picture>')
        self.assertEqual(self.repaired(f"<picture>{local}{image}</picture>"), "<picture></picture>")
        self.assertEqual(self.repaired(f"<picture>{web}</picture>{image}"), f"<picture>{web}</picture>")

    def test_a_page_whose_own_base_chrome_commented_out(self):
        base = '<!--<base href="/docs/">--><base href=".">'
        html = f'{base}<a id="n" href="{self.URL}#n">x</a><img src="./p_files/a.png" srcset="img/a.png 2x">'
        self.assertEqual(self.repaired(html), f'{base}<a id="n" href="#n">x</a><img src="img/a.png">')
        self.assertEqual(self.base, '<base href="https://example.com/docs/">')

    def test_without_any_address_images_are_still_handled(self):
        html = f'<a id="n" href="{self.URL}#n">x</a>'
        self.assertEqual(self.repaired(html + '<img src="p_files/a.png">', comment=""), html)
        self.assertIn(self.IMAGES_NOTE, self.stdout)
        self.assertIn("without the page's address", self.stdout)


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
