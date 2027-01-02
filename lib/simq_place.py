"""Where a job runs. A job that waits here may run on another computer that has room now: its working tree is copied over,
the command runs under that computer's own simq (so what it books is booked there), and its files, output and exit code
come back. The computer a job is typed on stays the one that decides, so no server is needed and nothing listens.

What a job needs, not where it goes: `needs()` says "macos" (and why) or "any". Hosts are the other computers that may
take work; a host is asked `simq status --json` (at most every PROBE_SEC, shared by every job waiting here) and is taken
only when it has idle cores, booked room and no line of its own."""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import simq_machine as machine
import simq_store as store
from rsync_bin import rsync_bin

PLACE_AFTER_SEC = float(os.environ.get("SIMQ_PLACE_AFTER", "10"))   # a job that starts sooner than this never leaves
PROBE_SEC = float(os.environ.get("SIMQ_PROBE_SEC", "15"))
CLAIM_SEC = 45.0               # a job just sent is not yet in the other computer's numbers; it counts against them till then
DOWN_SEC = 120.0               # a computer that failed is left alone this long
MAX_TREE_BYTES = 2 << 30
MISSING = 199                  # the command is not installed there: the job goes back in line here, for this computer only
PROJECT, ZONE = "impulsearc-ops", "us-west1-a"
CLOUD_USER, CLOUD_HOME = "bkazez", "/srv/ops-home"
CLOUD_WRAP = ["sudo", "-H", "-u", CLOUD_USER, "env", f"HOME={CLOUD_HOME}",
              f"PATH={CLOUD_HOME}/.local/bin:{CLOUD_HOME}/bin:/usr/local/bin:/usr/bin:/bin"]
MAC_PATH = "$HOME/.local/bin:$HOME/bin:/opt/homebrew/bin:/usr/local/bin"
# What a job that needs nothing named runs in, named by its definition's hash: a computer that lacks it builds it from that.
DOCKERFILE = (Path(__file__).resolve().parent.parent / "go/internal/place/portable.Dockerfile").read_text()
IMAGE = os.environ.get("SIMQ_IMAGE") or "simq-portable:" + hashlib.sha256(DOCKERFILE.encode()).hexdigest()[:12]

# What a job may ask for by name, and what each computer offers. The one table: a job goes only to a computer that offers all it
# needs, and a name not here is refused. A job that names none may run on any computer.
NEEDS = {
    "macos": "a Mac: its tools, folders and session audio",
    "xcode": "Xcode and the Swift toolchain",
    "simulator": "the iOS simulators",
    "metal": "a Metal GPU",
    "coreaudio": "CoreAudio devices",
    "au": "Audio Unit plug-ins",
    "linux": "Linux",
}
MAC_OFFERS = ("macos", "xcode", "simulator", "metal", "coreaudio", "au")
DEFAULT_HOSTS = [
    {"name": "homebase", "os": "macos", "offers": list(MAC_OFFERS)},
    {"name": "ops", "os": "linux", "cloud": True, "offers": ["linux"], "image": IMAGE},
    {"name": "ops-burst", "os": "linux", "cloud": True, "offers": ["linux"], "image": IMAGE},
]


def known_needs(text):
    """The names in TEXT (comma-separated), or ValueError that lists what is known."""
    names = [n.strip().lower() for n in str(text).split(",") if n.strip()]
    bad = [n for n in names if n not in NEEDS]
    if bad or not names:
        raise ValueError(f"no such need {', '.join(bad) or repr(text)}; known: " + ", ".join(f"{k} ({v})" for k, v in NEEDS.items()))
    return sorted(set(names))


def offers(h):
    return set(h.get("offers") or (MAC_OFFERS if h.get("os") == "macos" else ("linux",)))
# Not hosts.json: jobs already waiting keep the code they started with, and one that could not sign in marked ops down there for all.
CACHE, CACHE_LOCK = store.DIR / "computers.json", store.DIR / "computers.lock"

