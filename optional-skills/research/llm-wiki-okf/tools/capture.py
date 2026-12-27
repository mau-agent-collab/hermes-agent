#!/usr/bin/env python3
"""Save a web page or a local text file into a wiki's raw/ folder exactly, with title, date and body hash.

    python3 capture.py https://example.com/post raw/articles/post.md
    python3 capture.py ~/notes.txt raw/transcripts/notes.md
    python3 capture.py ~/saved.html raw/articles/post.md --url https://example.com/post

A web page, also one saved as .html, goes in as its main text. That needs the defuddle CLI; without it, the error
names the version to install.
"""
import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

# Pinned: another version can extract the same page differently, which would look like a changed source.
INSTALL = "npm install -g defuddle@0.19.13"
BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/143.0.0.0 Safari/537.36")
TIMEOUT = 45  # seconds per attempt; defuddle limits the download itself to 10
FRONTMATTER_BLOCK = re.compile(rb"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
COMMENT = r"<!--(?:(?!-->).)*-->"  # can't run past its own end, so many comments in a row stay fast
HTML_START = re.compile(rf"\s*(?:{COMMENT}\s*)*<(?:!doctype\s+html|html)\b(?!-)", re.IGNORECASE | re.DOTALL)
BEFORE_HTML_TAG = re.compile(rf"(?:\s|{COMMENT}|<[!?](?!--)[^>]*>)*", re.DOTALL)
SAVED_FROM = re.compile(r"<!--\s*saved from url=\(\d+\)(\S+)\s*-->", re.IGNORECASE)
CHROME_BASE = re.compile(r'<!--(<base\b[^>]*>)--><base href="\."')
MHTML_START = re.compile(rb'From: ["<]*Saved by ', re.IGNORECASE)
NOT_YAML = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]")


class CaptureError(Exception):
    """Why nothing was saved, in words for the agent."""


def web_address(text: str) -> str | None:
    """The text as an http(s) address, or None. Defuddle takes HTTPS:// for a file, so the scheme becomes lower case."""
    scheme = re.match(r"https?://(?=\S)", text, re.IGNORECASE)
    return scheme[0].lower() + text[scheme.end():] if scheme else None


def command(source: str, target: Path, *options: str) -> str:
    """This command for the agent to run. Quoted, because addresses can come from a page."""
    return shlex.join(["python3", sys.argv[0], source, str(target), *options])


def find_defuddle() -> str:
    exe = shutil.which("defuddle")
    if not exe:
        raise CaptureError(f"the defuddle CLI is not installed. Ask the user before running: {INSTALL}")
    return exe


def defuddle(exe: str, source: str, *options: str, page: str | None = None) -> tuple[str, bytes]:
    """The page's title (may be empty) and main text, from one call. `page` is HTML to pipe in, with source "-"."""
    try:
        p = subprocess.run([exe, "parse", source, "--md", "--json", *options], capture_output=True, check=False,
                           timeout=TIMEOUT, input=None if page is None else page.encode("utf-8", "replace"))
    except subprocess.TimeoutExpired:
        raise CaptureError(f"defuddle took longer than {TIMEOUT} seconds") from None
    if p.returncode:
        complaint = p.stderr.decode("utf-8", "replace").strip().splitlines() or [""]  # may start with a stack trace
        raise CaptureError(complaint[-1].removeprefix("Error: ") or f"defuddle exited with code {p.returncode}")
    try:
        data = json.loads(p.stdout)
        title, content = data["title"], data["content"]
    except (ValueError, KeyError, TypeError):
        raise CaptureError("defuddle gave no usable output") from None
    if not (content or "").strip():
        raise CaptureError("the page has no text")
    return title or "", content.encode("utf-8", "replace")


def read_page(url: str, target: Path) -> tuple[str, bytes]:
    exe = find_defuddle()
    try:
        title, body = defuddle(exe, url)
        return title or url, body
    except CaptureError:
        pass  # some sites refuse defuddle's own user agent
    try:
        title, body = defuddle(exe, url, "-u", BROWSER)
        return title or url, body
    except CaptureError as e:
        raise CaptureError(
            f"could not capture {url}: {e}. Ask the user to save or paste the page, in this order:\n"
            '1. They save it in their browser as "Webpage, Complete". Then run:\n'
            f"   {command('<saved file>', target, '--url', url)}\n"
            "2. Optional, if they have Obsidian Web Clipper: they clip the page, and you run the same command on that file.\n"
            "3. They paste the text.") from None


def read_file(path: Path) -> tuple[str, bytes]:
    try:
        body = path.read_bytes()
    except OSError as e:
        raise CaptureError(f"could not read {path}: {e.strerror}") from None
    if body.startswith(b"%PDF-"):
        raise CaptureError(f"{path} is a PDF, which is not supported yet. Ask the user for a text version.")
    if not body.strip():
        raise CaptureError(f"{path} is empty")
    if path.suffix.lower() in (".mhtml", ".mht") or MHTML_START.match(body):
        raise CaptureError(f"{path} is a single-file web page (MHTML), which is not supported. "
                           'Ask the user to save the page again as "Webpage, Complete".')
    try:
        body.decode("utf-8")
        is_text = b"\0" not in body
    except UnicodeDecodeError:
        is_text = False
    if not is_text:
        raise CaptureError(f"{path} is not UTF-8 text. Ask the user for a UTF-8 text version.")
    return path.name, body


