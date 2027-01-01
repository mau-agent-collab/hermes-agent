#!/usr/bin/env python3
"""llmwiki.py - stdlib-only maintenance CLI for an LLM Wiki vault whose wiki/ folder is an
Open Knowledge Format (OKF) v0.3 bundle.

Runs without a model or network. Python 3.11+ (tomllib). Uses PyYAML when installed,
otherwise a built-in parser for the YAML subset used in frontmatter.

    python3 tools/llmwiki.py --help
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tomllib
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote

__version__ = "2.1"

RESERVED = {"index.md", "log.md"}
FM_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
FM_BYTES_RE = re.compile(FM_RE.pattern.encode(), re.S)
MD_LINK_RE = re.compile(r"(!?)\[([^\]\n]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
WIKILINK_RE = re.compile(r"!?\[\[([^\]\n]+)\]\]")
FOOTREF_RE = re.compile(r"\[\^([^\]\s]+)\](?!:)")
FOOTDEF_RE = re.compile(r"^\[\^([^\]\s]+)\]:", re.M)
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
DATE_HEADING_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*$")
FENCE_RE = re.compile(r"^(```|~~~).*?^\1", re.S | re.M)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
# Environment variables that a harness sets for the commands its agent runs.
AGENT_MARKERS = ("CLAUDECODE",)
# Names are written into YAML as they are, so nothing that YAML would read as more than one plain value.
ACTOR_RE = re.compile(r"\w(?:(?!:(?: |$)| #)[^\"\x00-\x1f\x7f-\x9f])*")
SEVERITY_ORDER = {"error": 0, "high": 1, "medium": 2, "low": 3, "info": 4}

DEFAULT_CONFIG = {
    "vault": {"okf_version": "0.3", "bundle": "wiki", "domain": "", "default_actor": "human:me",
              "agent_actor": "agent/unknown"},
    "types": {"entity": "entities", "concept": "concepts", "comparison": "comparisons",
              "query": "queries", "summary": "summaries",
              "playbook": "playbooks", "reference": "references"},
    "tags": {"taxonomy": []},
    "layout": {"index_depth": 2, "domain_folders": True},
    "limits": {"max_page_lines": 200, "min_outbound_links": 2, "stale_days": 90,
               "log_rotate_entries": 500, "mass_update_confirm": 10, "max_page_domains": 3},
}


# --------------------------------------------------------------------------- time / text

def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def today() -> str:
    return dt.date.today().isoformat()


def iso_date(text: str) -> str:
    return dt.date.fromisoformat(text).isoformat()


def parse_time(value) -> dt.datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day, tzinfo=dt.timezone.utc)
    s = str(value).strip()
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text or "untitled"


def split_frontmatter(data: bytes) -> tuple[bytes, bytes]:
    """A file's frontmatter block and the exact bytes after it."""
    m = FM_BYTES_RE.match(data)
    end = m.end() if m else 0
    return data[:end], data[end:]


def body_sha256(data: bytes) -> str:
    return hashlib.sha256(split_frontmatter(data)[1]).hexdigest()


def to_text(data: bytes) -> str:
    """For reading only: writing it back would change line endings and bytes that are not UTF-8."""
    return data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")


def strip_code(body: str) -> str:
    body = FENCE_RE.sub("", body)
    return INLINE_CODE_RE.sub("", body)


# --------------------------------------------------------------------------- actors

def caller_is_human() -> bool:
    """Best effort: a terminal on stdin, and no harness that marks its commands."""
    return bool(sys.stdin and sys.stdin.isatty()) and not any(m in os.environ for m in AGENT_MARKERS)


def is_human(actor: str) -> bool:
    return actor.strip().lower().startswith("human:")


def check_actor(actor: str) -> str:
    if not ACTOR_RE.fullmatch(actor):
        sys.exit(f"error: {actor!r} is not a usable actor name; write human:<name> or <harness>/<model>")
    return "human:" + actor[len("human:"):] if is_human(actor) else actor


def signer(by: str | None, human_default: str | None, agent_default: str | None) -> str:
    """The name to sign with. Every command that signs asks here, before it writes anything.

    Agents never sign as a human: for them a human `--by` is an error and a human LLMWIKI_ACTOR counts as unset.
    Without a name, `human_default` or `agent_default` signs; None means that a name is required.
    """
    human, name, warning = caller_is_human(), by, ""
    if name is None:
        name = os.environ.get("LLMWIKI_ACTOR")
        if not name or (is_human(name) and not human):
            name = human_default if human else agent_default
            if not name:
                sys.exit("error: say who you are: pass --by <harness>/<model>, or run `export LLMWIKI_ACTOR=<harness>/<model>`. "
                         "To sign as the human, give them this command to run in their own terminal.")
            if not human:
                warning = (f"warning: signed as {name}, because you gave no name. Next time, run "
                           "`export LLMWIKI_ACTOR=<harness>/<model>` first")
    if is_human(name) and not human:
        sys.exit(f"error: agents never sign as a human ({name}). Use your own name, --by <harness>/<model>, or give the human "
                 "this command to run in their own terminal. Without --by, agent_actor in llmwiki.toml signs.")
    name = check_actor(name)
    if warning:
        print(warning, file=sys.stderr)
    return name


# --------------------------------------------------------------------------- YAML subset

DOUBLE_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
SINGLE_QUOTED_RE = re.compile(r"'((?:[^']|'')*)'")
ESCAPE_RE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|(.))")
ESCAPES = {"0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", "e": "\x1b",
           " ": " ", '"': '"', "/": "/", "\\": "\\", "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029"}
# Characters that YAML doesn't allow. Same as in capture.py.
NOT_YAML = re.compile(r"[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]")


def one_line(text: str) -> str:
    return " ".join(NOT_YAML.sub("", text).split())


def quoted(text: str) -> str:
    """One line of double-quoted YAML (or TOML), with the same result as quoted() in capture.py."""
    return json.dumps(one_line(text), ensure_ascii=False)


def _unescape(m) -> str:
    if m[4] is None:
        return chr(int(m[1] or m[2] or m[3], 16))
    if m[4] not in ESCAPES:
        raise ValueError(f"unknown escape \\{m[4]} in a double-quoted value")
    return ESCAPES[m[4]]


def _bare_chars(s: str):
    """(position, character) of everything outside quotes. A quote only opens a string where a value can start."""
    i, before = 0, ","
    while i < len(s):
        m = (DOUBLE_QUOTED_RE.match(s, i) or SINGLE_QUOTED_RE.match(s, i)) if before in ",:[{" else None
        if m:
            i, before = m.end(), '"'
            continue
        yield i, s[i]
        if not s[i].isspace():
            before = s[i]
        i += 1


def _split_flow(s: str) -> list[str]:
    out, depth, start = [], 0, 0
    for i, ch in _bare_chars(s):
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append(s[start:i].strip())
            start = i + 1
    if s[start:].strip():
        out.append(s[start:].strip())
    return out


def _scalar(s: str):
    s = s.strip()
    if not s:
        return None
    if m := DOUBLE_QUOTED_RE.match(s):
        return ESCAPE_RE.sub(_unescape, m[1])
    if m := SINGLE_QUOTED_RE.match(s):
        return m[1].replace("''", "'")
    comment = next((i for i, ch in _bare_chars(s) if ch == "#" and (i == 0 or s[i - 1].isspace())), len(s))
    s = s[:comment].rstrip()
    if not s:
        return None
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_scalar(x) for x in _split_flow(inner)] if inner else []
    if s.startswith("{") and s.endswith("}"):
        d = {}
        for part in _split_flow(s[1:-1]):
            if ":" in part:
                k, v = part.split(":", 1)
                d[k.strip().strip("\"'")] = _scalar(v)
        return d
    low = s.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _parse_node(lines, i, indent):
    if i >= len(lines):
        return None, i
    if lines[i][1] == "-" or lines[i][1].startswith("- "):
        return _parse_list(lines, i, indent)
    return _parse_map(lines, i, indent)


def _parse_map(lines, i, indent):
    d = {}
    while i < len(lines) and lines[i][0] == indent and not (lines[i][1] == "-" or lines[i][1].startswith("- ")):
        text = lines[i][1]
        i += 1
        if ":" not in text:
            continue
        key, rest = text.split(":", 1)
        key, rest = key.strip().strip("\"'"), rest.strip()
        if rest in ("|", ">", "|-", ">-"):
            buf = []
            while i < len(lines) and lines[i][0] > indent:
                buf.append(lines[i][1])
                i += 1
            d[key] = ("\n" if rest.startswith("|") else " ").join(buf)
        elif rest == "":
            if i < len(lines) and lines[i][0] > indent:
                d[key], i = _parse_node(lines, i, lines[i][0])
            elif i < len(lines) and lines[i][0] == indent and (lines[i][1] == "-" or lines[i][1].startswith("- ")):
                d[key], i = _parse_list(lines, i, indent)
            else:
                d[key] = None
        else:
            d[key] = _scalar(rest)
    return d, i


