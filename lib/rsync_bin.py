"""The rsync every tool here copies with."""
import shutil
import sys


def rsync_bin():
    """The rsync on PATH, or Homebrew's where that is Apple's: openrsync refuses `-s`, so every copy would fail."""
    found = shutil.which("rsync") or "rsync"
    if found == "/usr/bin/rsync" and sys.platform == "darwin":
        return shutil.which("rsync", path="/opt/homebrew/bin:/usr/local/bin") or found
    return found
