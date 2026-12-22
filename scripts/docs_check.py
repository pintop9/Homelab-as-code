#!/usr/bin/env python3
"""Find docs that have gone out of date, with no AI: plain file and text lookups only.

It reads every tracked Markdown file and every *.env.example, and reports:
  link     a Markdown link or image to a repo file that's gone, or to a #section no heading has
  path     a repo path in `code` or a code block (`scripts/foo.sh`) that no longer exists
  setting  a setting (`NAME` or NAME=... in the docs, or a line of a .env.example) that no file
           outside the docs reads any more

Run from anywhere:  python3 scripts/docs_check.py          (exit 1 when something is out of date)
                    python3 scripts/docs_check.py --json   (for workflows and tools)
                    python3 scripts/docs_check.py --since DIR   (only what's new against an older checkout)
Known exceptions go in scripts/docs-check.ignore, each with a comment saying why.
docs-sync.yml runs it after every merge into main and hands what it finds to the docs fix.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IGNORE_FILE = "scripts/docs-check.ignore"
OWN_FILES = {"scripts/docs_check.py", IGNORE_FILE, "scripts/tests/test_docs_check.py"}
KINDS = ("link", "path", "setting")

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
INLINE_CODE = re.compile(r"(`+)(.+?)\1")
MD_LINK = re.compile(r"!?\[(?:[^\]\n]|\][^(\n])*?\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REF_LINK = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)")
HTML_LINK = re.compile(r"""\b(?:src|href)\s*=\s*["']([^"']+)["']""", re.I)
HTML_ID = re.compile(r"""\b(?:id|name)\s*=\s*["']([^"']+)["']""", re.I)
NAME = r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"
ONLY_NAME = re.compile(rf"^{NAME}$")
ASSIGNED = re.compile(rf"(?:^|[\s;&|(])(?:export\s+)?({NAME})=")
ENV_LINE = re.compile(rf"^\s*#?\s*(?:export\s+)?({NAME})=")
PATH_TOKEN = re.compile(r"^[A-Za-z0-9_.@+-]+(?:/[A-Za-z0-9_.@+-]+)+$")
# Look like paths but aren't repo files: URLs, hosts, API routes.
NOT_A_PATH = re.compile(r"://|^www\.|\.(com|org|io|dev|net|app|sh|ai)/|^(api|apis|v\d)/")


def tracked_files(root=ROOT):
    out = subprocess.run(["git", "-C", root, "ls-files", "-z"], check=True, capture_output=True).stdout
    return [p for p in out.decode().split("\0") if p]


def ignored_by_git(root, paths):
    """The paths .gitignore covers: local-only files (scripts/gsbot/.env) that docs rightly name."""
    if not paths:
        return set()
    asked = [q for p in paths for q in (p, p + "/")]   # "venv/" only matches a folder, so ask both ways
    r = subprocess.run(["git", "-C", root, "check-ignore", "--no-index", "--stdin", "-z"],
                       input="\0".join(asked).encode(), capture_output=True)
    return {p.rstrip("/") for p in r.stdout.decode().split("\0") if p}


def load_ignore(root=ROOT):
    """One regex per line, optionally scoped "<link|path|setting>: <regex>". Matched against
    "<file>:<line> <reference>". Blank lines and # comments are skipped."""
    rules = []
    try:
        with open(os.path.join(root, IGNORE_FILE), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                kind, sep, rx = line.partition(": ")
                if sep and kind in KINDS:
                    rules.append((kind, re.compile(rx)))
                else:
                    rules.append((None, re.compile(line)))
    except FileNotFoundError:
        pass
    return rules


def is_ignored(finding, rules):
    text = f"{finding['file']}:{finding['line']} {finding['ref']}"
    return any((k is None or k == finding["kind"]) and rx.search(text) for k, rx in rules)


def md_lines(text):
    """(line number, text, in a code block?) for each line; the fence lines themselves are skipped."""
    in_fence = False
    for n, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        yield n, line, in_fence


def slug(heading):
    """GitHub's anchor for a heading: the shown text, lower case, punctuation and emoji dropped,
    spaces to hyphens."""
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)      # [text](url) -> text
    t = re.sub(r"<[^>]+>", "", t)                                # inline HTML
    t = t.replace("`", "")
    t = re.sub(r"(\*\*|__|\*|~~)", "", t)
    out = []
    for c in t.lower():
        if c in "\ufe0e\ufe0f":        # emoji style marks go with the emoji
            continue
        if c in " -_" or unicodedata.category(c)[0] in "LNM":
            out.append("-" if c == " " else c)
    return "".join(out)


