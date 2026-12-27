"""The board's page on a server that is always up. BuildHost, busy with builds, pushes it the posts and files and
carries out what Ben does here; the page itself never waits for homebase. Everything is behind a cookie that only
homebase's own page, reachable on Ben's tailnet alone, can hand out."""
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

RECENT = 400            # posts inside the page itself; it asks for the others once it is drawn
COOKIE_DAYS = 400       # the longest a browser keeps one
TICKET_SECONDS = 300
OFFER_AGAIN = 60        # a job homebase took and never finished is offered again
FILE_DAYS = 14


def signed(key: str, what: str, until: int) -> str:
    return f"{until}.{hmac.new(key.encode(), f'{what}:{until}'.encode(), hashlib.sha256).hexdigest()}"


def valid(key: str, what: str, token: str) -> bool:
    until = token.split(".")[0]
    return until.isdigit() and int(until) > time.time() and hmac.compare_digest(token, signed(key, what, int(until)))


def from_own_page(h: BaseHTTPRequestHandler) -> bool:
    """Whether a request that changes something came from this very page. A browser always says which page sends a POST;
    without this, any site Ben visits could have his browser post here in his name."""
    origin = h.headers.get("Origin")
    return h.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none") and (
        origin is None or urlsplit(origin).netloc == h.headers.get("Host"))


def send_bytes(h: BaseHTTPRequestHandler, code: int, ctype: str, data: bytes, headers: dict | None = None) -> None:
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    if len(data) > 2048 and "gzip" in h.headers.get("Accept-Encoding", ""):
        data = gzip.compress(data, 5)
        h.send_header("Content-Encoding", "gzip")
    for k, v in {"Content-Length": str(len(data)), "Cache-Control": "no-store", **(headers or {})}.items():
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(data)


_VIDEO_LOCKS_GUARD = threading.Lock()
_VIDEO_LOCKS: dict[str, threading.Lock] = {}


def _find_tool(name: str) -> str | None:
    if found := shutil.which(name):
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        cand = Path(prefix) / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def web_video_path(target: Path) -> Path:
    """Return a cached browser-playable MP4 (H.264 yuv420p + AAC + faststart) for .mov/.mkv/.m4v masters,
    stream-copying H.264 video when already browser-safe so remuxing PCM audio takes <1s. Falls back to
    target unchanged if ffmpeg is unavailable (e.g. slim container)."""
    if target.suffix.lower() not in (".mov", ".mkv", ".m4v"):
        return target
    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg:
        return target
    st = target.stat()
    key = hashlib.sha256(f"{target.resolve()}:{st.st_mtime_ns}:{st.st_size}".encode()).hexdigest()[:16]
    cache_dir = Path(os.environ.get("BOARD_WEB_VIDEO_CACHE") or "~/.cache/board/web-video").expanduser()
    cached = cache_dir / f"{key}.mp4"
    if cached.is_file() and cached.stat().st_size > 0:
        return cached
    with _VIDEO_LOCKS_GUARD:
        lock = _VIDEO_LOCKS.setdefault(key, threading.Lock())
    with lock:
        if cached.is_file() and cached.stat().st_size > 0:
            return cached
        cache_dir.mkdir(parents=True, exist_ok=True)
        v_copy, a_copy = False, False
        if ffprobe := _find_tool("ffprobe"):
            try:
                p = subprocess.run(
                    [ffprobe, "-v", "error", "-show_entries", "stream=codec_type,codec_name,pix_fmt", "-of", "json", str(target)],
                    capture_output=True, text=True, timeout=15, check=False,
                )
                if p.returncode == 0:
                    streams = json.loads(p.stdout or "{}").get("streams", [])
                    v = next((s for s in streams if s.get("codec_type") == "video"), None)
                    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
                    v_copy = bool(v and v.get("codec_name") == "h264" and v.get("pix_fmt") == "yuv420p")
                    a_copy = bool(a and a.get("codec_name") in ("aac", "mp3"))
            except Exception:
                pass
        tmp = cache_dir / f".{key}.{os.getpid()}.tmp.mp4"
        cmd = [ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(target), "-map", "0:v:0", "-map", "0:a:0?"]
        cmd += ["-c:v", "copy"] if v_copy else ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "18", "-preset", "veryfast"]
        cmd += ["-c:a", "copy"] if a_copy else ["-c:a", "aac", "-b:a", "320k"]
        cmd += ["-movflags", "+faststart", str(tmp)]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=300, check=False)
            if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
                os.replace(tmp, cached)
                return cached
        except Exception:
            pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
    return target


