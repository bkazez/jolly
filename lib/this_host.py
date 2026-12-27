"""The name every tool knows this machine by: the Mac's Bonjour name, or the short hostname."""
import os
import socket
import subprocess
import sys


def this_host():
    if os.environ.get("AGENTS_HOST"):
        return os.environ["AGENTS_HOST"]
    if sys.platform == "darwin":
        try:
            name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True,
                                  text=True, timeout=2).stdout.strip()
            if name:
                return name
        except (OSError, subprocess.SubprocessError):
            pass
    return socket.gethostname().split(".")[0]
