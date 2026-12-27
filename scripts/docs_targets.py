#!/usr/bin/env python3
"""Which docs a merged change can affect, with no AI: the files docs-sync hands to Claude.

docs-sync.yml runs it after the free docs check (scripts/docs_check.py). Claude is called only when this
prints at least one doc, and it reads and edits only those. A doc is picked when:
  - it is the nearest README.md above a changed file (not the repo root's: too broad),
  - it names a changed file (its path, or its name when that name is distinctive),
  - it names a setting (UPPER_SNAKE) or a bot command (/name) the diff added or removed,
  - the free docs check flagged it (--stale), or
  - for a new file at the repo root: README.md,
  - it is an overview doc (OVERVIEW): they sum up every part, so any change can need a line there.
Changes that can't make a doc wrong are left out first (IGNORED: tests, lockfiles, images). The same
patterns are docs-sync.yml's paths-ignore, so such merges don't even start a run.

  python3 scripts/docs_targets.py --root . --files files.txt --diff pr.diff [--stale stale.txt]
  python3 scripts/docs_targets.py --relevant --files files.txt   (prints the files that can affect docs)
Exit 0 always (an empty list means: no AI needed); 2 on bad arguments.
"""
import argparse
import fnmatch
import os
import re
import subprocess
import sys

# Keep in step with paths-ignore in .github/workflows/docs-sync.yml (scripts/tests/test_docs_targets.py checks).
IGNORED = (
    "**/tests/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/*.test.js",
    "**/*.tests.ps1",
    "**/package-lock.json",
    "docs/images/**",
)
# Names too common to tell which file a doc means.
GENERIC = {"readme.md", "install.sh", "setup.sh", "index.js", "main.py", "__init__.py", "config.yml",
           "values.yaml", "requirements.txt", "package.json", "dockerfile", ".env.example", "server.py",
           "uninstall.sh", "run.sh", "utils.py", "common.sh"}
SETTING = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
COMMAND = re.compile(r"""CommandHandler\(\s*\[?\s*["']([a-z][a-z0-9_]{1,31})["']""")
STALE_LINE = re.compile(r"^- ([^:\s][^:]*?):\d+:")
# The docs that sum up the whole lab: past docs-sync fixes landed here for changes they never name.
OVERVIEW = ("docs/HOW_IT_WORKS.md", "docs/HOMELAB.md", "docs/ARCHITECTURE.md")
NEVER = (".github/", ".claude/")      # docs-sync never edits these, so they're never targets


def _match(path: str, pattern: str) -> bool:
    # fnmatch's * crosses "/", so "**/x" also needs the top-level case "x".
    if pattern.startswith("**/") and fnmatch.fnmatch(path, pattern[3:]):
        return True
    return fnmatch.fnmatch(path, pattern)


def ignored(path: str) -> bool:
    return any(_match(path, p) for p in IGNORED)


def relevant(files):
    """The changed files that can make a doc wrong: not docs themselves, not IGNORED."""
    return [f for f in files if f and not f.endswith(".md") and not ignored(f)]


def tracked_docs(root: str) -> list[str]:
    out = subprocess.run(["git", "-C", root, "ls-files", "-z", "*.md"], check=True,
                         capture_output=True, text=True).stdout
    return sorted(p for p in out.split("\0") if p and not p.startswith(NEVER))


def nearest_readme(path: str, docs: set[str]) -> str | None:
    d = os.path.dirname(path)
    while d:
        cand = f"{d}/README.md"
        if cand in docs:
            return cand
        d = os.path.dirname(d)
    return None


def diff_names(diff: str):
    """Settings and bot commands on added or removed lines of non-Markdown files, and files the diff adds."""
    settings, commands, added = set(), set(), set()
    current, md = "", False
    new_file = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(\S+) b/(\S+)", line)
            current = m.group(2) if m else ""
            md = current.endswith(".md")
            new_file = False
            continue
        if line.startswith("new file mode"):
            new_file = True
            continue
        if line.startswith("+++ "):
            if new_file and current:
                added.add(current)
            continue
        if line.startswith("--- ") or md or not line[:1] in "+-":
            continue
        settings.update(SETTING.findall(line[1:]))
        commands.update(COMMAND.findall(line[1:]))
    return settings, commands, added


def mentions(text: str, needle: str) -> bool:
    # Whole token: not part of a longer path, name or setting.
    return re.search(rf"(?<![\w/.-]){re.escape(needle)}(?![\w-])", text) is not None


def targets(root: str, files, diff: str = "", stale: str = "") -> list[str]:
    docs = tracked_docs(root)
    doc_set = set(docs)
    texts = {}
    for d in docs:
        try:
            with open(os.path.join(root, d), encoding="utf-8", errors="replace") as fh:
                texts[d] = fh.read()
        except OSError:
            texts[d] = ""
    picked = set()
    rel = relevant(files)
    settings, commands, added = diff_names(diff)
    settings = {s for s in settings if len(s) >= 6}
    for f in rel:
        r = nearest_readme(f, doc_set)
        if r:
            picked.add(r)
        base = os.path.basename(f)
        if "/" not in f and f in added and not f.startswith(".") and "README.md" in doc_set:
            picked.add("README.md")
        for d, t in texts.items():
            if mentions(t, f) or (base.lower() not in GENERIC and len(base) >= 6 and mentions(t, base)):
                picked.add(d)
    if rel:
        picked.update(d for d in OVERVIEW if d in doc_set)
    if rel:   # names in a diff of ignored files (tests) say nothing about the docs
        for d, t in texts.items():
            if any(mentions(t, s) for s in settings) or any(mentions(t, "/" + c) for c in commands):
                picked.add(d)
    for line in stale.splitlines():
        m = STALE_LINE.match(line)
        if m and m.group(1) in doc_set:
            picked.add(m.group(1))
    return sorted(picked)


def _read(path):
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--files", required=True, help="changed files, one per line")
    ap.add_argument("--diff", help="the unified diff of the change")
    ap.add_argument("--stale", help="scripts/docs_check.py's report, if it found anything")
    ap.add_argument("--relevant", action="store_true", help="print the changed files that can affect docs")
    a = ap.parse_args(argv)
    files = [f.strip() for f in _read(a.files).splitlines() if f.strip()]
    out = relevant(files) if a.relevant else targets(a.root, files, _read(a.diff), _read(a.stale))
    for p in out:
        print(p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