def send_file(h: BaseHTTPRequestHandler, target: Path, headers: dict | None = None, *, head_only: bool = False) -> None:
    """A file, or the part of it a player asks for."""
    if parse_qs(urlsplit(getattr(h, "path", "")).query).get("web") == ["1"]:
        target = web_video_path(target)
    size = target.stat().st_size
    start, end, partial = 0, size - 1, False
    m = re.match(r"bytes=(\d*)-(\d*)", (h.headers.get("Range") or "").strip())
    if m and any(m.groups()):
        first, last = m.groups()
        start = int(first) if first else max(0, size - int(last))
        end = min(int(last) if first and last else size - 1, size - 1)
        partial = start <= end
    length = max(0, end - start + 1)
    h.send_response(206 if partial else 200)
    for k, v in {"Content-Type": mimetypes.guess_type(str(target))[0] or "application/octet-stream", "Accept-Ranges": "bytes",
                 "Content-Length": str(length), **(headers or {})}.items():
        h.send_header(k, v)
    if partial:
        h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    h.end_headers()
    if head_only:
        return
    with target.open("rb") as f:
        f.seek(start)
        while length > 0 and (chunk := f.read(min(65536, length))):
            h.wfile.write(chunk)
            length -= len(chunk)


def changes_wanted(query: str) -> tuple[int, str] | None:
    """The last post a page has and when it was told, two minutes earlier for a file attached just after its post."""
    q = parse_qs(query)
    try:
        since = datetime.fromisoformat(q["since"][0].replace("Z", "+00:00")) - timedelta(minutes=2)
        return int(q["after"][0]), since.strftime("%Y-%m-%dT%H:%M:%SZ")
    except (KeyError, ValueError):
        return None