def _parse_list(lines, i, indent):
    out = []
    while i < len(lines) and lines[i][0] == indent and (lines[i][1] == "-" or lines[i][1].startswith("- ")):
        after = lines[i][1][1:]
        text = after.strip()
        if not text:
            i += 1
            if i < len(lines) and lines[i][0] > indent:
                val, i = _parse_node(lines, i, lines[i][0])
            else:
                val = None
            out.append(val)
        elif re.match(r"^[^\s\"'\[{][^:]*:(\s|$)", text):
            col = indent + 1 + (len(after) - len(after.lstrip()))
            lines[i] = (col, text)
            val, i = _parse_map(lines, i, col)
            out.append(val)
        else:
            out.append(_scalar(text))
            i += 1
    return out, i


def mini_yaml(text: str):
    lines = []
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise ValueError("tab indentation")
        lines.append((len(raw) - len(raw.lstrip(" ")), raw.strip()))
    if not lines:
        return {}
    obj, i = _parse_node(lines, 0, lines[0][0])
    if i < len(lines):
        raise ValueError(f"could not parse line: {lines[i][1]!r}")
    return obj


def _normalize(obj):
    if isinstance(obj, dict):
        return {str(k): _normalize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalize(v) for v in obj]
    if isinstance(obj, (dt.datetime, dt.date)):
        return obj.isoformat()
    return obj


def load_yaml(text: str):
    try:
        import yaml  # type: ignore
    except ImportError:
        return mini_yaml(text)
    return _normalize(yaml.safe_load(text))


# --------------------------------------------------------------------------- documents

class Doc:
    def __init__(self, path: Path, vault: "Vault"):
        self.path = path
        self.vault = vault
        self.data = path.read_bytes()
        head, body = split_frontmatter(self.data)
        self.text, self.body = to_text(self.data), to_text(body)
        self.fm: dict = {}
        self.fm_text: str | None = None
        self.fm_error: str | None = None
        m = FM_RE.match(to_text(head))
        if m:
            self.fm_text = m.group(1)
            try:
                parsed = load_yaml(self.fm_text)
                if parsed is None:
                    parsed = {}
                if not isinstance(parsed, dict):
                    raise ValueError("frontmatter is not a mapping")
                self.fm = parsed
            except Exception as exc:  # noqa: BLE001
                self.fm_error = str(exc).splitlines()[0]

    @property
    def rel(self) -> str:
        return self.path.relative_to(self.vault.root).as_posix()

    @property
    def title(self) -> str:
        t = self.fm.get("title")
        return str(t) if t else self.path.stem.replace("-", " ").title()

    @property
    def description(self) -> str:
        d = self.fm.get("description")
        return " ".join(str(d).split()) if d else ""

    def tags(self) -> list[str]:
        t = self.fm.get("tags") or []
        return [str(x) for x in (t if isinstance(t, list) else [t])]

    def declared_domains(self) -> list[str]:
        """`x-wiki-domains` as written (a single string counts as a one-item list)."""
        v = self.fm.get("x-wiki-domains") or []
        return list(dict.fromkeys(str(x).strip() for x in (v if isinstance(v, list) else [v]) if x))

    def domains(self) -> list[str]:
        """Configured domains this page belongs to: the declared ones, plus the folder it lives in."""
        known = self.vault.domains()
        out = [x for x in self.declared_domains() if x in known]
        home = self.vault.domain_of(self.path)
        return out if home is None or home in out else [home, *out]

    def sources(self) -> list[dict]:
        s = self.fm.get("sources") or []
        if not isinstance(s, list):
            s = [s]
        out = []
        for e in s:
            out.append(e if isinstance(e, dict) else {"resource": str(e)})
        return out

    def verified(self) -> list[dict]:
        v = self.fm.get("verified")
        if v is None:
            return []
        if isinstance(v, dict):
            return [v]
        return [e for e in v if isinstance(e, dict)] if isinstance(v, list) else []

    def generated(self) -> dict:
        g = self.fm.get("generated")
        return g if isinstance(g, dict) else {}

    def links(self):
        """(kind, target, is_image) for markdown links and wikilinks outside code."""
        body = strip_code(self.body)
        for m in MD_LINK_RE.finditer(body):
            yield "md", m.group(3), bool(m.group(1))
        for m in WIKILINK_RE.finditer(body):
            yield "wiki", m.group(1), False

    def line_count(self) -> int:
        return self.text.count("\n") + 1


class Vault:
    def __init__(self, root: Path):
        self.root = root.resolve()
        cfg_path = self.root / "llmwiki.toml"
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if cfg_path.exists():
            with cfg_path.open("rb") as fh:
                user = tomllib.load(fh)
            for section, values in user.items():
                if isinstance(values, dict) and section in cfg and section != "types":
                    cfg[section].update(values)
                else:
                    cfg[section] = values
        self.cfg = cfg
        self.bundle = self.root / cfg["vault"].get("bundle", "wiki")
        self.raw = self.root / "raw"
        self.inbox = self.root / "inbox"
        self.archive = self.root / "archive"
        self._docs: dict[Path, Doc] = {}
        clash = set(cfg.get("domains") or {}) & set(cfg["types"].values())
        if clash:
            sys.exit(f"error: domain name(s) also used as type folders: {', '.join(sorted(clash))}")

    # discovery
    @staticmethod
    def find(explicit: str | None) -> "Vault":
        start = explicit or os.environ.get("LLMWIKI_VAULT")
        if start:
            p = Path(start).expanduser()
            if not (p / "llmwiki.toml").exists():
                sys.exit(f"error: no llmwiki.toml in {p}")
            return Vault(p)
        here = Path.cwd().resolve()
        for d in [here, *here.parents]:
            if (d / "llmwiki.toml").exists():
                return Vault(d)
        sys.exit("error: no llmwiki.toml found at or above the working directory "
                 "(use --vault, LLMWIKI_VAULT, or run `init`)")

    def doc(self, path: Path) -> Doc:
        path = path.resolve()
        if path not in self._docs:
            self._docs[path] = Doc(path, self)
        return self._docs[path]

    def md_files(self, base: Path) -> list[Path]:
        if not base.exists():
            return []
        return sorted(p for p in base.rglob("*.md") if not any(part.startswith(".") for part in p.relative_to(self.root).parts))

    def concepts(self) -> list[Doc]:
        return [self.doc(p) for p in self.md_files(self.bundle) if p.name not in RESERVED]

    def type_dirs(self) -> dict[str, str]:
        return dict(self.cfg.get("types", {}))

    # domains ------------------------------------------------------------
    def domains(self) -> dict[str, dict]:
        """[domains] in llmwiki.toml: name = "description" or name = {title, description}."""
        out = {}
        for name, val in (self.cfg.get("domains") or {}).items():
            if isinstance(val, dict):
                out[name] = {"title": val.get("title") or name.replace("-", " ").title(),
                             "description": str(val.get("description", ""))}
            else:
                out[name] = {"title": name.replace("-", " ").title(), "description": str(val)}
        return out

    @property
    def domain_mode(self) -> bool:
        return bool(self.domains())

    def index_depth(self) -> int:
        return 3 if int(self.cfg.get("layout", {}).get("index_depth", 2)) >= 3 else 2

    @property
    def domain_folders(self) -> bool:
        """Whether `new` files pages in wiki/<domain>/. Pages may live outside a domain folder either way."""
        return self.domain_mode and bool(self.cfg.get("layout", {}).get("domain_folders", True))

    def domain_of(self, path: Path) -> str | None:
        """A page's home: the domain folder it lives in, or None. Membership is Doc.domains()."""
        if not self.domain_mode or not self.in_bundle(path.resolve()):
            return None
        parts = path.resolve().relative_to(self.bundle.resolve()).parts
        return parts[0] if len(parts) > 1 and parts[0] in self.domains() else None

    def section_of(self, path: Path) -> str:
        """The page's type folder, wherever the page lives: first folder below its home or the bundle root."""
        parts = path.resolve().relative_to(self.bundle.resolve()).parts
        parts = parts[1:] if self.domain_of(path) else parts
        return parts[0] if len(parts) > 1 else ""

    def type_folder(self, typ: str, domain: str | None = None) -> Path:
        base = self.bundle / domain if (self.domain_mode and domain) else self.bundle
        return base / self.type_dirs()[typ]

    def pick_domains(self, explicit: str | None, required: bool = False) -> list[str]:
        """Parse `--domain a,b`. The first one is the suggested home."""
        doms = self.domains()
        names = list(dict.fromkeys(x.strip() for x in (explicit or "").split(",") if x.strip()))
        if names and not doms:
            sys.exit("error: --domain given but llmwiki.toml has no [domains]")
        unknown = [n for n in names if n not in doms]
        if unknown:
            sys.exit(f"error: unknown domain `{', '.join(unknown)}`; known: {', '.join(doms)}")
        if required and doms and not names:
            if len(doms) > 1:
                sys.exit(f"error: --domain is required; one or more of: {', '.join(doms)}")
            return list(doms)
        return names

    def author(self, by: str | None) -> str:
        """Who signs a new page or draft."""
        return signer(by, self.cfg["vault"]["default_actor"], self.cfg["vault"]["agent_actor"])

    def resolve_link(self, src: Path, target: str) -> Path | None:
        """Resolve an OKF path value: '/x' from bundle root, else relative to src's folder."""
        if SCHEME_RE.match(target) or target.startswith("#"):
            return None
        target = unquote(target.split("#", 1)[0].split("?", 1)[0])
        if not target:
            return None
        if target.startswith("/"):
            return (self.bundle / target.lstrip("/")).resolve()
        return (src.parent / target).resolve()

    def in_bundle(self, p: Path) -> bool:
        try:
            p.relative_to(self.bundle)
            return True
        except ValueError:
            return False


