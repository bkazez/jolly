"""A shell with /usr/bin first on PATH starts a script in Apple's Python 3.9. The script goes on in the Mac's own newer one."""
import os
import re
import sys

NEEDED = (3, 11)  # tomllib


def find(path=None):
    """The first `python3` that is new enough, by the version in the name it links to, or None."""
    dirs = (os.environ.get("PATH", "") if path is None else path).split(os.pathsep)
    for d in [*dirs, "/opt/homebrew/bin", "/usr/local/bin"]:
        exe = os.path.join(d, "python3")
        named = re.fullmatch(r"python3\.(\d+)", os.path.basename(os.path.realpath(exe)))
        if named and (3, int(named[1])) >= NEEDED and os.access(exe, os.X_OK):
            return exe
    return None


def ensure():
    """Run this same command again in a newer Python. Without one, go on: only reading mix-ci.toml fails then, and says why."""
    exe = None if sys.version_info >= NEEDED else find()
    if exe:
        os.execv(exe, [exe, *sys.argv])