class Board:
    def __init__(self, folder: Path):
        self.folder, self.files = folder, folder / "files"
        self.files.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Condition()
        self._file_locks_guard = threading.Lock()
        self._file_locks: dict[str, threading.Lock] = {}
        self._fetch_guard = threading.Lock()
        self._fetching: dict[str, list] = {}
        self.posts: dict[int, dict] = {}
        self.state: dict = {}
        self.template = ""
        self.jobs: dict[str, dict] = {}
        self.used: set[str] = set()
        self.changes = 0
        self.boot = secrets.token_hex(4)
        self.looked = ""
        saved = folder / "board.json"
        if saved.exists():
            d = json.loads(saved.read_text())
            self.template, self.state, self.jobs = d["template"], d["state"], d["jobs"]
            self.posts = {p["id"]: p for p in d["posts"]}

    def save(self) -> None:
        tmp = self.folder / "board.json.new"
        tmp.write_text(json.dumps({"template": self.template, "state": self.state, "posts": list(self.posts.values()), "jobs": self.jobs}))
        tmp.replace(self.folder / "board.json")

    def push(self, d: dict) -> dict:
        with self.lock:
            if d.get("template"):
                self.template = d["template"]
            state = d.get("state") or {}
            for p in state.pop("posts", []):
                if self.posts.get(p["id"]) != p:
                    self.posts[p["id"]] = p
                    self.changes += 1
            # A page fetches again when this changes, so not for a clock that ticked or load that wiggled.
            aw = state.get("active_work")
            aw_look = {k: v for k, v in aw.items() if k != "hosts"} if isinstance(aw, dict) else aw
            look = json.dumps([{k: v for k, v in state.items() if k not in ("generated_at", "version", "online", "hosts", "active_work")},
                               [{k: v for k, v in a.items() if k != "updated_at"} for a in state.get("online", [])],
                               aw_look], sort_keys=True)
            if len(state) > 1 and look != self.looked:
                self.looked = look
                self.changes += 1
            self.state.update(state)
            self.save()
            return {"after": max((p["arrived"] for p in self.posts.values()), default=0), "template": zlib_name(self.template),
                    "missing": self.missing()}

    def missing(self) -> list[str]:
        """Files of the last two days' posts that are not here yet, newest first."""
        cut = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2 * 86400))
        found = []
        for p in sorted(self.posts.values(), key=lambda p: -p["arrived"]):
            if p["created_at"] < cut or p["status"] == "archived":
                continue
            found += [f["rel"] for a in p.get("attachments", []) for f in a.get("files", []) if not (self.files / f["rel"]).exists()]
        return found[:20]

    def version(self) -> str:
        return f"{self.boot}.{self.changes}"

    def view(self, wanted: tuple[int, str] | None = None, everything: bool = True) -> dict:
        with self.lock:
            posts = sorted(self.posts.values(), key=lambda p: p["id"])
            partial = False
            if wanted:
                posts = [p for p in posts if p["arrived"] > wanted[0] or (p.get("updated_at") or "") >= wanted[1]]
            else:
                posts = [p for p in posts if p["status"] != "archived"]
                if not everything and len(posts) > RECENT:
                    newest = sorted(p["arrived"] for p in posts)[-RECENT]
                    waiting = set(self.state.get("waiting", []))
                    posts, partial = [p for p in posts if p["arrived"] >= newest or p["id"] in waiting], True
            return {**self.state, "version": self.version(), "posts": posts, "partial": partial}

    def ask(self, method: str, path: str, ctype: str = "", body: bytes = b"", wait: float = 25) -> dict | None:
        """Have homebase do it. None when it has not answered in time: the job stays, and is done when homebase is back."""
        job = {"id": secrets.token_hex(8), "method": method, "path": path, "type": ctype, "body": base64.b64encode(body).decode(), "given": 0, "at": time.time()}
        with self.lock:
            self.jobs[job["id"]] = job
            if path == "/api/posts":
                self.save()
            self.lock.notify_all()
            self.lock.wait_for(lambda: "answer" in job, wait)
            if "answer" in job or path != "/api/posts":
                self.jobs.pop(job["id"], None)
            return job.get("answer")

    def offer(self, wait: float) -> list[dict]:
        def due():
            return [j for j in self.jobs.values() if "answer" not in j and time.time() - j["given"] > OFFER_AGAIN]
        with self.lock:
            self.lock.wait_for(due, wait)
            jobs = due()
            for j in jobs:
                j["given"] = time.time()
            return [{k: j[k] for k in ("id", "method", "path", "type", "body")} for j in jobs]

    def answer(self, job_id: str, code: int, ctype: str, body: bytes, headers: dict | None = None) -> None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job:
                job["answer"] = {"code": code, "type": ctype, "body": body, "headers": headers or {}}
                self.jobs.pop(job_id)
                if job["path"] == "/api/posts":
                    self.save()
                self.lock.notify_all()

    def inside(self, rel: str) -> Path | None:
        target = (self.files / unquote(rel).lstrip("/")).resolve()
        return target if target.is_relative_to(self.files.resolve()) and target != self.files.resolve() else None

    def file_lock(self, target: Path) -> threading.Lock:
        key = str(target)
        with self._file_locks_guard:
            lock = self._file_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._file_locks[key] = lock
            return lock

    def write_file_chunk(self, target: Path, at: int, size: int, data: bytes) -> bool:
        with self.file_lock(target):
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name(f".{target.name}.part")
            if at > 0 and not part.exists():
                return target.is_file() and target.stat().st_size == size
            with part.open("r+b" if at and part.exists() else "wb") as f:
                f.seek(at)
                f.write(data)
            if at + len(data) >= size:
                part.replace(target)
                self.tidy()
            return True

    def fetch_file(self, path: str, target: Path, wait: float = 90) -> dict | None:
        """Fetch an uncached file from homebase once; concurrent callers for the same path share that transfer."""
        key = str(target)
        with self._fetch_guard:
            if target.is_file():
                return None
            inflight = self._fetching.get(key)
            if inflight is None:
                inflight = [threading.Event(), None]
                self._fetching[key] = inflight
                owner = True
            else:
                owner = False
        if not owner:
            inflight[0].wait(wait)
            return inflight[1]
        try:
            got = self.ask("GET", path, wait=wait)
            inflight[1] = got
            return got
        finally:
            inflight[0].set()
            with self._fetch_guard:
                if self._fetching.get(key) is inflight:
                    self._fetching.pop(key, None)

    def tidy(self) -> None:
        for f in self.files.rglob("*"):
            if f.is_file() and time.time() - f.stat().st_mtime > FILE_DAYS * 86400:
                f.unlink(missing_ok=True)