# What only a Mac has: the tools, the folders and the plug-ins. Read in the command and in the script it runs.
MAC_WORDS = re.compile(
    r"\b(xcodebuild|xcrun|simctl|swiftc|osascript|afplay|sips|hdiutil|launchctl|codesign|plutil|pmset|diskutil|auval|xctest|"
    r"TestFlight|CoreAudio|AudioUnit|install-app|iphonesimulator)\b|\bswift\s+(build|test|run|package)\b|Music/Recordings|"
    r"/Users/|From Agents|\.app/Contents|Continuo\.app", re.I)
WORD_NEEDS = (   # what in a command or script says which of the names it needs
    (r"\b(xcodebuild|xcrun|swiftc|xctest|TestFlight|install-app)\b|\bswift\s+(build|test|run|package)\b", "xcode"),
    (r"\b(simctl|iphonesimulator)\b", "simulator"),
    (r"\bauval\b|\bAudioUnit\b|\bAU:", "au"),
    (r"\bCoreAudio\b", "coreaudio"),
    (r"--device\s+mps|\bMetal\b|\bMPS\b", "metal"),
)
MAC_REPO = re.compile(r"(?:^|/)(?:arc-ios|[^/]+-ios|wavelength|facing|legato|arc-build)(?:-|/|$)", re.I)
SECRET = re.compile(r"(^|/)(\.env(\..*)?|.*\.(pem|key|p12|p8|mobileprovision|keychain)|id_(rsa|ed25519|ecdsa)(\.pub)?|"
                    r"credentials(\..*)?|.*secret.*|\.netrc|\.npmrc|\.pypirc|\.ssh|\.aws)$", re.I)
SECRET_GLOBS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.p8", "*.mobileprovision", "id_rsa*", "id_ed25519*", "credentials*",
                "*secret*", ".netrc", ".npmrc", ".pypirc", ".ssh", ".aws", ".git")
GUARDED = ("secrets", "infra", "billing", "credentials", "nessie")


class Lost(Exception):
    """The other computer went away, or would not take the job: it goes back in line here."""


class Unfit(Exception):
    """This job cannot run on that computer (a command it lacks): it goes back in line, and not there."""


# ---- what a job needs

def guarded_repos():
    """Names of repos whose secrets stay where they are: the list agents keep prompts for, and the few that always were."""
    path = Path(os.environ.get("JOLLY_GUARDED_REPOS_FILE") or Path(__file__).resolve().parent / "guarded-repos").expanduser()
    names = set(GUARDED)
    with contextlib.suppress(OSError):
        names |= {ln.strip().rsplit("/", 1)[-1] for ln in path.read_text().splitlines() if ln.strip() and not ln.startswith("#")}
    return names


def is_guarded(name):
    return any(name == g or name.startswith(g + "-") for g in guarded_repos())


def toplevel(cwd):
    out = machine.output("git", "-C", str(cwd), "rev-parse", "--show-toplevel").strip()
    return Path(out) if out else None


def head(path, limit=256 * 1024):
    with contextlib.suppress(OSError, TypeError), open(path, "rb") as f:
        return f.read(limit).decode("utf-8", "replace")
    return ""


def marker(text):
    """What a script says of itself with a line `# simq: needs NAME,...` (or `macos`, `portable`), as names, or None."""
    for line in text.splitlines()[:100]:
        if (m := re.fullmatch(r"\s*#\s*simq:\s*(?:needs\s+)?([\w,\s-]+?)\s*", line)) and m[1].split(",")[0].strip() in (*NEEDS, "portable"):
            return [] if m[1].strip() == "portable" else known_needs(m[1])
    return None


TOOL_NEEDS = {"xcodebuild": "xcode", "xcrun": "xcode", "swiftc": "xcode", "xctest": "xcode", "auval": "au", "osascript": "macos",
              "afplay": "macos", "sips": "macos", "hdiutil": "macos", "launchctl": "macos", "codesign": "macos", "plutil": "macos",
              "pmset": "macos", "diskutil": "macos", "install-app": "xcode"}
LEADING = {"sudo", "env", "exec", "time", "nice", "command", "then", "do", "else", "if", "!", "{", "("}


