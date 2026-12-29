"""Ask the local project manager which checkout should win a priority tie."""
import json
import os
from pathlib import Path
import subprocess


def focus(cwd, client):
    if client == "board":
        tool = Path(os.environ.get("BOARD_MANAGE", "~/Projects/manager/bin/manage")).expanduser()
    else:
        default = "" if os.getenv("SIMQ_DIR") else "~/Projects/manager/bin/manage"
        tool = Path(os.getenv("SIMQ_MANAGE") or default).expanduser()
    if not tool.is_file():
        return False
    result = subprocess.run([str(tool), "--of", str(cwd)], capture_output=True, text=True, timeout=2)
    return result.returncode == 0 and bool((json.loads(result.stdout) or {}).get("focus"))


def register(registry):
    registry.project_priority.append(focus)