def is_html(path: Path, text: str) -> bool:
    return path.suffix.lower() in (".html", ".htm", ".xhtml") or bool(HTML_START.match(text))


class PageLinks(HTMLParser):
    """The page's own <base> address and the first full address it gives as canonical."""
    base = canonical = None

    def __init__(self, text: str):
        super().__init__()
        try:
            self.feed(text)
        except AssertionError:
            pass  # Python before 3.14 gives up on some broken markup

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        href = (a.get("href") or "").strip()
        if tag == "base" and not self.base:
            self.base = href
        elif tag == "link" and not self.canonical and "canonical" in (a.get("rel") or "").lower().split():
            self.canonical = web_address(href) if len(href.split()) == 1 else None


def base_tag(url: str, text: str) -> str:
    """Completes the page's relative links. Only the first <base> counts, so it must include the page's own."""
    try:
        own = CHROME_BASE.search(text)  # Chrome replaces the page's own with one for the saved file
        base = web_address(urljoin(url, PageLinks(own[1] if own else text).base or "")) or url
    except ValueError:
        base = url
    return f'<base href="{html.escape(base)}">'


def read_saved_page(path: Path, text: str, url: str | None) -> tuple[str, bytes]:
    exe = find_defuddle()
    try:
        title, body = defuddle(exe, "-", page=(base_tag(url, text) if url else "") + text)
    except CaptureError as e:
        raise CaptureError(f"could not get the text of {path}: {e}. Ask the user to paste the text.") from None
    return title or url or path.name, body


def saved_from(text: str) -> str | None:
    """The address in the comment some browsers write above <html>. Further down it could be anyone's text."""
    found = SAVED_FROM.search(BEFORE_HTML_TAG.match(text)[0])
    return web_address(found[1].replace("-%2D", "--")) if found else None  # Chrome's "--", which could end a comment


def srcset_entries(srcset: str) -> list[tuple[float, str]]:
    """Each image's size (as in 800w or 2x) and address. An address may contain commas, but no spaces."""
    entries = []
    for word in re.sub(r"(\s[\d.]+[wx]),", r"\1 ", srcset).split():
        size = re.fullmatch(r"(\d+(?:\.\d+)?)[wx]", word)
        if size and entries:
            entries[-1] = (float(size[1]), entries[-1][1])
        else:
            entries.append((1.0, word.strip(",")))
    return entries


class BrowserChanges(HTMLParser):
    """Undoes what the browser changed when it saved the page: links within the page, and images that point to its disk.
    `page` is the address the browser saw, if known."""

    def __init__(self, text: str, folder: Path, page: str | None):
        super().__init__()
        self.folder, self.page = folder, page and page.partition("#")[0]
        self.targets = set()  # what a link within the page can point to
        self.sources = None  # the web addresses in the <source> tags of the <picture> we are in
        self.edits = []  # start, end, new tag, and for a link the target it needs
        self.left_out = False
        self.line_starts = [0, *(m.end() for m in re.finditer("\n", text))]
        try:
            self.feed(text)
        except AssertionError:
            pass  # as in PageLinks
        parts, done = [], 0
        for start, end, tag, target in self.edits:
            if target is None or target in self.targets:
                parts += text[done:start], tag
                done = end
        self.text = "".join(parts) + text[done:]

    def is_local(self, address: str) -> bool:
        try:
            parts = urlsplit(address)
        except ValueError:
            return False
        if parts.scheme or address.startswith("/"):
            return False
        path = address.split("?")[0]
        # Both forms, because Chrome doesn't encode the file name.
        return any(os.path.dirname(p).endswith("_files") or os.path.isfile(self.folder / p)
                   for p in (path, unquote(path)))

    def is_web(self, address: str) -> bool:
        return bool(address) and not self.is_local(address) and not address.lower().startswith("data:")

    def edit(self, tag: str, attrs: dict | None, target: str | None = None) -> None:
        """Replace the tag the parser is at, or remove it if there are no attributes."""
        line, column = self.getpos()
        start = self.line_starts[line - 1] + column
        new = "" if attrs is None else "<" + " ".join(
            [tag, *(k if v is None else f'{k}="{html.escape(v)}"' for k, v in attrs.items())]) + ">"
        self.edits.append((start, start + len(self.get_starttag_text()), new, target))

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.targets.add(a.get("id"))
        if tag == "a":
            self.targets.add(a.get("name"))
            address, _, fragment = (a.get("href") or "").partition("#")
            if fragment and address == self.page:
                self.edit(tag, {**a, "href": "#" + unquote(fragment)}, unquote(fragment))
        elif tag == "picture":
            self.sources = []
        elif tag == "img" or tag == "source" and self.sources is not None:
            self.handle_image(tag, a)

    def handle_endtag(self, tag):
        if tag == "picture":
            self.sources = None

    def handle_image(self, tag: str, a: dict) -> None:
        src, entries = a.get("src") or "", srcset_entries(a.get("srcset") or "")
        web = [e for e in entries if self.is_web(e[1])]
        changed = self.is_local(src) or any(self.is_local(address) for _, address in entries)
        if tag == "source":
            self.sources += web
            if changed:
                self.edit(tag, None)
        elif changed:
            if not src or self.is_local(src):
                late = (a.get("data-src") or "").strip()  # where pages that load images late keep the address
                web += self.sources or []
                if web:
                    src = max(web, key=lambda e: e[0])[1]
                else:
                    src = late if self.is_web(late) else ""
            # The address must be in src: defuddle ignores 2x entries, and prefers 800w entries even if they are local.
            self.edit(tag, {**{k: v for k, v in a.items() if k != "srcset"}, "src": src} if src else None)
            self.left_out |= not src