def executed_tools(script):
    """{need: tool} for the Mac tools a shell SCRIPT runs: a tool is run only where a command starts (after ; && || | or $( ), never
    where a test mentions it in a string, a comment, a heredoc or an argument. Other languages say what they need themselves."""
    if not re.match(r"#!.*\b(ba|z|da)?sh\b", script):
        return {}
    found, here_end = {}, None
    for line in script.splitlines():
        if here_end:
            if line.strip() == here_end:
                here_end = None
            continue
        if (m := re.search(r"<<-?\s*['\"]?(\w+)['\"]?", line)):
            here_end = m[1]
        code = re.sub(r"'[^']*'|\"[^\"]*\"", "''", line.split(" #")[0])
        for seg in re.split(r";|&&|\|\||\||\$\(|`|\n", code):
            words = [w for w in seg.split() if w not in LEADING and not re.match(r"\w+=", w)]
            if words and (tool := os.path.basename(words[0])) in TOOL_NEEDS:
                found[TOOL_NEEDS[tool]] = tool
                if tool == "xcrun" and "simctl" in words:
                    found["simulator"] = "simctl"
    return found


def needs(argv, cwd, *, asked=None, calm=False, program_path=None):
    """{'names': what it needs, 'os': 'macos' | 'any', 'why': reason, 'stay': reason it may not leave at all, or ''}. The default is
    what the job is: a Mac tool, a Mac folder or a GPU flag name their needs; a script says so (`# simq: needs au`) or the caller
    does (--needs). A job that needs nothing named may run anywhere; 'stated' is whether anybody said so, or it is a guess."""
    text = " ".join(argv)
    script = head(program_path) if program_path else ""
    mark = marker(script)
    names, why = set(), ""
    if asked:
        names, why = set(asked), "asked for " + ", ".join(asked)
    elif mark:
        names, why = set(mark), "the script says it needs " + ", ".join(mark)
    else:
        for pattern, name in WORD_NEEDS:   # the command line is what is executed: its words count
            if (m := re.search(pattern, text, re.I)):
                names.add(name)
                why = why or f"uses {m.group(0).strip()}"
        if not names and (m := MAC_WORDS.search(text)):
            names.add("macos")
            why = f"uses {m.group(0).strip()}"
        for name, tool in ({} if mark == [] else executed_tools(script)).items():   # a script counts only for the tools it runs
            names.add(name)
            why = why or f"runs {tool}"
    if calm:
        names, why = {"macos"}, "a recording runs alone on the machine it is typed on"
    if names & set(MAC_OFFERS) or names == {"macos"}:
        names.add("macos")
    top = toplevel(cwd) if cwd else None
    result = {"names": sorted(names), "os": "macos" if names else "any", "why": why, "stay": "", "stated": bool(asked) or mark is not None}
    if top is None:
        return {**result, "stay": "not in a git checkout, nothing to copy"}
    if is_guarded(top.name):
        return {**result, "stay": f"{top.name} is a guarded repo: its secrets stay where they are"}
    if not names and MAC_REPO.search(str(top) + "/"):
        return {**result, "names": ["macos"], "os": "macos", "why": f"{top.name} is a macOS project"}
    return result


