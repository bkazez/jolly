"""Ben's own repositories are trusted before an agent opens in one: nobody is at a tab opened for an agent to
answer Claude's or Antigravity's "Trust this folder?", and it waits there for good. Anyone else's code still asks."""
import json, os, re, subprocess, tempfile, time
from pathlib import Path

OWNER = re.compile(os.environ.get("JOLLY_TRUST_OWNER_RE", r"(?:https://|git@|ssh://git@)github\.com[:/][^/]+/"))
GUARDED = Path(__file__).resolve().parent / "guarded-repos"


def envrc_dir(directory):
    """The nearest folder, this one or above it inside home, whose .envrc says which account it works under."""
    directory = Path(directory).resolve()
    home = Path.home().resolve()
    return next((d for d in (directory, *directory.parents) if home in d.parents and (d / ".envrc").is_file()), None)


def account_config(directory):
    """The CLAUDE_CONFIG_DIR of a folder's account; None for the default one."""
    place = envrc_dir(directory)
    m = place and re.search(r'^\s*export CLAUDE_CONFIG_DIR="?([^"\n]*)"?\s*$', (place / ".envrc").read_text(), re.M)
    return Path(m.group(1).replace("$HOME", str(Path.home()))) if m else None


def usable(config):
    """`config`, or the default login when that alone is signed in here and to the same account."""
    default = Path.home() / ".claude"
    if not config or Path(config) == default or signed_in(config):
        return Path(config) if config else default
    try:
        wanted = json.loads((Path(config) / ".claude.json").read_text())["oauthAccount"]["emailAddress"]
    except (OSError, ValueError, KeyError):
        return Path(config)
    return default if signed_in(default) == wanted else Path(config)


def signed_in(config):
    """The account a config is signed in to, or None. Asked in tmux, where the sessions run and the keychain answers."""
    # A phone build takes the login keychain out of the search list for some minutes; every login looks expired until it is back.
    for _ in range(60):
        listed = subprocess.run(["security", "list-keychains", "-d", "user"], capture_output=True, text=True).stdout
        if "/login.keychain" in listed or not listed.strip():
            break
        time.sleep(5)
    out = tempfile.mktemp()
    # The default login's keychain entry is keyed on the variable being unset.
    account = "unset CLAUDE_CONFIG_DIR" if Path(config) == Path.home() / ".claude" else f"export CLAUDE_CONFIG_DIR={config}"
    try:
        subprocess.run(["tmux", "new-session", "-d", "sh", "-c",
                        f"unset CLAUDE_CODE_OAUTH_TOKEN; {account}; claude auth status > {out}.part 2>/dev/null; mv {out}.part {out}"], capture_output=True)
    except OSError:
        return None
    for _ in range(60):
        if os.path.exists(out):
            break
        time.sleep(0.5)
    try:
        status = json.loads(Path(out).read_text())
        os.remove(out)
    except (OSError, ValueError):
        return None
    return status.get("email") if status.get("loggedIn") else None


def _git(directory, *args):
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True).stdout.strip()


def own_repo(directory):
    """The folders to trust for `directory`: its checkout and the repository behind it. Empty unless it is Ben's and not guarded."""
    top = _git(directory, "rev-parse", "--show-toplevel")
    if not top or not OWNER.match(_git(directory, "remote", "get-url", "origin")):
        return []
    roots = list(dict.fromkeys([top, str(Path(_git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent)]))
    guarded = [l.strip() for l in GUARDED.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]
    if any(part == g or part.startswith(g + "-") for r in roots for part in Path(r).parts for g in guarded):
        return []
    return roots


def _change(path, edit):
    """Rewrite a settings file under the lock Claude itself takes, so a session writing it at the same moment loses nothing."""
    lock = Path(f"{path}.lock")
    for _ in range(50):
        try:
            lock.mkdir()
            break
        except FileExistsError:
            time.sleep(0.1)
    else:
        return False
    try:
        data = json.loads(path.read_text())
        if edit(data):
            with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=path.name, delete=False) as f:
                json.dump(data, f, indent=2)
            os.chmod(f.name, path.stat().st_mode & 0o777)
            os.replace(f.name, path)
        return True
    except (OSError, ValueError):
        return False
    finally:
        lock.rmdir()


def trust(directory, tool="claude", config=None):
    """Trust Ben's own repository for `tool`. False when it is not his, or the settings could not be changed."""
    roots = own_repo(directory)
    if not roots:
        return False
    if tool == "agy":
        def edit(d):
            known = d.setdefault("trustedWorkspaces", [])
            new = [r for r in roots if r not in known]
            known.extend(new)
            return new
        return _change(Path.home() / ".gemini/antigravity-cli/settings.json", edit)

    def edit(d):
        projects = d.setdefault("projects", {})
        new = [r for r in roots if not projects.get(r, {}).get("hasTrustDialogAccepted")]
        for r in new:
            projects.setdefault(r, {})["hasTrustDialogAccepted"] = True
        return new
    # The default login keeps its file beside ~/.claude, not in it.
    return _change((Path.home() if not config or Path(config) == Path.home() / ".claude" else Path(config)) / ".claude.json", edit)