# --------------------------------------------------------------------------- frontmatter edits (textual, lossless)

def fm_insert(text: str, lines_to_add: list[str]) -> str:
    m = FM_RE.match(text)
    addition = "\n".join(lines_to_add)
    if not m:
        return f"---\n{addition}\n---\n{text}"
    start, end = m.span(1)
    return text[:end] + "\n" + addition + text[end:]


def fm_set_scalar(text: str, key: str, value: str) -> str:
    m = FM_RE.match(text)
    if not m:
        return fm_insert(text, [f"{key}: {value}"])
    block = m.group(1)
    pat = re.compile(rf"^{re.escape(key)}:.*$", re.M)
    if pat.search(block):
        block = pat.sub(f"{key}: {value}", block, count=1)
        s, e = m.span(1)
        return text[:s] + block + text[e:]
    return fm_insert(text, [f"{key}: {value}"])


def fm_remove_keys(text: str, keys: list[str]) -> str:
    m = FM_RE.match(text)
    if not m:
        return text
    out, skip = [], False
    for line in m.group(1).split("\n"):
        top = re.match(r"^([A-Za-z0-9_.-]+):", line)
        if top:
            skip = top.group(1) in keys
        elif line and not line.startswith((" ", "-")):
            skip = False
        if not skip:
            out.append(line)
    s, e = m.span(1)
    return text[:s] + "\n".join(out) + text[e:]


def fm_set_list(text: str, key: str, items: list[str]) -> str:
    """Set `key: [a, b]` in place (inline or block list), or add it at the end."""
    new = f"{key}: [{', '.join(items)}]"
    m = FM_RE.match(text)
    if not m:
        return fm_insert(text, [new])
    out, skip, done = [], False, False
    for line in m.group(1).split("\n"):
        top = re.match(r"^([A-Za-z0-9_.-]+):", line)
        if top:
            skip = top.group(1) == key
            if skip and not done:
                out.append(new)
                done = True
        elif line and not line.startswith((" ", "-")):
            skip = False
        if not skip:
            out.append(line)
    if not done:
        out.append(new)
    s, e = m.span(1)
    return text[:s] + "\n".join(out) + text[e:]


def fm_append_list_item(text: str, key: str, item_lines: list[str]) -> str:
    """Append a mapping item to a block list `key:` (creating it if absent)."""
    m = FM_RE.match(text)
    if not m:
        return fm_insert(text, [f"{key}:"] + item_lines)
    block_lines = m.group(1).split("\n")
    idx = next((n for n, l in enumerate(block_lines) if re.match(rf"^{re.escape(key)}:", l)), None)
    if idx is None:
        block_lines += [f"{key}:"] + item_lines
    else:
        rest = block_lines[idx].split(":", 1)[1].strip()
        if rest and rest != "[]":
            # inline value -> convert to block list via parsed data
            existing = _scalar(rest)
            existing = existing if isinstance(existing, list) else [existing]
            conv = []
            for e in existing:
                if isinstance(e, dict):
                    keys = list(e.items())
                    conv.append(f"  - {keys[0][0]}: {keys[0][1]}")
                    conv += [f"    {k}: {v}" for k, v in keys[1:]]
            block_lines[idx:idx + 1] = [f"{key}:"] + conv
        else:
            block_lines[idx] = f"{key}:"
        end = idx + 1
        while end < len(block_lines) and (block_lines[end].startswith((" ", "-")) or not block_lines[end].strip()):
            end += 1
        block_lines[end:end] = item_lines
    s, e = m.span(1)
    return text[:s] + "\n".join(block_lines) + text[e:]


def edit_frontmatter(data: bytes, edit) -> bytes:
    """Apply a text edit to the frontmatter of a source; every byte of its body stays as it is."""
    head, body = split_frontmatter(data)
    text = edit(head.decode("utf-8", "surrogateescape").replace("\r\n", "\n"))
    if b"\r\n" in head:
        text = text.replace("\n", "\r\n")
    return text.encode("utf-8", "surrogateescape") + body


# --------------------------------------------------------------------------- log

def parse_log(text: str):
    """Return (preamble_lines, [(date, [entry_lines])], problems)."""
    pre, groups, problems = [], [], []
    current = None
    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith("## "):
            m = DATE_HEADING_RE.match(line)
            if not m:
                problems.append(f"line {n}: log heading is not '## YYYY-MM-DD': {line!r}")
                continue
            current = (m.group(1), [])
            groups.append(current)
        elif current is None:
            pre.append(line)
        else:
            current[1].append(line)
    dates = [g[0] for g in groups]
    if dates != sorted(dates, reverse=True):
        problems.append("log date groups are not newest-first")
    if len(dates) != len(set(dates)):
        problems.append("log has duplicate date headings")
    for d, lines in groups:
        for line in lines:
            if line.strip() and not re.match(r"^\s*([*+-]|\d+\.)\s", line) and not line.startswith("  "):
                problems.append(f"{d}: non-bulleted log line: {line.strip()[:60]!r}")
                break
    return pre, groups, problems


def render_log(pre, groups) -> str:
    out = list(pre)
    while out and not out[-1].strip():
        out.pop()
    for d, lines in groups:
        body = list(lines)
        while body and not body[-1].strip():
            body.pop()
        while body and not body[0].strip():
            body.pop(0)
        out += ["", f"## {d}", ""] + body
    return "\n".join(out).rstrip() + "\n"


def count_entries(groups) -> int:
    return sum(1 for _, lines in groups for l in lines if re.match(r"^\s*[*+-]\s", l) and not l.startswith("  "))


# --------------------------------------------------------------------------- commands

def domain_views(names: list[str]) -> str:
    """Obsidian Bases views for pages.base: one per domain. Bases can't group by single list items."""
    if not names:
        return ""
    prop = 'list(note["x-wiki-domains"])'
    views = [(n.replace("-", " ").title(), [f'{prop}.contains("{n}")']) for n in names]
    views += [("In 2+ domains", [f"{prop}.length > 1"]),
              ("No domain", ['!file.hasProperty("x-wiki-domains")', f"{prop}.isEmpty()"])]
    cols = "".join(f"      - {c}\n" for c in ("file.name", "note.type", "note.x-wiki-domains", "file.folder", "note.status"))
    return "".join(f"  - type: table\n    name: {t}\n    filters:\n      or:\n" +
                   "".join(f"        - '{f}'\n" for f in filters) + f"    order:\n{cols}"
                   for t, filters in views).rstrip("\n")


def update_tools(target: Path):
    """Replace only the vault's script: what the human changed or removed stays that way."""
    if not (target / "llmwiki.toml").exists():
        sys.exit(f"error: no llmwiki.toml in {target}; --update-tools needs an existing vault")
    dest = target / "tools" / "llmwiki.py"
    dest.parent.mkdir(exist_ok=True)
    shutil.copy2(Path(__file__).resolve(), dest)
    print(f"updated {dest} to version {__version__}; nothing else changed")


def advise_gitattributes(target: Path, needed: list[str]):
    """The last matching rule wins in .gitattributes, so nothing may follow the one for raw/."""
    rules = [line.strip() for line in to_text((target / ".gitattributes").read_bytes()).splitlines()]
    rules = [line for line in rules if line and not line.startswith("#")]
    if needed[0] not in rules or rules[-1] != needed[1]:
        print("  .gitattributes: add these lines at the end, in this order, so that Git never changes a source:")
        for line in needed:
            print(f"    {line}")