def anchors(text):
    """Every #anchor a Markdown file offers: its headings (GitHub adds -1, -2 to repeats) and HTML ids."""
    found, seen = set(), {}
    for _, line, in_fence in md_lines(text):
        if in_fence:
            continue
        m = HEADING.match(line)
        if m:
            s = slug(m.group(1))
            k = seen.get(s, 0)
            seen[s] = k + 1
            found.add(s if k == 0 else f"{s}-{k}")
        found.update(HTML_ID.findall(line))
    return found


class Repo:
    def __init__(self, root=ROOT, files=None):
        self.root = root
        self.files = set(files if files is not None else tracked_files(root))
        self.dirs = set()
        for f in self.files:
            parts = f.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                self.dirs.add("/".join(parts[:i]))
        self.top = {p.split("/", 1)[0] for p in self.files}
        self._anchors = {}

    def exists(self, rel):
        rel = os.path.normpath(rel).replace(os.sep, "/")
        return rel in (".", "") or rel in self.files or rel in self.dirs

    def exists_anywhere(self, tail):
        """True if some tracked path ends with this one: a tree diagram or a `cd` before the command
        makes a path relative to a folder further down."""
        tail = "/" + tail
        return any(p.endswith(tail) for p in self.files) or any(d.endswith(tail) for d in self.dirs)

    def read(self, rel):
        try:
            with open(os.path.join(self.root, rel), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return None

    def anchors_of(self, rel):
        if rel not in self._anchors:
            self._anchors[rel] = anchors(self.read(rel) or "")
        return self._anchors[rel]

    def corpus_names(self):
        """Every UPPER_CASE name in the files a setting can be read from: everything tracked except
        the docs, the .env templates, tests, pictures and this check itself."""
        skip = (".md", ".env.example", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico")
        names = set()
        for f in self.files:
            base = os.path.basename(f)
            if f.endswith(skip) or f in OWN_FILES or "/tests/" in f"/{f}" or base.startswith("test_"):
                continue
            names.update(re.findall(NAME, self.read(f) or ""))
        return names


def link_target(raw):
    """(path, anchor) of a link inside the repo, or None for web links, mail and the like."""
    t = raw.strip()
    if not t or re.match(r"^[a-z][a-z0-9+.-]*:", t, re.I):
        return None
    t, _, anchor = t.partition("#")
    t = t.split("?", 1)[0]
    return unquote(t), unquote(anchor)


def path_candidates(code):
    """Tokens inside code that look like repo paths (with a slash, no wildcards or placeholders)."""
    for tok in re.split(r"[\s=:,;()'\"|&]+", code.replace("\\", "/")):
        tok = tok.strip(".,;").rstrip("/")
        while tok.startswith("./"):
            tok = tok[2:]
        if not tok or "/" not in tok or tok.startswith(("/", "~", "-", "$", "..")):
            continue
        if any(c in tok for c in "*<>{}[]$%`?"):
            continue
        if NOT_A_PATH.search(tok) or not PATH_TOKEN.match(tok):
            continue
        yield tok


def settings_in(code, whole_span):
    """Setting names a piece of doc code names: an inline `NAME` on its own, or NAME=... anywhere."""
    names = set(ASSIGNED.findall(code))
    if whole_span and ONLY_NAME.match(code.strip()):
        names.add(code.strip())
    return names


def check(repo, ignore_rules=()):
    findings = []
    pending = []          # (finding, paths it could mean): looked up in .gitignore in one go
    settings = {}         # name -> first (file, line)

    for doc in sorted(f for f in repo.files if f.endswith(".md")):
        text = repo.read(doc)
        if text is None:
            continue
        here = os.path.dirname(doc)
        for n, line, in_fence in md_lines(text):
            if not in_fence:
                for raw in MD_LINK.findall(line) + REF_LINK.findall(line) + HTML_LINK.findall(line):
                    t = link_target(raw)
                    if t is None:
                        continue
                    path, anchor = t
                    if not path:
                        rel = doc
                    elif path.startswith("/"):
                        rel = os.path.normpath(path.lstrip("/"))
                    else:
                        rel = os.path.normpath(os.path.join(here, path))
                    if not repo.exists(rel):
                        pending.append(({"kind": "link", "file": doc, "line": n, "ref": raw}, [rel]))
                    elif anchor and rel.endswith(".md") and anchor.lower() not in repo.anchors_of(rel) \
                            and anchor not in repo.anchors_of(rel):
                        findings.append({"kind": "link", "file": doc, "line": n, "ref": raw})
            codes = [(line, False)] if in_fence else [(m.group(2), True) for m in INLINE_CODE.finditer(line)]
            for code, whole in codes:
                for tok in path_candidates(code):
                    first = tok.split("/", 1)[0]
                    tries = ([tok] if first in repo.top else []) + \
                            ([os.path.join(here, tok)] if here and repo.exists(os.path.join(here, first)) else [])
                    if not tries:
                        continue            # not about this repo: a Pi path, a URL path, owner/repo
                    if any(repo.exists(p) for p in tries) or repo.exists_anywhere(tok):
                        continue
                    pending.append(({"kind": "path", "file": doc, "line": n, "ref": tok},
                                    [os.path.normpath(p) for p in tries]))
                for name in settings_in(code, whole):
                    settings.setdefault(name, (doc, n))

    for ex in sorted(f for f in repo.files if f.endswith(".env.example")):
        for n, line in enumerate((repo.read(ex) or "").splitlines(), 1):
            m = ENV_LINE.match(line)
            if m:
                settings.setdefault(m.group(1), (ex, n))

    git_ignored = ignored_by_git(repo.root, sorted({p for _, ps in pending for p in ps}))
    findings += [f for f, paths in pending if not any(p in git_ignored for p in paths)]

    if settings:
        read = repo.corpus_names()
        findings += [{"kind": "setting", "file": where, "line": n, "ref": name}
                     for name, (where, n) in settings.items() if name not in read]

    seen, out = set(), []
    for f in sorted(findings, key=lambda f: (f["file"], f["line"], f["kind"], f["ref"])):
        key = (f["file"], f["kind"], f["ref"])
        if key in seen or is_ignored(f, ignore_rules):
            continue
        seen.add(key)
        out.append(f)
    return out


WHY = {"link": "points to a file or section that isn't there",
       "path": "names a path that isn't in the repo",
       "setting": "names a setting that no code, script or config reads"}


def report(found):
    return "\n".join(f"- {f['file']}:{f['line']}: `{f['ref']}` {WHY[f['kind']]}" for f in found)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--json", action="store_true", help="print findings as JSON")
    ap.add_argument("--since", metavar="DIR",
                    help="only report what is new compared with an older checkout of the repo in DIR")
    ap.add_argument("--root", default=ROOT, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    rules = load_ignore(a.root)                  # today's exceptions, for the older checkout too
    found = check(Repo(a.root), rules)
    if a.since:
        before = {(f["file"], f["kind"], f["ref"]) for f in check(Repo(a.since), rules)}
        found = [f for f in found if (f["file"], f["kind"], f["ref"]) not in before]
    if a.json:
        print(json.dumps(found, indent=1))
    elif not found:
        print("Docs look current: every link, path and setting they name still exists."
              if not a.since else "Nothing new is out of date.")
    else:
        print(report(found))
        print(f"\n{len(found)} {'new ' if a.since else ''}out-of-date reference(s). "
              f"Known exceptions go in {IGNORE_FILE}.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
