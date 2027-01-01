"""The browser a test suite checks pages with, and a loud word wherever it is missing."""
import os
import shutil
from pathlib import Path

VISUAL_TEST_TOOLS = Path.home() / "Projects/visual-test-tools"
NODE = shutil.which("node")
skipped = []


def skip(what, missing):
    skipped.append(what)
    print(f"SKIP {what}: {missing} is not on this machine, so this was not tested")


def node_env():
    modules = os.environ.get("PUPPETEER_MODULES") or str(VISUAL_TEST_TOOLS / "node_modules")
    return {**os.environ, "NODE_PATH": f"{modules}{os.pathsep}{Path(__file__).resolve().parent}"}


def has_chrome(what):
    """True when page checks can run here; otherwise says that WHAT was not tested."""
    modules = node_env()["NODE_PATH"].split(os.pathsep)[0]
    if NODE and Path(modules, "puppeteer").is_dir():
        return True
    skip(what, "puppeteer" if NODE else "node")
    return False


def report_skips(suite):
    """Ends the suite's output with what it did not test, and puts it on the front page of a GitHub Actions run."""
    if not skipped:
        return
    line = f"{suite} did not run these page checks here: {', '.join(skipped)}"
    print(line)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning title=Green does not cover these pages::{line}")
