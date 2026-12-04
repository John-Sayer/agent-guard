#!/usr/bin/env python3
"""Pre-publish check for secrets, local paths and optional private terms.

The public repository intentionally contains no private patterns. To check
for machine-specific paths or unrelated terms, create these files:

    private_patterns.local.txt   one regular expression per line
    terms.local.txt              one literal term per line

By default they are read from tools/. To keep them outside the repository,
set CHECK_REPO_LOCAL_DIR to their directory:

    $env:CHECK_REPO_LOCAL_DIR = "D:/private/agent-guard"
    python tools/check_repo.py

Lines starting with # are ignored. Files ending in .local.txt are skipped by
the scan so they do not report themselves.

Run from anywhere:

    python tools/check_repo.py

The script exits with status 1 when it finds an issue.
"""

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {
    ".git", "__pycache__", ".venv", "obj", "bin", "build",
    "logs", "data", "downloads", "tests",
}
SKIP_FILES = {"tools/check_repo.py"}
LOCAL_SUFFIX = ".local.txt"
LOCAL_DIR = os.environ.get("CHECK_REPO_LOCAL_DIR") or os.path.join(ROOT, "tools")

SECRET_JSON = re.compile(
    r'(?i)"(api[_-]?key|secret|token|password|appid)"\s*:\s*"([^"]*)"'
)
SECRET_INI = re.compile(
    r"(?im)^\s*(api[_-]?key|apikey|secret|token|password|appid)\s*=\s*(\S+)"
)
LOCAL_PATH = re.compile(r"(?i)(C:\\Users\\|OneDrive)")
PLACEHOLDER_VALUES = {
    "", "YOUR_API_KEY", "YOUR_APPID", "touristappid",
    "wx0000000000000000", "your-appid",
    "your-key", "YOUR_KEY", "sk-xxx", "changeme", "REPLACE_ME",
}

BINARY_EXT = {
    ".exe", ".dll", ".pdb", ".gguf", ".onnx", ".bin",
    ".png", ".jpg", ".jpeg", ".gif", ".zip", ".7z", ".rar",
    ".mp3", ".mp4", ".wav",
}
MAX_BYTES = 1024 * 1024


def load_lines(path):
    try:
        with open(path, encoding="utf-8") as f:
            return [
                line.strip()
                for line in f
                if line.strip() and not line.lstrip().startswith("#")
            ]
    except OSError:
        return []


PRIVATE_PATTERNS = []
for pattern in load_lines(os.path.join(LOCAL_DIR, "private_patterns.local.txt")):
    try:
        PRIVATE_PATTERNS.append(re.compile(pattern, re.I))
    except re.error as exc:
        print(f"warning: invalid private pattern {pattern!r}: {exc}")

TERMS = []
for term in load_lines(os.path.join(LOCAL_DIR, "terms.local.txt")):
    if term.isascii():
        TERMS.append(re.compile(r"\b" + re.escape(term) + r"\b", re.I))
    else:
        TERMS.append(re.compile(re.escape(term), re.I))

hits = []


def add(rel, lineno, kind, detail):
    hits.append((rel, lineno, kind, detail))


for dirpath, dirnames, filenames in os.walk(ROOT):
    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
    for name in filenames:
        path = os.path.join(dirpath, name)
        rel = os.path.relpath(path, ROOT).replace(os.sep, "/")
        if rel in SKIP_FILES or rel.endswith(LOCAL_SUFFIX):
            continue
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext in BINARY_EXT:
            add(rel, 0, "binary", ext)
            continue
        if size > MAX_BYTES:
            add(rel, 0, "large", f"{size} bytes")
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for lineno, line in enumerate(lines, 1):
            match = SECRET_JSON.search(line)
            if match and match.group(2).strip() not in PLACEHOLDER_VALUES:
                add(rel, lineno, "secret", line.strip()[:140])
            match = SECRET_INI.search(line)
            if match and match.group(2).strip() not in PLACEHOLDER_VALUES:
                add(rel, lineno, "secret", line.strip()[:140])
            if LOCAL_PATH.search(line):
                add(rel, lineno, "local-path", line.strip()[:140])
            if any(pattern.search(line) for pattern in PRIVATE_PATTERNS):
                add(rel, lineno, "private-pattern", line.strip()[:140])
            if any(term.search(line) for term in TERMS):
                add(rel, lineno, "private-term", line.strip()[:140])

if hits:
    for rel, lineno, kind, detail in hits:
        print(f"{rel}:{lineno}: [{kind}] {detail}")
    print(f"\n{len(hits)} issue(s) found")
    sys.exit(1)

if not PRIVATE_PATTERNS and not TERMS:
    print("OK: no secrets or generic local paths found.")
    print("No local pattern/term files were found; private checks were skipped.")
else:
    print("OK: no secrets, local paths or private terms found.")
