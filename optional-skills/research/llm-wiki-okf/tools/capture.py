#!/usr/bin/env python3
"""Save a web page or a local text file into a wiki's raw/ folder exactly, with title, date and body hash.

    python3 capture.py https://example.com/post raw/articles/post.md
    python3 capture.py ~/notes.txt raw/transcripts/notes.md

Web pages need the defuddle CLI; without it, the error names the version to install.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Pinned: another version can extract the same page differently, which would look like a changed source.
INSTALL = "npm install -g defuddle@0.19.13"
BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/143.0.0.0 Safari/537.36")
TIMEOUT = 45  # seconds per attempt; defuddle limits the download itself to 10
FRONTMATTER_BLOCK = re.compile(rb"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
NOT_YAML = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]")


class CaptureError(Exception):
    """Why nothing was saved, in words for the agent."""


def defuddle(exe: str, url: str, *options: str) -> tuple[str, bytes]:
    """The page's title and main text, from one call."""
    try:
        p = subprocess.run([exe, "parse", url, "--md", "--json", *options], capture_output=True, check=False,
                           timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise CaptureError(f"defuddle took longer than {TIMEOUT} seconds") from None
    if p.returncode:
        reason = p.stderr.decode("utf-8", "replace").strip().removeprefix("Error: ")
        raise CaptureError(reason or f"defuddle exited with code {p.returncode}")
    try:
        data = json.loads(p.stdout)
        title, content = data["title"], data["content"]
    except (ValueError, KeyError, TypeError):
        raise CaptureError("defuddle gave no usable output") from None
    if not (content or "").strip():
        raise CaptureError("the page has no text")
    return title or url, content.encode("utf-8", "replace")


def read_page(url: str) -> tuple[str, bytes]:
    exe = shutil.which("defuddle")
    if not exe:
        raise CaptureError(f"the defuddle CLI is not installed. Ask the user before running: {INSTALL}")
    try:
        return defuddle(exe, url)
    except CaptureError:
        pass  # some sites refuse defuddle's own user agent
    try:
        return defuddle(exe, url, "-u", BROWSER)
    except CaptureError as e:
        raise CaptureError(f"could not capture {url}: {e}. Ask the user to save or paste the page.") from None


def read_file(path: Path) -> tuple[str, bytes]:
    try:
        body = path.read_bytes()
    except OSError as e:
        raise CaptureError(f"could not read {path}: {e.strerror}") from None
    if body.startswith(b"%PDF-"):
        raise CaptureError(f"{path} is a PDF, which is not supported yet. Ask the user for a text version.")
    if not body.strip():
        raise CaptureError(f"{path} is empty")
    try:
        body.decode("utf-8")
        is_text = b"\0" not in body
    except UnicodeDecodeError:
        is_text = False
    if not is_text:
        raise CaptureError(f"{path} is not UTF-8 text. Ask the user for a UTF-8 text version.")
    return path.name, body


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


def capture(source: str, target: Path, replace: bool) -> str:
    """Do the capture and say what happened."""
    check_target(target)
    scheme = re.match(r"https?://", source, re.IGNORECASE)
    url = scheme[0].lower() + source[scheme.end():] if scheme else None  # defuddle takes HTTPS:// for a file
    title, body = read_page(url) if url else read_file(Path(source))
    if target.exists() and not replace:
        saved = target.read_bytes()
        if saved == body and not FRONTMATTER_BLOCK.match(saved):
            return f"unchanged: {target} already holds this text, but has no frontmatter. Add it with --replace."
        if body in (saved, FRONTMATTER_BLOCK.sub(b"", saved, count=1)):
            return f"unchanged: {target} already holds this text; nothing written"
        return (f"changed: {target} holds different text; nothing written. "
                "Use --replace only if it is an older copy of the same source.")
    try:
        write(target, build_frontmatter(title, url, body) + body)
    except OSError as e:
        raise CaptureError(f"could not write {target}: {e.strerror}") from None
    return f"saved: {target}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", help="http(s) URL or local text file")
    ap.add_argument("target", type=Path, help="raw/<folder>/<name>.md")
    ap.add_argument("--replace", action="store_true", help="overwrite the target if it exists")
    args = ap.parse_args()
    try:
        print(capture(args.source, args.target, args.replace))
    except CaptureError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
