"""Keeps the board's page on its server (front/front.py) current from the Mac that holds the board, and does here what Ben does there."""
import base64
import gzip
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode

CHUNK = 8 << 20  # Cloudflare takes no request over 100 MB
MAY = re.compile(r"POST /api/(posts|boards|status|settings|transcribe|self-update|workers/spawn|workers/[A-Za-z0-9._-]+/(send|migrate|kill)|orders/[0-9]+/migrate|tabs/(close|prune)|simq/(priority|due|rm|slots|cap))$|GET /files/|GET /api/(orders|workers|simq|workers/[A-Za-z0-9._-]+/tail)(\?.*)?$")
FULL_SECONDS = 20  # who is online takes a scan of every program running here


def _fetch_full(url, data=None, headers=None, timeout=60):
    """(code, type, body, headers), whatever the code."""
    req = urllib.request.Request(url, data=data, headers={"User-Agent": "board", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read(), dict(r.headers.items())
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", ""), e.read(), dict(e.headers.items())


def fetch(url, data=None, headers=None, timeout=60):
    """(code, type, body), whatever the code."""
    code, ctype, body, _ = _fetch_full(url, data, headers, timeout)
    return code, ctype, body


class Publisher:
    FILE_WAIT_SECONDS = 5.0

    def __init__(self, front, key, here, state, posts_mark, template, find_file):
        self.front, self.key, self.here = front, key, here
        self.state, self.posts_mark, self.template, self.find_file = state, posts_mark, template, find_file
        self.ok_at = 0.0       # when the front last took a push
        self.done = {}         # answers it may not have heard
        self._missing_lock = threading.Lock()
        self._missing = []
        self._files_wake = threading.Event()
        self._send_guard = threading.Lock()
        self._sending = {}

    def up(self):
        return time.time() - self.ok_at < 90

    def call(self, path, data=None, headers=None, timeout=60):
        code, _, body = fetch(self.front + path, data, {"Authorization": f"Bearer {self.key}", **(headers or {})}, timeout)
        if code != 200:
            raise OSError(f"{path.split('?')[0]} answered {code}")
        return json.loads(body)

    def push(self, payload):
        got = self.call("/sync/state", gzip.compress(json.dumps(payload).encode(), 5), {"Content-Encoding": "gzip", "Content-Type": "application/json"})
        self.ok_at = time.time()
        return got

    def queue_missing(self, rels):
        if not rels:
            return
        with self._missing_lock:
            seen = set(self._missing)
            added = False
            for rel in rels:
                if rel not in seen:
                    self._missing.append(rel)
                    seen.add(rel)
                    added = True
        if added:
            self._files_wake.set()

    def send_file(self, rel):
        with self._send_guard:
            inflight = self._sending.get(rel)
            if inflight is None:
                inflight = [threading.Event(), False]
                self._sending[rel] = inflight
                owner = True
            else:
                owner = False
        if not owner:
            inflight[0].wait()
            return inflight[1]
        try:
            path = self.find_file(rel)
            if not path or not path.is_file():
                return False
            size, at = path.stat().st_size, 0
            with path.open("rb") as f:
                while True:
                    chunk = f.read(CHUNK)
                    self.call("/sync/file?" + urlencode({"path": rel, "at": at, "size": size}), chunk, {"Content-Type": "application/octet-stream"}, 120)
                    at += len(chunk)
                    if at >= size or not chunk:
                        inflight[1] = True
                        return True
        finally:
            inflight[0].set()
            with self._send_guard:
                if self._sending.get(rel) is inflight:
                    self._sending.pop(rel, None)

    def keep_current(self):
        """New posts within a second or two, everything else every FULL_SECONDS."""
        mark = since = template = None
        after, full_at = 0, 0.0
        while True:
            try:
                now_mark, now_template, full = self.posts_mark(), self.template(), time.time() - full_at > FULL_SECONDS
                if full or now_mark != mark:
                    state = self.state(after, since, full)
                    payload = {"state": state if full else {"posts": state["posts"], "generated_at": state["generated_at"]}}
                    if now_template != template:
                        payload["template"], payload["state"] = now_template, state
                    got = self.push(payload)
                    if since and got["after"] < after:  # it lost its copy
                        since = template = None
                        continue
                    mark, template, since, after = now_mark, now_template, state["generated_at"], got["after"]
                    if full:
                        full_at = time.time()
                    if got.get("missing"):
                        self.queue_missing(got["missing"])
            except (OSError, ValueError, KeyError) as e:
                print(f"board front: {e}", file=sys.stderr, flush=True)
                since = template = None
                time.sleep(10)
            time.sleep(1)

    def keep_files(self):
        while True:
            with self._missing_lock:
                rel = self._missing.pop(0) if self._missing else None
                if not self._missing:
                    self._files_wake.clear()
            if rel is None:
                self._files_wake.wait(3)
                continue
            try:
                self.send_file(rel)
            except Exception as e:
                print(f"board front: {Path(rel).name}: {e}", file=sys.stderr, flush=True)

    def do(self, job):
        if job["id"] not in self.done:
            extra_headers = {}
            if not MAY.match(f"{job['method']} {job['path']}"):
                answer = 403, "application/json", b'{"error":"not from there"}', {}
            elif job["method"] == "GET" and job["path"].startswith("/files/"):
                rel = urllib.request.unquote(job["path"].split("?", 1)[0][len("/files/"):])
                deadline = time.time() + self.FILE_WAIT_SECONDS
                path = self.find_file(rel)
                while path is None and time.time() < deadline:
                    time.sleep(0.25)
                    path = self.find_file(rel)
                if path and path.is_file() and self.send_file(rel):
                    answer = 200, "text/plain", b"sent", {}
                else:
                    code, ctype, body = fetch(self.here + job["path"], None, {}, 90)
                    answer = code, ctype, body, {}
            else:
                data = base64.b64decode(job["body"]) if job["method"] == "POST" else None
                code, ctype, body, hdrs = _fetch_full(self.here + job["path"], data, {"Content-Type": job["type"]} if data else {}, 90)
                for k, v in hdrs.items():
                    if k.lower() == "x-dictation-status":
                        extra_headers["X-Dictation-Status"] = v
                answer = code, ctype, body, extra_headers
            self.done[job["id"]] = answer
            while len(self.done) > 200:
                self.done.pop(next(iter(self.done)))
        code, ctype, body, extra_headers = self.done[job["id"]]
        self.call(f"/sync/done/{job['id']}", body or b"", {"X-Code": str(code), "Content-Type": ctype or "text/plain", **extra_headers})

    def do_jobs(self):
        def one(job):
            try:
                self.do(job)
            except Exception as e:
                print(f"board front: {job['path']}: {e}", file=sys.stderr, flush=True)
        while True:
            try:
                for job in self.call("/sync/jobs", timeout=40):
                    threading.Thread(target=one, args=(job,), daemon=True).start()
            except (OSError, ValueError) as e:
                print(f"board front: {e}", file=sys.stderr, flush=True)
                time.sleep(5)

    def start(self):
        for work in (self.keep_current, self.keep_files, self.do_jobs):
            threading.Thread(target=work, daemon=True).start()
        return self