def ask_for_address(source: str, target: Path, text: str) -> str:
    canonical = PageLinks(text).canonical
    if canonical:
        return (f"\nnote: saved without the page's address. The page names {canonical}, which can differ from the page the "
                "user opened. Ask the user; only if they confirm it, run:\n"
                f"   {command(source, target, '--replace', '--url', canonical)}")
    return ("\nnote: saved without the page's address. Ask the user for it, then run the same command again with "
            "--replace --url <address>.")


def quoted(text: str) -> str:
    """One line of double-quoted YAML. Characters YAML doesn't allow are dropped."""
    return json.dumps(" ".join(NOT_YAML.sub("", text).split()), ensure_ascii=False)


def build_frontmatter(title: str, url: str | None, body: bytes) -> bytes:
    lines = [f"title: {quoted(title)}"]
    if url:
        lines.append(f"source_url: {quoted(url)}")
    lines += [f"ingested: {dt.date.today()}", f"sha256: {hashlib.sha256(body).hexdigest()}"]
    return "\n".join(["---", *lines, "---", ""]).encode("utf-8")


def check_target(target: Path) -> None:
    """Refuse anything but a .md file inside a raw/ folder that is already there."""
    # abspath, not resolve(): raw/ itself may be a symlink to a folder with another name.
    raw = next((p for p in Path(os.path.abspath(target)).parents if p.name == "raw"), None)
    if target.suffix != ".md" or not raw or not raw.is_dir():
        raise CaptureError(f"{target} is not a .md path inside an existing raw/ folder. Run this from the wiki's folder.")


def write(target: Path, data: bytes) -> None:
    """Write next to the target, then rename, so an interrupted run never leaves half a source."""
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    try:
        part.write_bytes(data)
        part.replace(target)
    except OSError:
        part.unlink(missing_ok=True)
        raise


def capture(source: str, target: Path, replace: bool, address: str | None) -> str:
    """Do the capture and say what happened."""
    check_target(target)
    url, note = web_address(source), ""
    if url:
        if address is not None:
            raise CaptureError("--url is only for local files; the source is already an address")
        title, body = read_page(url, target)
    else:
        if address is not None:
            url = web_address(address)
            if not url:
                raise CaptureError(f"--url needs an address that starts with http:// or https://, not {address!r}")
        path = Path(source)
        title, body = read_file(path)
        text = body.decode("utf-8-sig")
        if is_html(path, text):
            browser_url = saved_from(text)
            page = BrowserChanges(text, path.parent, browser_url or url)
            url = url or browser_url
            title, body = read_saved_page(path, page.text, url)
            if page.left_out:
                note = "\nnote: images that are only on the user's disk were left out."
            if not url:
                note += ask_for_address(source, target, text)
    if target.exists() and not replace:
        saved = target.read_bytes()
        block = FRONTMATTER_BLOCK.match(saved)
        if saved == body and not block:
            return f"unchanged: {target} already holds this text, but has no frontmatter. Add it with --replace."
        if body in (saved, FRONTMATTER_BLOCK.sub(b"", saved, count=1)):
            if address is not None and f"source_url: {quoted(url)}".encode() not in block[0].splitlines():
                return (f"unchanged: {target} already holds this text, but not this address; nothing written. "
                        "To add it, capture the original file again with --replace.")
            return f"unchanged: {target} already holds this text; nothing written"
        return (f"changed: {target} holds different text; nothing written. "
                "Use --replace only if it is an older copy of the same source.")
    try:
        write(target, build_frontmatter(title, url, body) + body)
    except OSError as e:
        raise CaptureError(f"could not write {target}: {e.strerror}") from None
    return f"saved: {target}{note}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", help="http(s) URL, or local text or .html file")
    ap.add_argument("target", type=Path, help="raw/<folder>/<name>.md")
    ap.add_argument("--replace", action="store_true", help="overwrite the target if it exists")
    ap.add_argument("--url", metavar="ADDRESS", help="where a local file came from; saved as source_url")
    args = ap.parse_args()
    try:
        print(capture(args.source, args.target, args.replace, args.url))
    except CaptureError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