def cmd_init(args):
    target = Path(args.path).expanduser().resolve()
    assets = Path(__file__).resolve().parent.parent / "assets" / "vault"
    if not assets.exists():
        sys.exit(f"error: assets not found at {assets} (run init from the skill copy of llmwiki.py)")
    if args.update_tools:
        return update_tools(target)
    dom_names = [slugify(x) for x in (args.domains or "").split(",") if x.strip()]
    clash = set(dom_names) & set(DEFAULT_CONFIG["types"].values())
    if clash:
        sys.exit(f"error: domain name(s) also used as type folders: {', '.join(sorted(clash))}")
    folders = not args.no_domain_folders
    dom_toml = "\n".join(f'{n} = {{ title = "{n.replace("-", " ").title()}", description = "TODO" }}'
                         for n in dom_names) or "# linux = { title = \"Linux sysadmin\", description = \"...\" }"
    view_names = dom_names or (list(Vault(target).domains()) if (target / "llmwiki.toml").exists() else [])
    domain = one_line(args.domain) or "TODO: describe the domain"
    known = Vault(target).cfg if (target / "llmwiki.toml").exists() else DEFAULT_CONFIG
    # the log entry is only written with a new log.md
    signed = "" if (target / "wiki" / "log.md").exists() else signer(None, args.actor, known["vault"]["agent_actor"])
    # applied in this order: the quoted placeholders before the bare ones
    subs = {"{{DOMAIN_FOLDERS}}": str(folders).lower(), "{{DOMAIN_VIEWS}}": domain_views(view_names),
            '"{{DOMAIN}}"': quoted(domain), "{{DOMAIN}}": domain, "{{ACTOR}}": check_actor(args.actor), "{{SIGNED}}": signed,
            "{{DOMAINS_TOML}}": dom_toml,
            "{{DATE}}": today(), "{{NOW}}": now_iso(), '"{{TITLE}}"': quoted(args.title or target.name)}
    created, skipped = [], []
    for src in sorted(assets.rglob("*")):
        rel = src.relative_to(assets)
        dest = target / (f".{rel}" if rel.as_posix() in ("gitignore", "gitattributes") else rel)
        if src.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
            continue
        if dest.exists():
            skipped.append(dest.relative_to(target).as_posix())
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_text(encoding="utf-8")
        for k, v in subs.items():
            data = data.replace(k, v)
        dest.write_text(data, encoding="utf-8")
        created.append(dest.relative_to(target).as_posix())
    type_dirs = list(DEFAULT_CONFIG["types"].values())
    wiki_dirs = ([f"wiki/{n}/{t}" for n in dom_names for t in type_dirs] if dom_names and folders
                 else [f"wiki/{t}" for t in type_dirs])
    for d in ["inbox", "raw/articles", "raw/papers", "raw/transcripts", "raw/notes", "raw/assets",
              *wiki_dirs, "archive", "tools"]:
        (target / d).mkdir(parents=True, exist_ok=True)
        keep = target / d / ".gitkeep"
        if not any((target / d).iterdir()):
            keep.touch()
    tool_dest = target / "tools" / "llmwiki.py"
    if not tool_dest.exists():
        shutil.copy2(Path(__file__).resolve(), tool_dest)
        created.append("tools/llmwiki.py")
    claude = target / "CLAUDE.md"
    if not claude.exists() and not claude.is_symlink():
        try:
            claude.symlink_to("AGENTS.md")
        except OSError:
            shutil.copy2(target / "AGENTS.md", claude)
        created.append("CLAUDE.md -> AGENTS.md")
    if dom_names:
        v = Vault(target)
        for ip, content in index_plan(v).items():
            if ip.exists() and ip.relative_to(target).as_posix() not in created:
                continue
            ip.parent.mkdir(parents=True, exist_ok=True)
            ip.write_text(content, encoding="utf-8")
            created.append(ip.relative_to(target).as_posix())
    print(f"vault: {target}")
    for c in created:
        print(f"  created {c}")
    for s in skipped:
        print(f"  kept    {s} (exists)")
    advise_gitattributes(target, (assets / "gitattributes").read_text(encoding="utf-8").splitlines())


def cmd_status(args, vault: Vault):
    v = vault.cfg["vault"]
    print(f"vault:   {vault.root}")
    print(f"domain:  {v.get('domain') or '(unset)'}")
    print(f"bundle:  {vault.bundle.relative_to(vault.root)}/ (OKF {v.get('okf_version')})")
    concepts = vault.concepts()
    by_type = Counter(str(d.fm.get("type", "?")) for d in concepts)
    print(f"pages:   {len(concepts)} " + ", ".join(f"{t}={n}" for t, n in sorted(by_type.items())))
    if vault.domain_mode:
        by_dom = Counter(x for d in concepts for x in (d.domains() or ["(unfiled)"]))
        shared = sum(1 for d in concepts if len(d.domains()) > 1)
        print(f"domains: index_depth={vault.index_depth()}; " +
              ", ".join(f"{name}={by_dom.get(name, 0)}" for name in vault.domains()) +
              (f", (unfiled)={by_dom['(unfiled)']}" if by_dom.get("(unfiled)") else "") +
              (f" ({shared} page(s) in 2+ domains)" if shared else ""))
    drafts = vault.md_files(vault.inbox)
    print(f"inbox:   {len(drafts)} draft(s)")
    log = vault.bundle / "log.md"
    if log.exists():
        _, groups, _ = parse_log(log.read_text(encoding="utf-8"))
        print("\nrecent log:")
        shown = 0
        for d, lines in groups:
            for l in lines:
                if re.match(r"^\s*[*+-]\s", l):
                    print(f"  {d} {l.strip()[2:]}")
                    shown += 1
                    if shown >= args.n:
                        break
            if shown >= args.n:
                break
    findings = run_lint(vault)
    sev = Counter(f["severity"] for f in findings)
    print("\nlint:    " + (", ".join(f"{k}={sev[k]}" for k in SEVERITY_ORDER if sev[k]) or "clean"))


