"""Adds commits missing from CHANGELOG.md to its automatic section.

Merges and bot commits are skipped.
"""
import os
import re
import subprocess
from pathlib import Path

MARK = "<!-- auto-changelog -->"
FILES = os.environ.get("FILES_LABEL", "Files")
MAX_FILES = 8


def git(*args):
    return subprocess.run(["git", "-c", "core.quotepath=off", *args], capture_output=True, text=True, check=True).stdout


def missing(text):
    for line in git("log", "--no-merges", "--date=short", "--format=%H%x1f%ad%x1f%an%x1f%s").splitlines():
        sha, date, author, subject = line.split("\x1f")
        if sha[:7] in text or author.endswith("[bot]"):
            continue
        files = git("show", "--format=", "--name-only", sha).split("\n")
        files = [f for f in files if f]
        body = git("show", "-s", "--format=%b", sha).splitlines()
        body = [l.rstrip() for l in body if l.strip() and not re.match(r"(Co-Authored-By|Claude-Session):", l, re.I)]
        yield sha, date, subject, body, files


def render(url, sha, subject, body, files):
    subject = subject.replace(" [skip render]", "")
    lines = [f"- **{subject}** ([`{sha[:7]}`]({url}/commit/{sha}))", *("  " + l for l in body)]
    if files:
        shown = ", ".join(f"`{f}`" for f in files[:MAX_FILES])
        more = f" +{len(files) - MAX_FILES}" if len(files) > MAX_FILES else ""
        lines.append(f"  - {FILES}: {shown}{more}")
    return "\n".join(lines)


def main():
    path = Path("CHANGELOG.md")
    text = path.read_text(encoding="utf-8")
    if MARK not in text:
        raise SystemExit(f"{MARK} not found in CHANGELOG.md")
    url = f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ['GITHUB_REPOSITORY']}"
    # Oldest first, so each insert at the top leaves the newest entry on top.
    for sha, date, subject, body, files in reversed(list(missing(text))):
        entry = render(url, sha, subject, body, files)
        head, tail = text.split(MARK, 1)
        heading = f"\n\n### {date}\n\n"
        tail = tail[len(heading):] if tail.startswith(heading) else "\n" + tail.lstrip("\n")
        text = f"{head}{MARK}{heading}{entry}\n{tail}"
        print("added", sha[:7], subject)
    path.write_text(text, encoding="utf-8")


main()