def tree(top):
    """(files to copy, bytes): what git tracks and what it does not ignore, secrets left out, deleted files too."""
    raw = subprocess.run(["git", "-C", str(top), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         capture_output=True, timeout=60).stdout
    files, size = [], 0
    for name in sorted(set(raw.decode("utf-8", "surrogateescape").split("\0"))):
        path = top / name
        if not name or SECRET.search(name) or not path.is_file() and not path.is_symlink():
            continue
        files.append(name)
        with contextlib.suppress(OSError):
            size += path.lstat().st_size
    return files, size


# ---- the other computers

def hosts():
    """The computers this one may send work to: SIMQ_HOSTS (JSON) or the fleet, without itself."""
    try:
        listed = json.loads(os.environ["SIMQ_HOSTS"]) if "SIMQ_HOSTS" in os.environ else DEFAULT_HOSTS
    except ValueError:
        listed = []
    me = machine.HOST.lower()
    return [h for h in listed if h["name"].lower() != me]


def no_route(h):
    """True when this computer cannot reach H at all: the Mac is behind a home router and opens its doors to nobody, so only it
    reaches out. That is a fact of the network, not a failure, and is said as such."""
    return h.get("os") == "macos" and not h.get("rsh") and machine.HOST.lower().startswith("ops")


LOGIN = store.DIR / "gcloud-login.json"
TUNNEL_SEC = 30   # gcloud takes 4 to 7 s to open its tunnel on a busy Mac, and ssh counts them as connecting


def from_outside(h):
    """True when H is in Google's network and this computer is not: the way in is gcloud's tunnel, key and OS Login user."""
    return bool(h.get("cloud")) and not machine.HOST.lower().startswith("ops") and bool(shutil.which("gcloud"))


def os_login():
    """The OS Login user gcloud signs in with, asked of gcloud once and kept; '' when gcloud does not say."""
    if (user := store.read_json(LOGIN, {}).get("user")):
        return user
    user = ""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        user = subprocess.run(["gcloud", "compute", "os-login", "describe-profile", f"--project={PROJECT}",
                              "--format=value(posixAccounts[0].username)"], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL).stdout.strip()
        if user:
            store.make_dirs()
            store.write_json(LOGIN, {"user": user})
    return user


def rsh(h):
    """The ssh-like command that reaches H, as one string that rsync -e takes too."""
    if h.get("rsh"):
        return h["rsh"]
    base = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={TUNNEL_SEC if from_outside(h) else 5}", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=no"]
    if from_outside(h):
        if (user := os_login()):
            base += ["-l", user]
        base += ["-i", str(Path.home() / ".ssh/google_compute_engine"), "-o", "IdentitiesOnly=yes"]
        base += ["-o", "ProxyCommand=" + shlex.join(["gcloud", "compute", "start-iap-tunnel", "%h", "22", "--listen-on-stdin",
                                                     f"--project={PROJECT}", f"--zone={ZONE}", "--verbosity=warning"])]
    return shlex.join(base)


def wrap(h):
    return h.get("wrap", CLOUD_WRAP if h.get("cloud") else [])


def remote_argv(h, script):
    """The whole ssh command that runs SCRIPT (a shell line) on H."""
    path = h.get("path") or (MAC_PATH if h.get("os") == "macos" else "")
    body = (f'PATH="{path}:$PATH"; ' if path else "") + script
    return [*shlex.split(rsh(h)), h["name"], shlex.join([*wrap(h), "sh", "-c", body])]


def ssh_trouble(err, code):
    """Why ssh failed, from what it printed: the cause is often not the last line, which only says that the connection closed."""
    if code == 255 and "Permission denied" in err:   # 255 is ssh itself, not the command it ran there
        return "login refused"
    if re.search(r"\b4047\b|Failed to lookup instance", err):
        return "switched off"
    lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    return lines[-1][:160] if lines else f"no answer (exit {code})"


def probe(h, timeout=TUNNEL_SEC + 10):
    """`simq status --json` of H, or {"error": why there is none}."""
    try:
        done = subprocess.run(remote_argv(h, "simq status --json"), capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"error": f"no answer in {timeout} s"}
    except OSError as e:
        return {"error": str(e)}
    if done.returncode:
        why = ssh_trouble(done.stderr, done.returncode)
        if why == "login refused" and from_outside(h):
            LOGIN.unlink(missing_ok=True)   # the user may have changed: the next probe asks gcloud again
        return {"error": why}
    try:
        status = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        status = None
    return status if isinstance(status, dict) else {"error": "its simq gave no status"}