def run_lint(vault: Vault, trust: bool = False) -> list[dict]:
    cfg, lim = vault.cfg, vault.cfg["limits"]
    taxonomy = set(cfg.get("tags", {}).get("taxonomy", []) or [])
    types = vault.type_dirs()
    F: list[dict] = []

    def add(check, severity, path, msg, fix=""):
        F.append({"check": check, "severity": severity, "path": path, "message": msg, "fix": fix})

    concepts = vault.concepts()
    concept_paths = {d.path for d in concepts}
    inbound: dict[Path, set] = defaultdict(set)
    raw_ingested: dict[Path, dt.datetime] = {}
    same_name: dict[tuple, list[Doc]] = defaultdict(list)

    # raw sources: drift + stamping
    for p in vault.md_files(vault.raw):
        d = vault.doc(p)
        if d.fm_error:
            add("raw-frontmatter", "medium", d.rel, f"unparseable frontmatter: {d.fm_error}")
            continue
        stored = d.fm.get("sha256")
        if not stored:
            add("raw-unstamped", "low", d.rel, "raw source has no sha256", f"llmwiki.py raw stamp {d.rel}")
        elif str(stored) != body_sha256(d.data):
            add("source-drift", "medium", d.rel, "raw body changed since it was stamped (raw/ is immutable)",
                "if the edit was intentional: llmwiki.py raw stamp --force; then re-ingest")
        t = parse_time(d.fm.get("ingested"))
        if t:
            raw_ingested[p.resolve()] = t

    now = dt.datetime.now(dt.timezone.utc)
    for d in concepts:
        rel = d.rel
        if d.fm_text is None:
            add("okf-frontmatter", "error", rel, "no YAML frontmatter (OKF §11 requires it)")
            continue
        if d.fm_error:
            add("okf-frontmatter", "error", rel, f"unparseable frontmatter: {d.fm_error}")
            continue
        typ = d.fm.get("type")
        if not typ or not str(typ).strip():
            add("okf-type", "error", rel, "missing or empty `type` (OKF §11)")
        elif str(typ) not in types:
            add("type-unknown", "low", rel, f"type `{typ}` is not in llmwiki.toml [types]")
        else:
            expected = vault.type_folder(str(typ), vault.domain_of(d.path))
            if expected.resolve() not in d.path.resolve().parents:
                add("type-folder", "low", rel,
                    f"type `{typ}` pages belong in {expected.relative_to(vault.bundle).as_posix()}/")
            if vault.domain_mode and d.fm.get("status") != "deprecated":
                same_name[(str(typ), d.path.name)].append(d)
        if vault.domain_mode:
            declared, home = d.declared_domains(), vault.domain_of(d.path)
            known = ", ".join(vault.domains())
            for x in declared:
                if x not in vault.domains():
                    add("domain", "medium", rel, f"domain `{x}` is not in llmwiki.toml [domains] ({known})",
                        "fix the spelling, or ask the human to add it to [domains]; don't drop it")
            if not d.domains():
                add("domain", "medium", rel, f"page has no domain ({known})", f"llmwiki.py domains set {rel} <domain>")
            elif home and home not in declared:
                add("domain", "low", rel, f"page is in {home}/ but `x-wiki-domains` doesn't list `{home}`",
                    "llmwiki.py domains sync")
            if len(declared) > lim["max_page_domains"]:
                add("domain", "info", rel, f"{len(declared)} domains (> {lim['max_page_domains']})",
                    "for the human to review; agents don't remove domains")
        for key in ("title", "description", "tags", "sources", "generated"):
            if d.fm.get(key) in (None, "", []):
                sev = "low" if key in ("tags", "sources") and str(typ) in ("query", "playbook") else "medium"
                add("frontmatter-field", sev, rel, f"missing `{key}`")
        status = d.fm.get("status", "stable")
        if status not in ("draft", "stable", "deprecated"):
            add("okf-status", "medium", rel, f"status `{status}` is not draft|stable|deprecated")
        g = d.generated()
        if d.fm.get("generated") is not None and (not g.get("by") or not parse_time(g.get("at"))):
            add("generated", "medium", rel, "`generated` needs `by` and an RFC 3339 `at`")
        for tag in d.tags():
            if taxonomy and tag not in taxonomy:
                add("tag-taxonomy", "low", rel, f"tag `{tag}` not in taxonomy", "add it to llmwiki.toml [tags] first")
        # links
        outbound = set()
        for kind, target, is_img in d.links():
            if kind == "wiki":
                add("wikilink", "medium", rel, f"wikilink [[{target}]] inside the bundle; use a relative markdown link")
                continue
            resolved = vault.resolve_link(d.path, target)
            if resolved is None:
                continue
            if not resolved.exists():
                add("broken-link", "high", rel, f"link target not found: {target}")
                continue
            if resolved in concept_paths and resolved != d.path.resolve() and not is_img:
                outbound.add(resolved)
                inbound[resolved].add(d.path.resolve())
        for key in ("superseded_by", "resource"):
            val = d.fm.get(key)
            if isinstance(val, str) and val and not SCHEME_RE.match(val):
                r = vault.resolve_link(d.path, val)
                if r is not None and not r.exists():
                    add("broken-link", "high", rel, f"`{key}` path not found: {val}")
                elif r in concept_paths:
                    inbound[r].add(d.path.resolve())
        if status == "deprecated" and not d.fm.get("superseded_by"):
            add("deprecated", "low", rel, "deprecated page without `superseded_by`")
        if len(outbound) < lim["min_outbound_links"] and status != "deprecated":
            add("outbound-links", "low", rel, f"{len(outbound)} outbound wiki link(s); minimum is {lim['min_outbound_links']}")
        # contradictions / contested
        contra = d.fm.get("x-wiki-contradictions") or []
        for c in (contra if isinstance(contra, list) else [contra]):
            r = vault.resolve_link(d.path, str(c))
            if r is not None and not r.exists():
                add("broken-link", "high", rel, f"x-wiki-contradictions path not found: {c}")
        if d.fm.get("x-wiki-contested") is True or contra:
            add("contested", "medium", rel, "page has unresolved contradictions", "review with the user")
        # provenance
        src_ids = {str(s.get("id")) for s in d.sources() if s.get("id")}
        for s in d.sources():
            if not s.get("resource"):
                add("sources", "medium", rel, "a `sources` entry has no `resource` (OKF §5.1)")
        refs = set(FOOTREF_RE.findall(strip_code(d.body)))
        for ref in sorted(refs - src_ids):
            add("footnote-source", "medium", rel, f"footnote [^{ref}] has no matching `sources` id")
        if len(d.sources()) >= 3 and not refs:
            add("provenance", "low", rel, "3+ sources but no [^id] citations in the body")
        # confidence
        conf = d.fm.get("x-wiki-confidence")
        if conf == "low":
            add("confidence", "low", rel, "confidence: low — find corroboration or keep flagged")
        elif conf is None and len(d.sources()) == 1:
            add("confidence", "info", rel, "single-source page without x-wiki-confidence")
        # staleness
        sa = parse_time(d.fm.get("stale_after"))
        if sa and now >= sa:
            add("stale", "medium", rel, f"stale_after {d.fm.get('stale_after')} has passed")
        gen_at = parse_time(g.get("at"))
        if gen_at:
            newest = None
            for s in d.sources():
                rp = s.get("x-wiki-raw")
                if rp:
                    r = (vault.root / str(rp)).resolve()
                    t = raw_ingested.get(r)
                    if t and (newest is None or t > newest):
                        newest = t
            if newest and (newest - gen_at).days > lim["stale_days"]:
                add("stale", "medium", rel, f"content is {(newest - gen_at).days} days older than its newest source")
        # size
        if d.line_count() > lim["max_page_lines"]:
            add("page-size", "low", rel, f"{d.line_count()} lines (> {lim['max_page_lines']}); consider splitting")
        # trust
        if trust:
            tier, current = trust_tier(d)
            add("trust", "info", rel, f"{tier}" + ("" if current else " (stale verification ignored)"))

    for d in concepts:
        if d.fm_error or d.fm_text is None:
            continue
        if d.path.resolve() not in inbound and d.fm.get("status") != "deprecated":
            add("orphan", "medium", d.rel, "no inbound links from other wiki pages")
    for docs in same_name.values():
        for d in docs[1:]:
            add("duplicate-name", "low", d.rel, f"same type and file name as {docs[0].rel}",
                "same subject: merge them and list both domains; different subjects: rename one")

    # indexes
    idx = vault.bundle / "index.md"
    plan = index_plan(vault)
    if idx.exists():
        m = FM_RE.match(idx.read_text(encoding="utf-8"))
        if m:
            try:
                ifm = load_yaml(m.group(1)) or {}
            except Exception as exc:  # noqa: BLE001
                ifm = {}
                add("okf-index", "error", "wiki/index.md", f"unparseable frontmatter: {exc}")
            extra = set(ifm) - {"okf_version", "title", "description", "license"}
            if extra:
                add("okf-index", "low", "wiki/index.md", f"unexpected root index frontmatter keys: {sorted(extra)}")
            if str(ifm.get("okf_version", "")) != str(vault.cfg["vault"].get("okf_version")):
                add("okf-index", "low", "wiki/index.md", "okf_version missing or differs from llmwiki.toml")
    listed: dict[Path, set] = {}
    for ip in [p for p in vault.md_files(vault.bundle) if p.name == "index.md"]:
        irel = ip.relative_to(vault.root).as_posix()
        itext = ip.read_text(encoding="utf-8")
        m = FM_RE.match(itext)
        if m and ip.resolve() != idx.resolve():
            add("okf-index", "error", irel, "sub-folder index.md must not have frontmatter (OKF §8)")
        ibody = itext[m.end():] if m else itext
        if ibody.strip() and not re.search(r"^# ", ibody, re.M):
            add("okf-index", "error", irel, "index body needs `#` section headings (OKF §8)")
        targets = set()
        for x in MD_LINK_RE.finditer(ibody):
            r = vault.resolve_link(ip, x.group(3))
            if r is None:
                continue
            targets.add(r)
            if not r.exists():
                add("broken-link", "high", irel, f"index entry not found: {x.group(3)}")
        listed[ip.resolve().parent] = targets
        if ip.resolve() not in {k.resolve() for k in plan}:
            add("index-extra", "low", irel, "index.md not produced by the current layout",
                "llmwiki.py index (removes generated ones)")
    missing_page = False
    for d in concepts:
        for folder in index_folders(vault, d):
            if d.path.resolve() not in listed.get(folder.resolve(), set()):
                missing_page = True
                where = (folder / "index.md").relative_to(vault.root).as_posix()
                add("index-missing", "medium", d.rel, f"not listed in {where}", "llmwiki.py index")
    for ip, content in plan.items():
        if not ip.exists():
            add("index-missing", "medium", ip.relative_to(vault.root).as_posix(), "index.md missing", "llmwiki.py index")
        elif not missing_page and ip.read_text(encoding="utf-8") != content:
            add("index-stale", "low", ip.relative_to(vault.root).as_posix(),
                "out of date (titles, descriptions or domains changed)", "llmwiki.py index")

    # log
    log = vault.bundle / "log.md"
    if log.exists():
        _, groups, problems = parse_log(log.read_text(encoding="utf-8"))
        for pr in problems:
            add("okf-log", "error", "wiki/log.md", pr)
        n = count_entries(groups)
        if n > lim["log_rotate_entries"]:
            add("log-rotate", "low", "wiki/log.md", f"{n} entries (> {lim['log_rotate_entries']})", "llmwiki.py log rotate")

    # inbox
    for p in vault.md_files(vault.inbox):
        d = vault.doc(p)
        if d.fm_error:
            add("inbox", "low", d.rel, f"unparseable frontmatter: {d.fm_error}")
        elif not d.fm.get("type") or not d.fm.get("title"):
            add("inbox", "low", d.rel, "draft is missing `type` or `title`")
    drafts = len(vault.md_files(vault.inbox))
    if drafts:
        add("inbox-backlog", "info", "inbox/", f"{drafts} draft(s) awaiting triage")

    F.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["check"], f["path"]))
    return F


def trust_tier(d: Doc) -> tuple[str, bool]:
    gen_at = parse_time(d.generated().get("at"))
    events = d.verified()
    current = [e for e in events if gen_at is None or ((t := parse_time(e.get("at"))) and t >= gen_at)]
    stale_ignored = len(current) < len(events)
    if any(str(e.get("by", "")).startswith("human:") for e in current):
        return "human-reviewed", not stale_ignored
    if current:
        return "machine-confirmed", not stale_ignored
    return "unverified", not stale_ignored


def cmd_lint(args, vault: Vault):
    findings = run_lint(vault, trust=args.trust)
    if args.json:
        print(json.dumps(findings, indent=2))
    else:
        if not findings:
            print("lint: clean")
        last = None
        for f in findings:
            if f["severity"] != last:
                last = f["severity"]
                print(f"\n[{last.upper()}]")
            fix = f"  -> {f['fix']}" if f["fix"] else ""
            print(f"  {f['check']:<16} {f['path']}: {f['message']}{fix}")
        sev = Counter(f["severity"] for f in findings)
        print("\nsummary: " + (", ".join(f"{k}={sev[k]}" for k in SEVERITY_ORDER if sev[k]) or "clean"))
    sev = {f["severity"] for f in findings}
    if "error" in sev:
        return 2
    if "high" in sev:
        return 1
    return 0


TYPE_LABELS = {"entity": "Entities", "concept": "Concepts", "comparison": "Comparisons",
               "query": "Queries", "summary": "Summaries",
               "playbook": "Playbooks", "reference": "References"}
LABEL_ORDER = ["Entities", "Concepts", "Comparisons", "Queries", "Summaries", "Playbooks", "References"]


def looks_generated(text: str) -> bool:
    """True if a file has only `#` headings, `* ` bullets and blank lines (what `index` writes)."""
    return all(not l.strip() or l.startswith(("# ", "* ")) for l in text.splitlines())


def _root_frontmatter(vault: Vault) -> str:
    idx = vault.bundle / "index.md"
    if idx.exists():
        m = FM_RE.match(idx.read_text(encoding="utf-8"))
        if m:
            return m.group(0).rstrip("\n")
    v = vault.cfg["vault"]
    return (f"---\nokf_version: \"{v.get('okf_version')}\"\ntitle: {quoted(vault.root.name)}\n"
            f"description: {quoted(v.get('domain') or 'TODO')}\n---")


