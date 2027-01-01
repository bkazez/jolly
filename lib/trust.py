"""Ben's own repositories are trusted before an agent opens in one: nobody is at a tab opened for an agent to
answer Claude's or Antigravity's "Trust this folder?", and it waits there for good. Anyone else's code still asks."""
import json, os, re, subprocess, sys, tempfile, time
from pathlib import Path
import jolly_config

jolly_config.load_local_env()

DEFAULT_OWNER_RE = r"(?:https://|git@|ssh://git@)github\.com[:/][^/]+/"
OWNER = re.compile(os.environ.get("JOLLY_TRUST_OWNER_RE", DEFAULT_OWNER_RE))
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


def login_keychain_ready():
    """False while the login keychain is out of the user's search list, as during a signed phone build: every login looks expired then."""
    try:
        listed = subprocess.run([os.environ.get("JOLLY_SECURITY", "security"), "list-keychains", "-d", "user"], capture_output=True, text=True).stdout
    except OSError:  # no keychains on this system
        return True
    return "/login.keychain" in listed or not listed.strip()


def wait_for_login_keychain(tries=60, every=5):
    """Wait until an agent started now would find its login. False when the keychain never came back."""
    for n in range(tries):
        if login_keychain_ready():
            return True
        if n == 0:
            print("Waiting for the login keychain: a signed iPhone build has it out of the search list.", file=sys.stderr, flush=True)
        time.sleep(every)
    return login_keychain_ready()


def signed_in(config):
    """The account a config is signed in to, or None. Asked in tmux, where the sessions run and the keychain answers."""
    wait_for_login_keychain()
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


def _guarded_names():
    candidates = []
    override = (os.environ.get("JOLLY_GUARDED_REPOS_FILE") or "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(jolly_config.config_dir() / "guarded-repos")
    candidates.append(GUARDED)
    for path in candidates:
        try:
            if path.is_file():
                return [l.strip() for l in path.read_text().splitlines() if l.strip() and not l.lstrip().startswith("#")]
        except OSError:
            continue
    return []


def _is_guarded(paths):
    guarded = _guarded_names()
    return any(part == g or part.startswith(g + "-") for r in paths for part in Path(r).parts for g in guarded)


def _owner_re():
    raw = os.environ.get("JOLLY_TRUST_OWNER_RE")
    if raw is not None and raw.strip():
        return re.compile(raw.strip())
    return OWNER


def own_repo(directory):
    """The folders to trust for `directory`: its checkout and the repository behind it. Empty unless owned and not guarded."""
    top = _git(directory, "rev-parse", "--show-toplevel")
    if not top or not _owner_re().match(_git(directory, "remote", "get-url", "origin")):
        return []
    roots = list(dict.fromkeys([top, str(Path(_git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent)]))
    if _is_guarded(roots):
        return []
    return roots


def _change(path, edit, *, create=False):
    """Rewrite a settings file under the lock Claude itself takes, so a session writing it at the same moment loses nothing."""
    path = Path(path)
    if create:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
    elif not path.parent.exists():
        return False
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
        existed = path.exists()
        if existed:
            data = json.loads(path.read_text())
            mode = path.stat().st_mode & 0o777
        elif create:
            data = {}
            mode = 0o600
        else:
            return False
        if edit(data) or not existed:
            with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=path.name, delete=False) as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            os.chmod(f.name, mode)
            os.replace(f.name, path)
        return True
    except (OSError, ValueError):
        return False
    finally:
        try:
            lock.rmdir()
        except OSError:
            pass


def _trust_paths(paths, tool="claude", config=None, *, create=False):
    targets = list(dict.fromkeys(str(p) for p in paths if p))
    if not targets:
        return False
    if tool == "agy":
        def edit(d):
            known = d.setdefault("trustedWorkspaces", [])
            new = [r for r in targets if r not in known]
            known.extend(new)
            return new
        return _change(Path.home() / ".gemini/antigravity-cli/settings.json", edit, create=create)

    def edit(d):
        projects = d.setdefault("projects", {})
        new = [r for r in targets if not projects.get(r, {}).get("hasTrustDialogAccepted")]
        for r in new:
            projects.setdefault(r, {})["hasTrustDialogAccepted"] = True
        return new
    # The default login keeps its file beside ~/.claude, not in it.
    return _change((Path.home() if not config or Path(config) == Path.home() / ".claude" else Path(config)) / ".claude.json", edit, create=False)


def trust(directory, tool="claude", config=None):
    """Trust Ben's own repository for `tool`. False when it is not his, or the settings could not be changed."""
    roots = own_repo(directory)
    if not roots:
        return False
    if tool == "agy":
        # Antigravity matches trustedWorkspaces by exact cwd, not parent prefix.
        resolved = str(Path(directory).expanduser().resolve())
        targets = list(dict.fromkeys([*roots, resolved]))
        return _trust_paths(targets, tool="agy", config=config, create=True)
    return _trust_paths(roots, tool=tool, config=config, create=False)


def trust_workspace(directory, tool="agy", config=None):
    """Pre-trust an explicit worker/self-resume workspace directory unless it is guarded or a third-party git repo."""
    p = Path(directory).expanduser()
    if not p.is_dir():
        return False
    resolved = str(p.resolve())
    abs_path = str(p.absolute())
    if _is_guarded([resolved, abs_path]):
        return False
    top = _git(resolved, "rev-parse", "--show-toplevel")
    if top:
        origin = _git(resolved, "remote", "get-url", "origin")
        if origin and not _owner_re().match(origin):
            return False
        common_dir = _git(resolved, "rev-parse", "--path-format=absolute", "--git-common-dir")
        roots = [top]
        if common_dir:
            roots.append(str(Path(common_dir).parent))
        targets = list(dict.fromkeys([*roots, resolved, abs_path])) if tool == "agy" else list(dict.fromkeys(roots))
        if _is_guarded(targets):
            return False
    else:
        targets = list(dict.fromkeys([resolved, abs_path]))
    return _trust_paths(targets, tool=tool, config=config, create=(tool == "agy"))


if __name__ == "__main__" and sys.argv[1:] == ["wait-login"]:
    wait_for_login_keychain()
