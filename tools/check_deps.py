#!/usr/bin/env python3
"""
check_deps.py - does this Python have exactly the packages a release ships?

requirements.txt pins what the app uses directly, constraints.txt what those
packages pull in.  Until v3.7 nothing compared them with the machine doing the
build, and installers went out with older, vulnerable versions than the pins.
Every build runs this first.  It also checks the Python version against
.python-version, which GitHub's builds read too (the Flatpak uses its runtime's).

    python tools/check_deps.py            # compare; exit 1 on any difference
    python tools/check_deps.py --write    # rewrite constraints.txt from here

--write belongs in a fresh venv holding only requirements.txt.
"""
import pathlib
import re
import sys
from importlib import metadata

from packaging.requirements import Requirement

ROOT = pathlib.Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
CONSTRAINTS = ROOT / "constraints.txt"
PYTHON = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
HEADER = """# Exact versions of the packages requirements.txt pulls in (see the note there).
# Written by: python tools/check_deps.py --write
"""


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def read(path):
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = re.sub(r"(^|\s)#.*", "", line).strip()
        if line:
            out.append(Requirement(line))
    return [r for r in out if r.marker is None or r.marker.evaluate()]


def installed(name):
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def needed(direct):
    """Every package reachable from the direct requirements on this platform."""
    seen, queue = set(), [(r.name, frozenset(r.extras)) for r in direct]
    while queue:
        name, extras = queue.pop()
        if (canonical(name), extras) in seen or installed(name) is None:
            continue
        seen.add((canonical(name), extras))
        for text in metadata.requires(name) or []:
            req = Requirement(text)
            if req.marker is None or any(req.marker.evaluate({"extra": e})
                                         for e in (extras or {""})):
                queue.append((req.name, frozenset(req.extras)))
    return {name for name, _ in seen}


def problems():
    direct = read(REQUIREMENTS)
    out = []
    here = "%d.%d" % sys.version_info[:2]
    if here != PYTHON:
        out.append(f"Python {here}, need {PYTHON} (.python-version)")
    for req in direct:
        have = installed(req.name)
        if have is None:
            out.append(f"{req.name}: not installed, need {req.specifier}")
        elif not req.specifier.contains(have, prereleases=True):
            out.append(f"{req.name}: {have} installed, need {req.specifier}")
    pinned = {canonical(r.name): r for r in read(CONSTRAINTS)}
    names = {canonical(r.name) for r in direct}
    for name in sorted(needed(direct) - names):
        have = installed(name)
        if name not in pinned:
            out.append(f"{name}: {have} installed, but constraints.txt does not list it")
        elif not pinned[name].specifier.contains(have, prereleases=True):
            out.append(f"{name}: {have} installed, need {pinned[name].specifier}")
    return out


def write():
    direct = read(REQUIREMENTS)
    here = {n: installed(n) for n in needed(direct) - {canonical(r.name) for r in direct}}
    # Keep lines this platform cannot see (another OS's packages).
    for line in CONSTRAINTS.read_text(encoding="utf-8").splitlines() if CONSTRAINTS.exists() else []:
        text = line.split("#")[0].strip()
        if text and ";" in text:
            here.pop(canonical(Requirement(text).name), None)
    keep = [l for l in (CONSTRAINTS.read_text(encoding="utf-8").splitlines()
                        if CONSTRAINTS.exists() else []) if ";" in l and not l.startswith("#")]
    body = sorted([f"{n}=={v}" for n, v in here.items()] + keep)
    CONSTRAINTS.write_text(HEADER + "\n".join(body) + "\n", encoding="utf-8", newline="\n")


if __name__ == "__main__":
    if "--write" in sys.argv[1:]:
        write()
    found = problems()
    if found:
        print("ERROR: this Python does not match requirements.txt / constraints.txt:")
        for line in found:
            print("  " + line)
        print("Fix: python -m pip install -r requirements.txt -c constraints.txt")
        sys.exit(1)
    print("Dependencies match requirements.txt and constraints.txt.")