def _entry(d: Doc, base: Path) -> tuple[str, str]:
    relp = Path(os.path.relpath(d.path, base)).as_posix()
    dep = " (deprecated)" if d.fm.get("status") == "deprecated" else ""
    return d.title.lower(), f"* [{d.title}]({relp}) - {d.description or '(no description)'}{dep}"


def _label_for(folder: str, vault: Vault) -> str:
    dir_to_type = {v: k for k, v in vault.type_dirs().items()}
    key = dir_to_type.get(folder, folder) or "general"
    return TYPE_LABELS.get(key, key.replace("-", " ").title())


def _sections(pages: list[Doc], base: Path, vault: Vault) -> list[str]:
    """Group pages by type folder, wherever they live; links are relative to `base`."""
    groups: dict[str, list] = defaultdict(list)
    for d in pages:
        groups[_label_for(vault.section_of(d.path), vault)].append(_entry(d, base))
    labels = [l for l in LABEL_ORDER if l in groups] + sorted(l for l in groups if l not in LABEL_ORDER)
    out = []
    for label in labels:
        out += [f"# {label}", ""] + [line for _, line in sorted(groups[label])] + [""]
    return out or ["# Pages", "", "* (no pages yet)", ""]


def _join(lines: list[str]) -> str:
    return "\n".join(lines).rstrip() + "\n"


def index_folders(vault: Vault, d: Doc) -> list[Path]:
    """Folders whose index.md must list this page: one per domain it belongs to, else the bundle root."""
    sub = vault.section_of(d.path) if vault.index_depth() == 3 else ""
    return [vault.bundle / x / sub for x in d.domains()] or [vault.bundle]


def index_plan(vault: Vault) -> dict[Path, str]:
    """Every index.md the current layout should produce, mapped to its exact content.

    flat (no [domains]):  wiki/index.md lists every page by type.
    domains, depth 2:     wiki/index.md lists domains; wiki/<domain>/index.md lists its pages by type.
    domains, depth 3:     ... wiki/<domain>/index.md lists type folders; wiki/<domain>/<type>/index.md lists pages.
    A domain's index lists every page that belongs to it, including pages that live in another folder.
    Only wiki/index.md carries frontmatter (OKF §8).
    """
    concepts = vault.concepts()
    root = vault.bundle / "index.md"
    fm = _root_frontmatter(vault)
    if not vault.domain_mode:
        return {root: _join([fm, ""] + _sections(concepts, vault.bundle, vault))}
    plan: dict[Path, str] = {}
    doms = vault.domains()
    by_dom: dict[str | None, list[Doc]] = defaultdict(list)
    for d in concepts:
        for x in d.domains() or [None]:
            by_dom[x].append(d)
    root_lines = [fm, "", "# Domains", ""]
    for name, meta in doms.items():
        n = len(by_dom.get(name, []))
        desc = meta["description"] or "(no description)"
        root_lines.append(f"* [{meta['title']}]({name}/) - {desc} ({n} page{'s' if n != 1 else ''})")
    root_lines.append("")
    if by_dom.get(None):
        root_lines += ["# Unfiled", ""] + [line for _, line in sorted(_entry(d, vault.bundle) for d in by_dom[None])] + [""]
    plan[root] = _join(root_lines)
    depth = vault.index_depth()
    for name in doms:
        ddir = vault.bundle / name
        pages = by_dom.get(name, [])
        if depth == 2:
            plan[ddir / "index.md"] = _join(_sections(pages, ddir, vault))
            continue
        by_folder: dict[str, list[Doc]] = defaultdict(list)
        for d in pages:
            by_folder[vault.section_of(d.path)].append(d)
        lines = ["# Contents", ""]
        order = list(vault.type_dirs().values())
        for folder in sorted((f for f in by_folder if f), key=lambda f: (order.index(f) if f in order else 99, f)):
            n = len(by_folder[folder])
            lines.append(f"* [{_label_for(folder, vault)}]({folder}/) - {n} page{'s' if n != 1 else ''}")
            plan[ddir / folder / "index.md"] = _join([f"# {_label_for(folder, vault)}", ""] +
                                                     [line for _, line in sorted(_entry(d, ddir / folder) for d in by_folder[folder])])
        if len(lines) == 2:
            lines.append("* (no pages yet)")
        lines.append("")
        if by_folder.get(""):
            lines += ["# Pages", ""] + [line for _, line in sorted(_entry(d, ddir) for d in by_folder[""])] + [""]
        plan[ddir / "index.md"] = _join(lines)
    return plan


def cmd_index(args, vault: Vault):
    plan = index_plan(vault)
    planned = {p.resolve() for p in plan}
    stale_generated, kept = [], []
    for ip in vault.md_files(vault.bundle):
        if ip.name != "index.md" or ip.resolve() in planned:
            continue
        text = ip.read_text(encoding="utf-8")
        (stale_generated if looks_generated(text) else kept).append(ip)
    changed = [p for p, c in plan.items() if not p.exists() or p.read_text(encoding="utf-8") != c]
    root = (vault.bundle / "index.md").resolve()
    for p in list(changed):
        if p.exists() and p.resolve() != root and not looks_generated(p.read_text(encoding="utf-8")):
            changed.remove(p)
            kept.append(p)
    if args.check:
        if changed or stale_generated:
            for p in changed:
                print(f"out of date: {p.relative_to(vault.root).as_posix()}")
            for p in stale_generated:
                print(f"no longer used: {p.relative_to(vault.root).as_posix()}")
            print("index: run `llmwiki.py index`")
            return 1
        print("index: up to date")
        return 0
    for p in changed:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(plan[p], encoding="utf-8")
        print(f"index: wrote {p.relative_to(vault.root).as_posix()} ({plan[p].count('* [')} entries)")
    for p in stale_generated:
        p.unlink()
        print(f"index: removed {p.relative_to(vault.root).as_posix()} (not part of index_depth={vault.index_depth()})")
    for p in kept:
        print(f"index: kept {p.relative_to(vault.root).as_posix()} (hand-written; remove it yourself if unwanted)")
    if not changed and not stale_generated and not kept:
        print("index: unchanged")
    return 0


def read_log(vault: Vault):
    log = vault.bundle / "log.md"
    return log, *parse_log(log.read_text(encoding="utf-8") if log.exists() else "# Log\n")[:2]


def log_add(vault: Vault, action: str, message: str, by: str | None = None, domains: str | None = None,
            date: str | None = None):
    log, pre, groups = read_log(vault)
    dom = f" ({', '.join(vault.pick_domains(domains))})" if domains else ""
    entry = f"* **{one_line(action).capitalize()}**{dom} — {one_line(message)}"
    if by:
        entry += f" _(by {by})_"
    if re.search(r"\(by\s+human:", entry, re.I) and not caller_is_human():
        sys.exit("error: agents never write a human's signature in the log. Leave `(by human:...)` out.")
    d = date or today()
    group = next((g for g in groups if g[0] == d), None)
    if group:
        group[1].insert(0, entry)
    else:
        groups.append((d, [entry]))
        groups.sort(key=lambda g: g[0], reverse=True)
    log.write_text(render_log(pre, groups), encoding="utf-8")
    print(f"log: {d} {entry}")


def cmd_log(args, vault: Vault):
    log, pre, groups = read_log(vault)
    if args.log_cmd == "add":
        by = None if args.by is None else signer(args.by, None, None)
        log_add(vault, args.action, args.message, by, args.domain, args.date)
    elif args.log_cmd == "tail":
        shown = 0
        for d, lines in groups:
            for l in lines:
                if re.match(r"^\s*[*+-]\s", l):
                    print(f"{d} {l.strip()[2:]}")
                    shown += 1
                    if shown >= args.n:
                        return 0
    elif args.log_cmd == "rotate":
        keep_n = args.keep or vault.cfg["limits"]["log_rotate_entries"]
        kept, moved, count = [], [], 0
        for g in groups:
            n = sum(1 for l in g[1] if re.match(r"^\s*[*+-]\s", l))
            (kept if count < keep_n else moved).append(g)
            count += n
        if not moved:
            print("log: nothing to rotate")
            return 0
        vault.archive.mkdir(exist_ok=True)
        by_year = defaultdict(list)
        for g in moved:
            by_year[g[0][:4]].append(g)
        for year, gs in by_year.items():
            dest = vault.archive / f"log-{year}.md"
            old_pre, old_groups = (["# Log archive " + year], [])
            if dest.exists():
                old_pre, old_groups, _ = parse_log(dest.read_text(encoding="utf-8"))
            merged = {g[0]: g for g in old_groups}
            for g in gs:
                merged[g[0]] = (g[0], g[1] + (merged[g[0]][1] if g[0] in merged else []))
            dest.write_text(render_log(old_pre, sorted(merged.values(), key=lambda g: g[0], reverse=True)), encoding="utf-8")
            print(f"log: moved {len(gs)} date group(s) to {dest.relative_to(vault.root)}")
        log.write_text(render_log(pre, kept), encoding="utf-8")
    return 0


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", text)


def _hit(d: Doc, score: float) -> dict:
    hit = {"score": score, "path": d.rel, "title": d.title, "description": d.description}
    return hit | {"domains": d.domains()} if d.vault.domain_mode else hit