@contextlib.contextmanager
def cache_open():
    """The cache of what the other computers last said, locked for whoever changes it."""
    store.make_dirs()
    with open(CACHE_LOCK, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = store.read_json(CACHE, {})
        yield data
        store.write_json(CACHE, data)


def survey(hs, now=None):
    """{name: status, or {"error": why}} of HS, each asked at most every PROBE_SEC by whichever job needs it first."""
    from concurrent.futures import ThreadPoolExecutor
    now = now or time.time()
    hs = [h for h in hs if not no_route(h)]
    with cache_open() as data:
        stale = [h for h in hs if now - data.get(h["name"], {}).get("at", 0) >= PROBE_SEC and now >= data.get(h["name"], {}).get("down", 0)]
        for h in stale:
            data.setdefault(h["name"], {"status": {"error": "asked just now"}})["at"] = now
    # Asked with the cache open to all: a job that waits for its lock does not notice that it was started here.
    with ThreadPoolExecutor(max(1, len(stale))) as pool:
        answers = list(zip(stale, pool.map(probe, stale)))
    with cache_open() as data:
        for h, st in answers:
            entry = data.setdefault(h["name"], {})
            entry["status"] = st
            if st.get("error"):
                entry.update(down=now + DOWN_SEC, why=st["error"])
        seen = {h["name"]: data.get(h["name"], {}) for h in hs}
        return {name: {"error": e.get("why") or "unreachable"} if now < e.get("down", 0) else e.get("status") for name, e in seen.items()}


def claim(name, cores, ram_gb, now=None):
    """Takes CORES of what NAME has, until its own numbers show them."""
    now = now or time.time()
    with cache_open() as data:
        taken = [t for t in data.setdefault(name, {}).get("taken", []) if t[0] > now]
        data[name]["taken"] = [*taken, [now + CLAIM_SEC, cores, ram_gb]]


def claimed(name, now=None):
    now = now or time.time()
    data = store.read_json(CACHE, {}).get(name, {})
    live = [t for t in data.get("taken", []) if t[0] > now]
    return sum(t[1] for t in live), sum(t[2] for t in live)


def down(name, why, now=None):
    now = now or time.time()
    with cache_open() as data:
        data.setdefault(name, {}).update(down=now + DOWN_SEC, why=why)


def room(status, job, taken=(0.0, 0.0)):
    """'' if the computer with STATUS can start JOB now, else why not. Idle CPU counts, not only what is booked: CI that
    simq never saw booked fills a machine the booking calls empty."""
    if not status:
        return "unreachable"
    if status.get("error"):
        return status["error"]
    if status.get("on_battery") or status.get("paused"):
        return "on battery"
    if status.get("memory_pressure", 1) >= 3:
        return "out of memory"
    # A job that waits there for its own checkout would wait on an empty machine too.
    if (line := status.get("simq_waiting_for_room", status.get("simq_waiting", 0))):
        return f"{line} job{'s' * (line != 1)} already wait{'s' * (line == 1)} there for room"
    b = status.get("budget") or {}
    booked = b.get("cores_allocatable", status.get("cpus", 0)) - b.get("cores_used", 0) - taken[0]
    busy = status.get("cpu_busy_pct")
    idle = status.get("cpus", 0) * (1 - busy / 100) - taken[0] if busy is not None else booked
    free = min(booked, idle)
    ram = b.get("ram_gb_allocatable", status.get("ram_gb", 0)) - b.get("ram_gb_used", 0) - taken[1]
    need = job["req_cores"]
    if free + 1e-9 < need:
        return f"{max(0.0, free):.1f} idle cores, it books {need:g}"
    if ram + 1e-9 < job["req_ram_gb"]:
        return f"{max(0.0, ram):.1f} GB free, it books {job['req_ram_gb']:g}"
    return ""


def choose(job, need, hs, statuses, taken=None):
    """(host or None, why): the computer that has the most idle cores and can run the job, else what keeps each one."""
    taken = taken or {}
    if need.get("stay"):
        return None, f"stays here: {need['stay']}"
    reasons, best = [], None
    for h in hs:
        if no_route(h):
            reasons.append(f"{h['name']}: no route from here")
        elif (missing := [n for n in need.get("names", []) if n not in offers(h)]):
            reasons.append(f"{h['name']}: no {', '.join(missing)}")
        elif h["name"] in (job.get("refused") or []):
            reasons.append(f"{h['name']}: lacks a command")
        elif (why := room(statuses.get(h["name"]), job, taken.get(h["name"], (0.0, 0.0)))):
            reasons.append(f"{h['name']}: {why}")
        else:
            st = statuses[h["name"]]
            free = st["cpus"] * (1 - (st.get("cpu_busy_pct") or 0) / 100) - taken.get(h["name"], (0.0,))[0]
            if best is None or free > best[0]:
                best = (free, h)
    if best:
        return best[1], f"{best[1]['name']} has {best[0]:.1f} idle cores; here it waits"
    if need.get("names"):
        return None, f"stays here: needs {', '.join(need['names'])} ({need['why']}); " + "; ".join(reasons)
    return None, "stays here: " + "; ".join(reasons) if reasons else "stays here: no other computer"


# ---- running there

def remote_dir(h, job_id, repo):
    base = h.get("home") or (CLOUD_HOME if h.get("cloud") else "")
    return f"{base}/.cache/simq-placed/{repo}/{machine.HOST}-{job_id}" if base else f".cache/simq-placed/{repo}/{machine.HOST}-{job_id}"


def rsync_opts(h):
    opts = ["-e", rsh(h)]
    if wrap(h):
        opts.append("--rsync-path=" + shlex.join([*wrap(h), "rsync"]))
    return opts


def push(h, top, files, dest):
    """Copies FILES of TOP to DEST on H."""
    parent = dest.rsplit("/", 1)[0]
    if subprocess.run(remote_argv(h, f"mkdir -p {shlex.quote(parent)}"), capture_output=True, timeout=60,
                      stdin=subprocess.DEVNULL).returncode:
        raise Lost("cannot reach it")
    done = subprocess.run([rsync_bin(), "-a", "--from0", "--files-from=-", *rsync_opts(h), f"{top}/", f"{h['name']}:{dest}/"],
                          input="\0".join(files).encode("utf-8", "surrogateescape") + b"\0", capture_output=True, timeout=1800)
    if done.returncode:
        raise Lost(f"copy failed ({done.returncode}): {done.stderr.decode(errors='replace')[-200:]}")


def pull(h, top, dest):
    """What the job wrote or changed there, back into TOP. A newer file here stays."""
    excludes = [f"--exclude={g}" for g in SECRET_GLOBS]
    done = subprocess.run([rsync_bin(), "-a", "--update", *excludes, *rsync_opts(h), f"{h['name']}:{dest}/", f"{top}/"],
                          capture_output=True, timeout=1800)
    return done.returncode, done.stderr.decode(errors="replace")[-200:]


def tidy(h, dest):
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(remote_argv(h, f"rm -rf {shlex.quote(dest)}"), capture_output=True, timeout=120, stdin=subprocess.DEVNULL)


def remote_command(h, job, argv, rel, dest, origin_id, portable=False):
    """The shell line that runs the job there: in its copy, under that computer's simq, with nothing of this environment."""
    opts = ["--label", f"{job['label'][:120]} (from {machine.HOST} #{origin_id})", "--timeout", f"{job['timeout_min']:g}",
            "--priority", job["priority"], "--cores", f"{job['cores'] if job.get('cores') else job['req_cores']:g}",
            "--ram", f"{job['req_ram_gb']:g}"]
    env = "SIMQ_NO_PLACE=1"
    if job.get("uid"):   # so that its time in the line there, and its run, are on the same record
        env += " SIMQ_FOR=" + shlex.quote(json.dumps({"uid": job["uid"], "worker": job.get("worker") or "", "guest": True}))
    if job["kind"] == "heavy":
        opts.append("--heavy")
    if job.get("reads_only"):
        opts.append("--reads-only")
    if job.get("max_ram_gb"):
        opts += ["--max-ram", f"{job['max_ram_gb']:g}"]
    prog = argv[0]
    cwd = f"{dest}/{rel}" if rel not in ("", ".") else dest
    image = h.get("image") if portable else None
    if not image:
        return (f"cd {shlex.quote(cwd)} && {{ command -v {shlex.quote(prog)} >/dev/null 2>&1 || exit {MISSING}; }} && "
                f"{env} exec simq run {shlex.join(opts)} -- {shlex.join(argv)}")
    # In the image, with the cores the job was given, as the user who owns the copy. It may grow to the same memory ceiling as
    # outside one, which that computer's simq puts in the environment. The image's id is printed after: it is what the result
    # was made with. A computer without the image builds it, and one that cannot runs the job as it is.
    inner = f'command -v {shlex.quote(prog)} >/dev/null 2>&1 || exit {MISSING}; exec "$@"'
    boxed = shlex.join(["docker", "run", "--rm", "--network", "none" if job.get("offline") else "bridge",
                        "--cpus", f"{job['cores'] if job.get('cores') else job['req_cores']:g}",
                        "--memory", "${SIMQ_CEILING_GB}g", "--user", "$(id -u):$(id -g)",
                        "-e", "HOME=/tmp",   # the image knows no such user: its home would be /, closed to it
                        "-v", f"{dest}:/work", "-w", "/work" + (f"/{rel}" if rel not in ("", ".") else ""), image,
                        "sh", "-c", inner, "sh", *argv])
    for there in ("$(id -u):$(id -g)", "${SIMQ_CEILING_GB}g"):   # worked out on that computer
        boxed = boxed.replace(f"'{there}'", there)
    boxed += ('; c=$?; [ $c -ne 137 ] || echo "simq: killed in the image; its memory limit there is $SIMQ_CEILING_GB GB '
              '(--max-ram sets it)" >&2; exit $c')
    bare = f"{env} simq run {shlex.join(opts)} -- {shlex.join(argv)}"
    boxed = f"{env} simq run {shlex.join(opts)} -- sh -c {shlex.quote(boxed)}"
    build = (f"docker image inspect {shlex.quote(image)} >/dev/null 2>&1 || {{ echo 'simq: building image {image} there' >&2; "
             f"printf %s {shlex.quote(DOCKERFILE)} | docker build -q -t {shlex.quote(image)} - >/dev/null 2>&1; }}; ")
    return (f"cd {shlex.quote(cwd)} && {build}if docker image inspect {shlex.quote(image)} >/dev/null 2>&1; then {boxed}; c=$?; "
            f"echo \"simq: ran in image {image} $(docker image inspect --format '{{{{.Id}}}}' {shlex.quote(image)})\" >&2; exit $c; "
            f"else echo 'simq: no image {image} there, ran as it is' >&2; command -v {shlex.quote(prog)} >/dev/null 2>&1 || exit {MISSING}; "
            f"{bare.replace('simq run', 'exec simq run', 1)}; fi")


def image_of(output):
    """{'image', 'image_id'} of the image a job's output says it ran in, or {}: what its result was made with."""
    found = re.findall(r"(?m)^\S+: ran in image (\S+) (sha256:[0-9a-f]+)", output)
    return {"image": found[-1][0], "image_id": found[-1][1]} if found else {}


def execute(h, job, argv, *, spawn, say):
    """Runs JOB on H and brings its files back; the command's exit code. SPAWN(argv) starts the ssh and returns (process, wait),
    where wait() finishes its output. Raises Lost or Unfit."""
    top = toplevel(job["cwd"])
    files, size = tree(top)
    if size > MAX_TREE_BYTES:
        raise Unfit(f"its tree is {size / 2**30:.1f} GB")
    dest = remote_dir(h, job["id"], top.name)
    rel = os.path.relpath(job["cwd"], top)
    push(h, top, files, dest)
    kept = False
    try:
        proc, wait = spawn(remote_argv(h, remote_command(h, job, argv, rel, dest, job["id"], portable=not (job.get("needs") or {}).get("names"))))
        code = proc.wait()
        wait()
        if code == 255:
            raise Lost("the connection dropped")
        if code == MISSING:
            raise Unfit(f"{argv[0]} is not installed there")
        if code and not (job.get("needs") or {}).get("stated"):   # it may have missed a tool nobody named: only a failure here is the job's own
            raise Unfit(f"exit {code} there, and it does not say what it needs; `# simq: portable` in the script makes that final")
        if not job.get("reads_only"):
            rc, err = pull(h, top, dest)
            if rc:   # it ran: running it again here would be worse than leaving its files there
                kept = True
                say(f"its files did not come back ({rc}: {err}); they are in {h['name']}:{dest}")
        return code
    except (Lost, Unfit):
        raise
    finally:
        if not kept:
            tidy(h, dest)
