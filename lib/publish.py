"""Keeps the board's page on its server (front/front.py) current from the Mac that holds the board, and does here what Ben does there."""
import base64
import gzip
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "front"))
from front import ci_sentinel_cache_rel, is_web_playable_mp4, web_preview_rel, web_video_path

CHUNK = 8 << 20  # Cloudflare takes no request over 100 MB
MAY = re.compile(r"POST /api/(posts|boards|status|settings|read|transcribe|self-update|push/(register|unregister)|attention(/events|/[A-Za-z0-9._-]+/(resolve|dismiss))?|workers/spawn|workers/[A-Za-z0-9._-]+/(send|migrate|kill)|orders/(reorder|[0-9]+/(migrate|priority|cancel))|tabs/(close|prune)|simq/(priority|due|rm|slots|cap|reorder)|ci/(seed|promote|deliver|fix|sweep|run|tick|pause|resume|sentinels/approve))$|GET /files/|GET /api/(attention(/[A-Za-z0-9._-]+/audio/[0-9]+)?|read|orders|workers|active|usage|simq|simq/log|job-log|workers/[A-Za-z0-9._-]+/tail|ci(/runs/[A-Za-z0-9._-]+|/audio/[A-Za-z0-9._-]+|/sentinels/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/audio)?)(\?.*)?$")
FULL_SECONDS = float(os.environ.get("BOARD_FULL_SECONDS", 20))  # who is online takes a scan of every program running here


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

    def __init__(self, front, key, here, state, posts_mark, template, find_file, on_activity=None, find_ci_audio=None, find_attention_audio=None, find_ci_sentinel_audio=None):
        self.front, self.key, self.here = front, key, here
        self.state, self.posts_mark, self.template, self.find_file = state, posts_mark, template, find_file
        self.on_activity = on_activity
        self.find_ci_audio = find_ci_audio
        self.find_attention_audio = find_attention_audio
        self.find_ci_sentinel_audio = find_ci_sentinel_audio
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

    def _upload_path(self, rel, path):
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

    def send_file(self, rel):
        return self._upload_path(rel, self.find_file(rel))

    def keep_current(self):
        """New posts within a second or two, everything else every FULL_SECONDS."""
        mark = since = template = None
        after, full_at = 0, 0.0
        while True:
            try:
                now_mark, now_template, full = self.posts_mark(), self.template(), time.time() - full_at > FULL_SECONDS
                if full or now_mark != mark:
                    state = self.state(after, since, full)
                    payload = {"state": state if full else {"posts": state["posts"], "attention": state.get("attention", []), "generated_at": state["generated_at"]}}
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
                    if got.get("client_activity") and self.on_activity:
                        try:
                            self.on_activity(got["client_activity"])
                        except Exception:
                            pass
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
            elif job["method"] == "GET" and (m_ci := re.fullmatch(r"/api/ci/audio/([A-Za-z0-9._-]+)", job["path"].split("?", 1)[0])):
                uid = m_ci.group(1)
                wav_path = self.find_ci_audio(uid) if (self.find_ci_audio and ".." not in uid) else None
                if wav_path and wav_path.is_file() and self._upload_path(f"_ci_audio/{uid}.wav", wav_path):
                    answer = 200, "text/plain", b"sent", {}
                else:
                    answer = 404, "application/json", b'{"error":"audio not found"}', {}
            elif job["method"] == "GET" and (m_cs := re.fullmatch(r"/api/ci/sentinels/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/audio", job["path"].split("?", 1)[0])):
                u_cs = urlsplit(job["path"])
                parsed_cs = ci_sentinel_cache_rel(m_cs.group(1), m_cs.group(2), u_cs.query)
                if not parsed_cs:
                    answer = 400, "application/json", b'{"error":"invalid sentinel identifier"}', {}
                else:
                    track_cs, cache_rel_cs, _ = parsed_cs
                    wav_path = self.find_ci_sentinel_audio(m_cs.group(1), m_cs.group(2), track_cs) if self.find_ci_sentinel_audio else None
                    if wav_path and wav_path.is_file() and self._upload_path(cache_rel_cs, wav_path):
                        answer = 200, "text/plain", b"sent", {}
                    else:
                        answer = 404, "application/json", b'{"error":"audio not found"}', {}
            elif job["method"] == "GET" and (m_att := re.fullmatch(r"/api/attention/([A-Za-z0-9._-]+)/audio/([0-9]+)", job["path"].split("?", 1)[0])):
                uid, idx_str = m_att.group(1), m_att.group(2)
                aud_path = self.find_attention_audio(uid, int(idx_str)) if (self.find_attention_audio and ".." not in uid) else None
                if aud_path and aud_path.is_file() and self._upload_path(f"_att_audio/{uid}__{idx_str}.audio", aud_path):
                    answer = 200, "text/plain", b"sent", {}
                else:
                    answer = 404, "application/json", b'{"error":"audio not found"}', {}
            elif job["method"] == "GET" and job["path"].startswith("/files/"):
                u_job = urlsplit(job["path"])
                rel = urllib.request.unquote(u_job.path[len("/files/"):]).lstrip("/")
                is_web = parse_qs(u_job.query).get("web") == ["1"]
                deadline = time.time() + self.FILE_WAIT_SECONDS
                path = self.find_file(rel)
                while path is None and time.time() < deadline:
                    time.sleep(0.25)
                    path = self.find_file(rel)
                if is_web and path and path.is_file():
                    web_path = web_video_path(path)
                    upload_rel = web_preview_rel(rel)
                    if web_path and web_path.is_file() and is_web_playable_mp4(web_path) and self._upload_path(upload_rel, web_path):
                        answer = 200, "text/plain", b"sent", {}
                    else:
                        answer = 500, "text/plain", b"failed to prepare browser-playable video", {}
                elif path and path.is_file() and self.send_file(rel):
                    answer = 200, "text/plain", b"sent", {}
                else:
                    code, ctype, body = fetch(self.here + job["path"], None, {"X-Board-Proxied": "1"}, 90)
                    answer = code, ctype, body, {}
            else:
                data = base64.b64decode(job["body"]) if job["method"] == "POST" else None
                hdrs_in = {"X-Board-Proxied": "1"}
                if data:
                    hdrs_in["Content-Type"] = job["type"]
                path_only = job["path"].split("?", 1)[0]
                is_transcribe = path_only == "/api/transcribe"
                local_timeout = 50 if is_transcribe else 90
                try:
                    try:
                        code, ctype, body, hdrs = _fetch_full(self.here + job["path"], data, hdrs_in, local_timeout)
                    except (ConnectionRefusedError, ConnectionResetError, BrokenPipeError, http.client.RemoteDisconnected, urllib.error.URLError) as first_exc:
                        if job["method"] == "GET" or is_transcribe:
                            time.sleep(0.5)
                            code, ctype, body, hdrs = _fetch_full(self.here + job["path"], data, hdrs_in, local_timeout)
                        else:
                            raise first_exc
                except TimeoutError:
                    if path_only == "/api/posts":
                        raise
                    code, ctype, body, hdrs = 504, "application/json", b'{"error":"Whisper timed out on homebase."}' if is_transcribe else b'{"error":"homebase request timed out"}', {}
                except (OSError, http.client.HTTPException) as exc:
                    if path_only == "/api/posts":
                        raise
                    err_msg = "Board server restarting on homebase — try again." if is_transcribe else f"homebase unreachable: {exc}"
                    code, ctype, body, hdrs = 502, "application/json", json.dumps({"error": err_msg}).encode("utf-8"), {}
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