def cmd_search(args, vault: Vault):
    scope = {"wiki": [vault.bundle], "all": [vault.bundle, vault.raw, vault.inbox],
             "raw": [vault.raw], "inbox": [vault.inbox]}[args.scope]
    docs = [vault.doc(p) for base in scope for p in vault.md_files(base) if p.name not in RESERVED]
    if args.domain:
        want = set(vault.pick_domains(args.domain))
        docs = [d for d in docs if want <= set(d.domains())
                or (not vault.in_bundle(d.path) and not d.declared_domains())]
    query = args.query.strip()
    if query.startswith("tag:"):
        tag = query[4:]
        hits = [d for d in docs if tag in d.tags()]
        results = [_hit(d, 1.0) for d in hits]
    else:
        q = tokenize(query)
        corpus = []
        for d in docs:
            toks = tokenize(d.body)
            toks += tokenize(d.title) * 3 + tokenize(" ".join(d.tags())) * 2 + tokenize(d.description) * 2
            corpus.append((d, Counter(toks), len(toks)))
        N = len(corpus) or 1
        avg = sum(c[2] for c in corpus) / N
        df = Counter()
        for _, tf, _ in corpus:
            for t in set(q):
                if tf[t]:
                    df[t] += 1
        k1, b = 1.5, 0.75
        results = []
        for d, tf, length in corpus:
            score = 0.0
            for t in q:
                if not tf[t]:
                    continue
                idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * length / (avg or 1)))
            if score > 0:
                results.append(_hit(d, round(score, 3)))
        results.sort(key=lambda r: -r["score"])
    results = results[: args.n]
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        if not results:
            print("no matches")
        for r in results:
            print(f"{r['score']:>7}  {r['path']}  — {r['title']}" + (f": {r['description']}" if r["description"] else "") +
                  (f"  [{', '.join(r['domains'])}]" if r.get("domains") else ""))
    return 0


PAGE_TEMPLATE = """---
type: {type}
title: {title}
description: ""
tags: []
status: {status}
sources: []
generated:
  by: {by}
  at: {at}
x-wiki-created: {date}
{domains}---

# {heading}

{body}
"""

BODY_HINTS = {
    "entity": "## Overview\n\n## Key facts\n\n## Relationships\n\n## Sources\n",
    "concept": "## Definition\n\n## Current understanding\n\n## Open questions\n\n## Related\n",
    "comparison": "## What and why\n\n## Comparison\n\n| Dimension | A | B |\n|---|---|---|\n\n## Verdict\n\n## Sources\n",
    "query": "## Question\n\n## Answer\n\n## Pages used\n",
    "summary": "## Source\n\n## Key points\n\n## Entities and concepts\n",
    "playbook": "## Trigger\n\n## Before you start\n\nTested on:\n\n## Steps\n\n1. \n\n## Check the result\n\n## Undo\n\n## Related\n",
    "reference": "## Scope\n\n## Reference\n\n| Item | Value | Notes |\n|---|---|---|\n\n## Related\n",
}


def check_type(typ: str, vault: Vault):
    types = vault.type_dirs()
    if typ not in types:
        sys.exit(f"error: unknown type `{typ}`; known: {', '.join(types)}")


def cmd_new(args, vault: Vault):
    check_type(args.type, vault)
    slug = slugify(args.slug)
    home = args.home if args.home != "none" else None
    doms = vault.pick_domains(args.domain, required=home is None)
    if home:
        doms = vault.pick_domains(",".join([home, *doms]))
    elif args.home is None and vault.domain_folders:
        home = doms[0]
    dest = vault.type_folder(args.type, home) / f"{slug}.md"
    if dest.exists():
        sys.exit(f"error: {dest.relative_to(vault.root)} already exists")
    by = vault.author(args.by)
    dest.parent.mkdir(parents=True, exist_ok=True)
    title = args.title or args.slug.replace("-", " ").title()
    dest.write_text(PAGE_TEMPLATE.format(type=args.type, title=quoted(title), heading=one_line(title), status=args.status,
                                         by=by, at=now_iso(), date=today(),
                                         domains=f"x-wiki-domains: [{', '.join(doms)}]\n" if doms else "",
                                         body=BODY_HINTS.get(args.type, "")), encoding="utf-8")
    print(dest.relative_to(vault.root).as_posix())
    return 0


INBOX_TEMPLATE = """---
type: {type}
title: {title}
description: ""
status: draft
tags: []
sources: []
generated:
  by: {by}
  at: {at}
x-wiki-kind: {kind}
x-wiki-target: {target}
x-wiki-domains: [{domains}]
---

# {heading}

"""


def cmd_inbox(args, vault: Vault):
    if args.inbox_cmd == "new":
        check_type(args.type, vault)
        name = f"{today()}-{slugify(args.title)}.md"
        dest = vault.inbox / name
        if dest.exists():
            sys.exit(f"error: {dest.relative_to(vault.root)} already exists")
        by = vault.author(args.by)
        vault.inbox.mkdir(exist_ok=True)
        dest.write_text(INBOX_TEMPLATE.format(type=args.type, title=quoted(args.title), heading=one_line(args.title),
                                              by=by, at=now_iso(), kind=args.kind,
                                              target=quoted(args.target or ""),
                                              domains=", ".join(vault.pick_domains(args.domain))),
                         encoding="utf-8")
        print(dest.relative_to(vault.root).as_posix())
    elif args.inbox_cmd == "list":
        rows = []
        for p in vault.md_files(vault.inbox):
            d = vault.doc(p)
            rows.append({"path": d.rel, "title": d.title, "type": d.fm.get("type"),
                         "kind": d.fm.get("x-wiki-kind"), "target": d.fm.get("x-wiki-target") or "",
                         "domains": d.declared_domains(),
                         "by": d.generated().get("by"), "lines": d.line_count()})
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            if not rows:
                print("inbox: empty")
            for r in rows:
                tgt = f" -> {r['target']}" if r["target"] else ""
                dom = f" @{','.join(r['domains'])}" if r["domains"] else ""
                print(f"{r['path']}  [{r['type']}/{r['kind']}{dom}]  {r['title']}{tgt}  ({r['lines']} lines, by {r['by']})")
    elif args.inbox_cmd == "freeze":
        src = Path(args.file).resolve()
        _require_under(src, vault.inbox, "inbox")
        dest = vault.raw / "notes" / src.name
        if dest.exists():
            sys.exit(f"error: {dest.relative_to(vault.root)} already exists")
        data = src.read_bytes()
        stamp = [f"ingested: {today()}", f"sha256: {body_sha256(data)}"]
        data = edit_frontmatter(data, lambda head: fm_insert(fm_remove_keys(head, ["sha256", "ingested"]), stamp))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        src.unlink()
        print(f"frozen: {dest.relative_to(vault.root).as_posix()}")
        print(f"source id suggestion: note-{dest.stem}")
    elif args.inbox_cmd == "place":
        src = Path(args.file).resolve()
        _require_under(src, vault.inbox, "inbox")
        rel_dest = args.dest
        bundle_name = vault.bundle.relative_to(vault.root).as_posix() + "/"
        if rel_dest.startswith(bundle_name):
            rel_dest = rel_dest[len(bundle_name):]
        dest = (vault.bundle / rel_dest.lstrip("/")).resolve()
        if not vault.in_bundle(dest) or dest.suffix != ".md":
            sys.exit("error: dest must be a .md path inside the bundle, e.g. concepts/foo.md")
        if dest.exists():
            sys.exit(f"error: {dest.relative_to(vault.root)} already exists (merge by hand or freeze instead)")
        doms, home = vault.doc(src).declared_domains(), vault.domain_of(dest)
        text = fm_remove_keys(src.read_text(encoding="utf-8"), ["x-wiki-kind", "x-wiki-target"])
        if home and home not in doms:
            doms.insert(0, home)
        text = fm_set_list(text, "x-wiki-domains", doms) if doms else fm_remove_keys(text, ["x-wiki-domains"])
        if "x-wiki-created:" not in (FM_RE.match(text).group(1) if FM_RE.match(text) else ""):
            text = fm_insert(text, [f"x-wiki-created: {today()}"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        src.unlink()
        print(f"placed: {dest.relative_to(vault.root).as_posix()} (status unchanged; run index, log, lint)")
    elif args.inbox_cmd == "archive":
        src = Path(args.file).resolve()
        _require_under(src, vault.inbox, "inbox")
        dest = vault.archive / "inbox" / src.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), dest)
        print(f"archived: {dest.relative_to(vault.root).as_posix()}")
    return 0


def _require_under(p: Path, base: Path, label: str):
    try:
        p.relative_to(base.resolve())
    except ValueError:
        sys.exit(f"error: {p} is not inside {label}/")
    if not p.exists():
        sys.exit(f"error: {p} not found")


RAW_TEMPLATE = """---
title: {title}
source_url: {url}
ingested: {date}
sha256:
---

"""