def zlib_name(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def handler(board: Board, key: str):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        timeout = 60

        def log_message(self, *a):
            pass

        def end_headers(self):
            for k, v in (("Strict-Transport-Security", "max-age=31536000"), ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "same-origin"),
                         ("X-Robots-Tag", "noindex, nofollow"), ("X-Frame-Options", "SAMEORIGIN")):
                self.send_header(k, v)
            if self.path.startswith("/files/"):  # an agent's page may carry anybody's script: it runs, but as a stranger to the board
                self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-popups allow-forms allow-modals")
            super().end_headers()

        def body(self) -> bytes:
            data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            return gzip.decompress(data) if self.headers.get("Content-Encoding") == "gzip" else data

        def reply(self, code: int, what, ctype: str = "application/json", headers: dict | None = None) -> None:
            send_bytes(self, code, ctype, what if isinstance(what, bytes) else (what if isinstance(what, str) else json.dumps(what)).encode(), headers)

        def homebase(self) -> bool:
            return hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {key}".encode())

        def ben(self) -> bool:
            m = re.search(r"(?:^|;\s*)__Host-board=([\w.]+)", self.headers.get("Cookie", ""))
            return bool(m) and valid(key, "cookie", m.group(1))

        def refuse(self) -> None:
            self.close_connection = True  # what it was sending is left unread
            self.reply(403, "<!doctype html><meta name=viewport content='width=device-width'><title>Board</title>"
                            "<p>Open the board once from its usual address on this device, and it brings you here.</p>", "text/html; charset=utf-8")

        def do_HEAD(self):
            u = urlsplit(self.path)
            if u.path == "/healthz":
                return self.reply(200, b"", "text/plain")
            if not self.ben():
                return self.reply(403, b"", "text/plain")
            if u.path.startswith("/files/"):
                target = board.inside(u.path[len("/files/"):])
                if not target:
                    return self.reply(404, b"", "text/plain")
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"}, head_only=True)
                got = board.fetch_file(u.path, target, wait=90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"}, head_only=True)
                return self.reply(got["code"] if got else 504, b"", "text/plain")
            self.reply(404, b"", "text/plain")

        def do_GET(self):
            u = urlsplit(self.path)
            if u.path == "/healthz":
                return self.reply(200, "ok", "text/plain")
            if u.path == "/enter":
                ticket = (parse_qs(u.query).get("k") or [""])[0]
                if not valid(key, "enter", ticket) or ticket in board.used:
                    return self.refuse()
                board.used.add(ticket)
                cookie = signed(key, "cookie", int(time.time()) + COOKIE_DAYS * 86400)
                return self.reply(303, b"", "text/plain", {"Location": "/", "Set-Cookie": f"__Host-board={cookie}; Path=/; Max-Age={COOKIE_DAYS * 86400}; HttpOnly; Secure; SameSite=Lax"})
            if u.path == "/sync/jobs":
                return self.reply(200, board.offer(20)) if self.homebase() else self.refuse()
            if not self.ben():
                return self.refuse()
            if u.path in ("/", "/index.html"):
                if not board.template:
                    return self.reply(503, "The board has not reached this server yet.", "text/plain")
                data = json.dumps(board.view(everything=False)).replace("</", "<\\/")
                return self.reply(200, board.template.replace("__BOARD_DATA__", data), "text/html; charset=utf-8")
            if u.path == "/api/version":
                return self.reply(200, {"v": board.version()})
            if u.path == "/api/state":
                return self.reply(200, board.view(changes_wanted(u.query)))
            if u.path in ("/api/workers", "/api/orders", "/api/simq") or u.path.startswith("/api/workers/"):
                return self.pass_on(board.ask("GET", self.path, wait=25))
            if u.path.startswith("/files/"):
                target = board.inside(u.path[len("/files/"):])
                if not target:
                    return self.reply(404, "not found", "text/plain")
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"})
                got = board.fetch_file(u.path, target, wait=90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"})
                return self.pass_on(got)
            self.reply(404, "not found", "text/plain")

        def pass_on(self, got: dict | None) -> None:
            if got:
                return self.reply(got["code"], got["body"], got["type"], got.get("headers") or None)
            self.reply(504, {"error": "homebase has not answered"})

        def do_POST(self):
            u = urlsplit(self.path)
            if u.path.startswith("/sync/"):
                if not self.homebase():
                    return self.refuse()
                data = self.body()
                if u.path == "/sync/state":
                    return self.reply(200, board.push(json.loads(data)))
                if u.path == "/sync/file":
                    q = {k: v[0] for k, v in parse_qs(u.query).items()}
                    target = board.inside(quote(q["path"]))
                    if not target:
                        return self.reply(400, {"error": "bad path"})
                    if not board.write_file_chunk(target, int(q["at"]), int(q["size"]), data):
                        return self.reply(409, {"error": "missing part"})
                    return self.reply(200, {"ok": True})
                if u.path.startswith("/sync/done/"):
                    extra = {}
                    if dstat := self.headers.get("X-Dictation-Status"):
                        extra["X-Dictation-Status"] = dstat
                    board.answer(u.path.rsplit("/", 1)[1], int(self.headers["X-Code"]), self.headers.get("Content-Type", ""), data, extra)
                    return self.reply(200, {"ok": True})
                return self.reply(404, {"error": "not found"})
            if not self.ben() or not from_own_page(self) or not self.headers.get("Origin"):
                return self.refuse()
            data = self.body()
            # Stay strictly under OFFER_AGAIN (60s) so a slow transcribe never double-dispatches.
            got = board.ask("POST", self.path, self.headers.get("Content-Type", ""), data, wait=55 if u.path == "/api/transcribe" else 25)
            if not got and u.path == "/api/posts":
                return self.reply(202, {"queued": True})
            self.pass_on(got)

    return Handler


if __name__ == "__main__":
    folder = Path(os.environ.get("BOARD_DATA", "/data"))
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), handler(Board(folder), os.environ["BOARD_FRONT_KEY"])).serve_forever()