def cmd_raw(args, vault: Vault):
    if args.raw_cmd == "new":
        folder = vault.raw / args.kind
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"{today()}-{slugify(args.title)}.md"
        if dest.exists():
            sys.exit(f"error: {dest.relative_to(vault.root)} already exists")
        dest.write_text(RAW_TEMPLATE.format(title=quoted(args.title), url=quoted(args.url) if args.url else "", date=today()),
                        encoding="utf-8")
        print(f"{dest.relative_to(vault.root).as_posix()}  (paste the body, then: llmwiki.py raw stamp <file>)")
    elif args.raw_cmd == "stamp":
        files = [Path(f).resolve() for f in args.files] if args.files else vault.md_files(vault.raw)
        for p in files:
            _require_under(p, vault.raw, "raw")
            d = vault.doc(p)
            digest = body_sha256(d.data)
            stored = d.fm.get("sha256")
            if stored and str(stored) == digest:
                continue
            if stored and not args.force:
                print(f"drift: {d.rel} (hash differs; use --force only if you edited it on purpose)")
                continue
            data = edit_frontmatter(d.data, lambda head: fm_set_scalar(head, "sha256", digest))
            if not d.fm.get("ingested"):
                data = edit_frontmatter(data, lambda head: fm_set_scalar(head, "ingested", today()))
            p.write_bytes(data)
            print(f"stamped: {d.rel}")
    return 0


def cmd_verify(args, vault: Vault):
    actor = signer(args.by, vault.cfg["vault"]["default_actor"], None)
    p = Path(args.page).resolve()
    if not vault.in_bundle(p) or not p.exists():
        sys.exit(f"error: {args.page} is not a page in {vault.bundle.relative_to(vault.root)}/")
    text = p.read_text(encoding="utf-8")
    text = fm_append_list_item(text, "verified", [f"  - by: {actor}", f"    at: {now_iso()}"])
    p.write_text(text, encoding="utf-8")
    vault._docs.pop(p, None)
    tier, _ = trust_tier(vault.doc(p))
    print(f"verified: {p.relative_to(vault.root).as_posix()} by {actor} -> {tier}")
    if args.log or is_human(actor):
        log_add(vault, "Verify", f"{p.relative_to(vault.bundle).as_posix()} -> {tier}", actor)
    return 0


def cmd_domains(args, vault: Vault):
    """Edit `x-wiki-domains`. Classification only: `generated` and `verified` stay as they are."""
    if not vault.domain_mode:
        sys.exit("error: llmwiki.toml has no [domains]")
    if args.domains_cmd == "set":
        p = Path(args.page).resolve()
        if not vault.in_bundle(p) or not p.exists() or p.name in RESERVED:
            sys.exit(f"error: {args.page} is not a page in {vault.bundle.relative_to(vault.root)}/")
        doms, home = vault.pick_domains(args.domains), vault.domain_of(p)
        if not doms:
            sys.exit("error: name at least one domain")
        if home and home not in doms:
            sys.exit(f"error: the page lives in {home}/, so keep `{home}` in the list or move the page first")
        todo = [(vault.doc(p), doms)]
    else:
        todo = [(d, [h, *d.declared_domains()]) for d in vault.concepts()
                if d.fm_text is not None and not d.fm_error
                and (h := vault.domain_of(d.path)) and h not in d.declared_domains()]
    for d, doms in todo:
        d.path.write_text(fm_set_list(d.text, "x-wiki-domains", doms), encoding="utf-8")
        print(f"domains: {d.rel} -> {', '.join(doms)}")
    print("domains: run `llmwiki.py index`" if todo else "domains: every page lists the folder it lives in")
    return 0


# --------------------------------------------------------------------------- CLI

BY_HELP = ("<harness>/<model>, or human:<name> in the human's own terminal (default: $LLMWIKI_ACTOR, then agent_actor "
           "for agents and default_actor for the human)")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="llmwiki.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--vault", help="vault root (default: nearest llmwiki.toml, or $LLMWIKI_VAULT)")
    ap.add_argument("--version", action="version", version=__version__)
    sp = ap.add_subparsers(dest="cmd", required=True)

    p = sp.add_parser("init", help="create a new vault (copies assets and this script)")
    p.add_argument("path")
    p.add_argument("--domain", default="")
    p.add_argument("--title", default="")
    p.add_argument("--actor", default="human:me", help="the human's actor id, e.g. human:mau")
    p.add_argument("--domains", default="", help="comma-separated domains, e.g. linux,instructional-design")
    p.add_argument("--no-domain-folders", action="store_true", help="keep pages in wiki/<type>/; domains are metadata only")
    p.add_argument("--update-tools", action="store_true", help="only replace an existing vault's tools/llmwiki.py with this script")

    p = sp.add_parser("status", help="orientation: config, recent log, inbox, lint summary")
    p.add_argument("-n", type=int, default=20)

    p = sp.add_parser("lint", help="OKF conformance and wiki health checks")
    p.add_argument("--json", action="store_true")
    p.add_argument("--trust", action="store_true", help="also report each page's trust tier")

    p = sp.add_parser("index", help="regenerate wiki/index.md (keeps root frontmatter)")
    p.add_argument("--check", action="store_true", help="exit 1 if the index is out of date")

    p = sp.add_parser("log", help="add, tail or rotate wiki/log.md")
    lsp = p.add_subparsers(dest="log_cmd", required=True)
    q = lsp.add_parser("add")
    q.add_argument("action")
    q.add_argument("message")
    q.add_argument("--by", help="sign the entry: <harness>/<model>, or human:<name> in the human's own terminal")
    q.add_argument("--domain", help="tag the entry with one or more domains (a,b)")
    q.add_argument("--date", type=iso_date, help="YYYY-MM-DD (default today)")
    q = lsp.add_parser("tail")
    q.add_argument("-n", type=int, default=20)
    q = lsp.add_parser("rotate")
    q.add_argument("--keep", type=int, help="entries to keep (default limits.log_rotate_entries)")

    p = sp.add_parser("search", help="BM25 search; 'tag:<name>' filters by tag")
    p.add_argument("query")
    p.add_argument("-n", type=int, default=10)
    p.add_argument("--scope", choices=["wiki", "all", "raw", "inbox"], default="wiki")
    p.add_argument("--domain", help="only pages in this domain, wherever they live; a,b = in both "
                   "(raw files and drafts without domains always pass)")
    p.add_argument("--json", action="store_true")

    p = sp.add_parser("new", help="scaffold a wiki page")
    p.add_argument("type")
    p.add_argument("slug")
    p.add_argument("--title")
    p.add_argument("--by", help=BY_HELP)
    p.add_argument("--status", default="draft", choices=["draft", "stable"])
    p.add_argument("--domain", help="domain(s) the page belongs to, home first: a,b (required with several domains)")
    p.add_argument("--home", help="domain folder to file it in (default: the first --domain), or `none` for wiki/<type>/")

    p = sp.add_parser("inbox", help="offline drafts: new, list, freeze, place, archive")
    isp = p.add_subparsers(dest="inbox_cmd", required=True)
    q = isp.add_parser("new")
    q.add_argument("title")
    q.add_argument("--type", default="concept")
    q.add_argument("--kind", default="thought", choices=["thought", "concept", "entity", "source-note", "question", "page"])
    q.add_argument("--target", help="wiki page this draft should merge into")
    q.add_argument("--domain", help="suggested domain(s), home first: a,b")
    q.add_argument("--by", help=BY_HELP)
    q = isp.add_parser("list")
    q.add_argument("--json", action="store_true")
    q = isp.add_parser("freeze", help="move a draft to raw/notes/ as an immutable source")
    q.add_argument("file")
    q = isp.add_parser("place", help="move a finished draft into wiki/")
    q.add_argument("file")
    q.add_argument("dest", help="path inside wiki/, e.g. concepts/foo.md")
    q = isp.add_parser("archive", help="move a draft to archive/inbox/")
    q.add_argument("file")

    p = sp.add_parser("raw", help="raw sources: new, stamp")
    rsp = p.add_subparsers(dest="raw_cmd", required=True)
    q = rsp.add_parser("new")
    q.add_argument("--title", required=True)
    q.add_argument("--url", default="")
    q.add_argument("--kind", default="articles", choices=["articles", "papers", "transcripts", "notes"])
    q = rsp.add_parser("stamp", help="write sha256 (body only) for raw files missing one")
    q.add_argument("files", nargs="*")
    q.add_argument("--force", action="store_true", help="re-stamp files whose hash changed")

    p = sp.add_parser("verify", help="record a review; only the human, in their own terminal, can sign as the human")
    p.add_argument("page")
    p.add_argument("--by", help="<harness>/<model> (default: $LLMWIKI_ACTOR; for the human, default_actor)")
    p.add_argument("--log", action="store_true", help="also log a machine check (human reviews are always logged)")

    p = sp.add_parser("domains", help="edit page domains (x-wiki-domains): set, sync")
    dsp = p.add_subparsers(dest="domains_cmd", required=True)
    q = dsp.add_parser("set", help="replace a page's domain list")
    q.add_argument("page")
    q.add_argument("domains", help="comma-separated, e.g. linux,instructional-design")
    dsp.add_parser("sync", help="add each page's domain folder to its list where missing (after moving pages by hand)")

    args = ap.parse_args(argv)
    if args.cmd == "init":
        return cmd_init(args) or 0
    vault = Vault.find(args.vault)
    handler = {"status": cmd_status, "lint": cmd_lint, "index": cmd_index, "log": cmd_log,
               "search": cmd_search, "new": cmd_new, "inbox": cmd_inbox, "raw": cmd_raw,
               "verify": cmd_verify, "domains": cmd_domains}[args.cmd]
    return handler(args, vault) or 0


if __name__ == "__main__":
    sys.exit(main())
