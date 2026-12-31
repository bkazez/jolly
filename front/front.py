"""The board's page on a server that is always up. Homebase, busy with builds, pushes it the posts and files and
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
import unicodedata
from datetime import datetime, timedelta
from http import HTTPStatus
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
_WEB_PLAYABLE_CACHE_GUARD = threading.Lock()
_WEB_PLAYABLE_CACHE: dict[tuple[str, int, int], bool] = {}
_FFMPEG_FILTERS_CACHE: set[str] | None = None


def _find_tool(name: str) -> str | None:
    if name in ("ffmpeg", "ffprobe") and os.environ.get("BOARD_NO_FFMPEG") == "1":
        return None
    if found := shutil.which(name):
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        cand = Path(prefix) / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _ffmpeg_has_filter(name: str) -> bool:
    global _FFMPEG_FILTERS_CACHE
    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg:
        return False
    if _FFMPEG_FILTERS_CACHE is None:
        found: set[str] = set()
        try:
            p = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=10, check=False)
            if p.returncode == 0:
                for line in p.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and all(c in ".TSC" for c in parts[0]):
                        found.add(parts[1])
        except Exception:
            pass
        _FFMPEG_FILTERS_CACHE = found
    return name in _FFMPEG_FILTERS_CACHE


MEDIA_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".aif": "audio/aiff",
    ".aiff": "audio/aiff",
}


def ci_sentinel_cache_rel(slug: str, mix_key: str, query: str = "") -> tuple[str, str, str] | None:
    """Return `(track, cache_rel, fetch_path)` for `/api/ci/sentinels/<slug>/<mix_key>/audio`."""
    if not slug or not mix_key or ".." in slug or ".." in mix_key:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]+", slug) or not re.fullmatch(r"[A-Za-z0-9._-]+", mix_key):
        return None
    q = parse_qs(query or "")
    track = ((q.get("track") or ["mix"])[0] or "mix").strip().lower()
    if track not in ("mix", "lead", "residual"):
        return None
    ver = ((q.get("v") or [""])[0] or "").strip()
    if ver and (not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", ver) or ".." in ver):
        return None
    ver_suffix = f"__{ver}" if ver else ""
    cache_rel = f"_ci_sentinel_audio/{slug}__{mix_key}__{track}{ver_suffix}.wav"
    qs_parts: list[str] = []
    if track != "mix":
        qs_parts.append(f"track={track}")
    if ver:
        qs_parts.append(f"v={ver}")
    fetch_path = f"/api/ci/sentinels/{slug}/{mix_key}/audio" + (f"?{'&'.join(qs_parts)}" if qs_parts else "")
    return track, cache_rel, fetch_path


WEB_PREVIEW_DIR = ".web-previews"


def web_preview_rel(rel: str) -> str:
    """Canonical relative path for a video's hidden browser-playable `.web.mp4` preview."""
    clean = unquote(rel).lstrip("/")
    if not clean or clean.lower().endswith(".web.mp4"):
        return clean
    p = Path(clean)
    return (p.parent / WEB_PREVIEW_DIR / f"{p.stem}.web.mp4").as_posix()


def sibling_web_video(target: Path) -> Path | None:
    """Return an existing verified-style `.web.mp4` preview if present
    (hidden `.web-previews/<stem>.web.mp4` preferred, legacy visible sibling fallback)."""
    if target.name.lower().endswith(".web.mp4"):
        return target if target.is_file() and target.stat().st_size > 0 else None
    for cand in (
        target.parent / WEB_PREVIEW_DIR / f"{target.stem}.web.mp4",
        target.with_name(f"{target.stem}.web.mp4"),
    ):
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
    return None


def mp4_ftyp_major_brand(path: Path) -> str:
    """Read the actual ISOBMFF `ftyp` box major brand (bytes 8..12) directly from the file,
    immune to copied QuickTime metadata tags (`major_brand=qt  `) inside `moov`."""
    try:
        with path.open("rb") as f:
            hdr = f.read(12)
            if len(hdr) >= 12 and hdr[4:8] == b"ftyp":
                return hdr[8:12].decode("ascii", "ignore").strip().lower()
    except OSError:
        pass
    return ""


def mp4_has_faststart(path: Path) -> bool:
    """Return True iff the MP4/ISOBMFF file places its `moov` atom before `mdat`."""
    try:
        size_total = path.stat().st_size
        if size_total < 16:
            return False
        with path.open("rb") as f:
            pos = 0
            while pos + 8 <= size_total:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    return False
                box_size = int.from_bytes(hdr[:4], "big")
                box_type = hdr[4:8]
                if box_type == b"moov":
                    return True
                if box_type == b"mdat":
                    return False
                if box_size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        return False
                    box_size = int.from_bytes(ext, "big")
                elif box_size == 0:
                    return False
                if box_size < 8:
                    return False
                pos += box_size
    except OSError:
        return False
    return False


def probe_video_streams(path: Path) -> dict | None:
    """Run ffprobe on a video file and return parsed format + streams JSON, or None."""
    ffprobe = _find_tool("ffprobe")
    if not ffprobe or not path.is_file():
        return None
    try:
        p = subprocess.run(
            [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if p.returncode != 0:
            return None
        data = json.loads(p.stdout or "{}")
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _primary_av_streams(info: dict | None) -> tuple[dict | None, dict | None]:
    streams = (info or {}).get("streams") or []
    v = next(
        (s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")),
        None,
    )
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return v, a


def _is_hdr_video_stream(v: dict | None) -> bool:
    if not v:
        return False
    trc = str(v.get("color_transfer") or "").strip().lower()
    prim = str(v.get("color_primaries") or "").strip().lower()
    return trc in ("arib-std-b67", "smpte2084", "smpte-st-2084") or prim == "bt2020"


def _video_stream_web_safe(v: dict | None) -> bool:
    if not v or v.get("codec_name") != "h264" or v.get("pix_fmt") != "yuv420p":
        return False
    bits = v.get("bits_per_raw_sample")
    if bits not in (None, "", "8", 8):
        return False
    prof = str(v.get("profile") or "")
    if any(tok in prof for tok in ("10", "4:2:2", "4:4:4")):
        return False
    if _is_hdr_video_stream(v):
        return False
    return True


def _audio_stream_web_safe(a: dict | None) -> bool:
    if a is None:
        return True
    if a.get("codec_name") not in ("aac", "mp3"):
        return False
    try:
        ch = int(a.get("channels") or 2)
    except (TypeError, ValueError):
        ch = 2
    if ch > 2:
        return False
    sr_raw = a.get("sample_rate")
    if sr_raw not in (None, ""):
        try:
            if int(float(sr_raw)) > 48000:
                return False
        except (TypeError, ValueError):
            pass
    return True


def is_web_playable_mp4(path: Path) -> bool:
    """Return True iff `path` is a verified universally browser-playable MP4
    (MP4 container, H.264 8-bit SDR yuv420p video, optional stereo <=48kHz AAC/MP3 audio, +faststart)."""
    if not path.is_file() or path.suffix.lower() != ".mp4":
        return False
    try:
        st = path.stat()
        if st.st_size <= 0:
            return False
        cache_key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
    except OSError:
        return False
    with _WEB_PLAYABLE_CACHE_GUARD:
        cached = _WEB_PLAYABLE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    ok = False
    if mp4_has_faststart(path):
        info = probe_video_streams(path)
        if info:
            fmt = info.get("format") or {}
            fmt_names = {s.strip() for s in str(fmt.get("format_name") or "").split(",") if s.strip()}
            ftyp_brand = mp4_ftyp_major_brand(path)
            major = ftyp_brand or str((fmt.get("tags") or {}).get("major_brand") or "").strip().lower()
            v, a = _primary_av_streams(info)
            ok = ("mp4" in fmt_names) and (not major.startswith("qt")) and _video_stream_web_safe(v) and _audio_stream_web_safe(a)
    with _WEB_PLAYABLE_CACHE_GUARD:
        if len(_WEB_PLAYABLE_CACHE) > 512:
            _WEB_PLAYABLE_CACHE.clear()
        _WEB_PLAYABLE_CACHE[cache_key] = ok
    return ok


def _transcode_web_mp4(target: Path, out: Path, *, force_reencode_video: bool = False) -> bool:
    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg:
        return False
    info = probe_video_streams(target)
    v, a = _primary_av_streams(info)
    v_copy = (not force_reencode_video) and _video_stream_web_safe(v)
    a_copy = _audio_stream_web_safe(a) if a is not None else False
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.{threading.get_ident()}.tmp.mp4")
    v_map = f"0:{v['index']}" if (v and v.get("index") is not None) else "0:v:0"
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(target), "-map", v_map]
    if a is not None:
        a_map = f"0:{a['index']}" if a.get("index") is not None else "0:a:0?"
        cmd += ["-map", a_map]
    if v_copy:
        cmd += ["-c:v", "copy"]
    else:
        if _is_hdr_video_stream(v):
            if _ffmpeg_has_filter("zscale"):
                vf = "zscale=t=linear:npl=203,tonemap=hable:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=tv,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
            else:
                vf = "format=gbrpf32le,tonemap=hable:desat=0,colorspace=all=bt709:iall=bt2020:fast=1,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
        else:
            vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
        cmd += [
            "-vf", vf,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", "4.1",
            "-crf", "18", "-preset", "veryfast",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        ]
    if a is not None:
        cmd += ["-c:a", "copy"] if a_copy else ["-c:a", "aac", "-b:a", "320k", "-ac", "2", "-ar", "48000"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", "-f", "mp4", str(tmp)]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=300, check=False)
        if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            if _find_tool("ffprobe") is None or is_web_playable_mp4(tmp):
                os.replace(tmp, out)
                return True
            tmp.unlink(missing_ok=True)
            if v_copy and not force_reencode_video:
                return _transcode_web_mp4(target, out, force_reencode_video=True)
        elif v_copy and not force_reencode_video:
            tmp.unlink(missing_ok=True)
            return _transcode_web_mp4(target, out, force_reencode_video=True)
    except Exception:
        pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
    return False


def ensure_web_playable_mp4(target: Path, dest: Path | None = None) -> Path | None:
    """Ensure a universally browser-playable `.web.mp4` exists for `target`.
    Returns None when `target` is ALREADY a verified web-playable MP4 (no duplicate encode).
    Returns the preview Path when a sibling preview is created or reused."""
    if not target.is_file():
        return None
    if target.name.lower().endswith(".web.mp4"):
        return target if is_web_playable_mp4(target) else None
    if target.suffix.lower() == ".mp4" and is_web_playable_mp4(target):
        return None
    out = dest or (target.parent / WEB_PREVIEW_DIR / f"{target.stem}.web.mp4")
    try:
        if out.is_file() and out.stat().st_size > 0 and out.stat().st_mtime_ns >= target.stat().st_mtime_ns and is_web_playable_mp4(out):
            return out
    except OSError:
        pass
    if _transcode_web_mp4(target, out):
        return out
    return None


def web_video_path(target: Path) -> Path:
    """Return a browser-playable MP4 (H.264 yuv420p + AAC + faststart) for non-web video masters.
    Prefers an already-generated sibling `<stem>.web.mp4` (works with zero ffmpeg in slim containers),
    else stream-copies/transcodes into cache when ffmpeg is available."""
    if sib := sibling_web_video(target):
        return sib
    if target.suffix.lower() not in (".mov", ".mkv", ".m4v", ".mp4", ".webm"):
        return target
    if target.suffix.lower() == ".mp4" and is_web_playable_mp4(target):
        return target
    if not _find_tool("ffmpeg"):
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
        if _transcode_web_mp4(target, cached):
            return cached
    return target


def _sniff_audio_mime(target: Path) -> str:
    try:
        with target.open("rb") as f:
            hdr = f.read(16)
        if hdr.startswith(b"fLaC"):
            return "audio/flac"
        if len(hdr) >= 12 and hdr[:4] == b"RIFF" and hdr[8:12] == b"WAVE":
            return "audio/wav"
        if len(hdr) >= 12 and hdr[:4] == b"FORM" and hdr[8:12] in (b"AIFF", b"AIFC"):
            return "audio/aiff"
        if hdr.startswith(b"OggS"):
            return "audio/ogg"
        if hdr.startswith(b"ID3") or (len(hdr) >= 2 and hdr[0] == 0xFF and (hdr[1] & 0xE0) == 0xE0):
            return "audio/mpeg"
        if len(hdr) >= 8 and hdr[4:8] == b"ftyp":
            return "audio/mp4"
    except OSError:
        pass
    return "audio/flac"


def send_file(h: BaseHTTPRequestHandler, target: Path, headers: dict | None = None, *, head_only: bool = False) -> None:
    """A file, or the part of it a player asks for."""
    if parse_qs(urlsplit(getattr(h, "path", "")).query).get("web") == ["1"]:
        target = web_video_path(target)
    size = target.stat().st_size
    start, end, partial = 0, max(0, size - 1), False
    raw_range = (h.headers.get("Range") or "").strip()
    if raw_range:
        m = re.match(r"bytes=(\d*)-(\d*)", raw_range)
        if m and any(m.groups()):
            first, last = m.groups()
            if size == 0:
                h.send_response(416)
                h.send_header("Content-Range", "bytes */0")
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            start = int(first) if first else max(0, size - int(last))
            end = min(int(last) if first and last else size - 1, size - 1)
            if start >= size or start > end:
                h.send_response(416)
                h.send_header("Content-Range", f"bytes */{size}")
                h.send_header("Content-Length", "0")
                h.end_headers()
                return
            partial = True
    length = 0 if size == 0 else max(0, end - start + 1)
    suf = target.suffix.lower()
    ctype = (
        _sniff_audio_mime(target)
        if suf == ".audio"
        else (MEDIA_MIME_TYPES.get(suf) or mimetypes.guess_type(str(target))[0] or "application/octet-stream")
    )
    h.send_response(206 if partial else 200)
    for k, v in {"Content-Type": ctype, "Accept-Ranges": "bytes",
                 "Content-Length": str(length), **(headers or {})}.items():
        h.send_header(k, v)
    if partial:
        h.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    h.end_headers()
    if head_only or length == 0:
        return
    try:
        with target.open("rb") as f:
            f.seek(start)
            while length > 0 and (chunk := f.read(min(65536, length))):
                h.wfile.write(chunk)
                length -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass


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
        self.client_activity: dict = {}
        saved = folder / "board.json"
        if saved.exists():
            d = json.loads(saved.read_text())
            self.template, self.state, self.jobs = d["template"], d["state"], d["jobs"]
            self.posts = {p["id"]: p for p in d["posts"]}

    def save(self) -> None:
        tmp = self.folder / "board.json.new"
        tmp.write_text(json.dumps({"template": self.template, "state": self.state, "posts": list(self.posts.values()), "jobs": self.jobs}))
        tmp.replace(self.folder / "board.json")

    def record_activity(self, *, client_ip: str = "", path: str = "", interactive: bool = False) -> None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self.lock:
            cur = dict(self.client_activity)
            cur["last_seen_at"] = ts
            if interactive:
                cur["last_interactive_at"] = ts
            if client_ip:
                cur["client_ip"] = client_ip
            if path:
                cur["path"] = path
            cur["source"] = "front"
            self.client_activity = cur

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
            out = {"after": max((p["arrived"] for p in self.posts.values()), default=0), "template": zlib_name(self.template),
                   "missing": self.missing()}
            if self.client_activity:
                out["client_activity"] = dict(self.client_activity)
            return out

    def missing(self) -> list[str]:
        """Files of the last two days' posts that are not here yet, newest first (.web.mp4 previews before heavy masters)."""
        cut = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2 * 86400))
        previews, rest = [], []
        for p in sorted(self.posts.values(), key=lambda p: -p["arrived"]):
            if p["created_at"] < cut or p["status"] == "archived":
                continue
            for a in p.get("attachments", []):
                for f in a.get("files", []):
                    web_rel = f.get("web_rel") or ""
                    if web_rel and not (self.files / web_rel).exists():
                        previews.append(web_rel)
                    rel = f.get("rel") or ""
                    if not rel or (self.files / rel).exists():
                        continue
                    if rel.lower().endswith(".web.mp4"):
                        previews.append(rel)
                    else:
                        rest.append(rel)
        return (previews + rest)[:20]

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
        root = self.files.resolve()
        cleaned = unquote(rel).lstrip("/")
        if not cleaned:
            return None
        nfc = unicodedata.normalize("NFC", cleaned)
        cands = [cleaned]
        for form in (nfc, unicodedata.normalize("NFD", cleaned)):
            if form not in cands:
                cands.append(form)
        first_valid: Path | None = None
        for cand in cands:
            target = (self.files / cand).resolve()
            if not target.is_relative_to(root) or target == root:
                continue
            if target.exists():
                return target
            if first_valid is None and cand == nfc:
                first_valid = target
        if first_valid is not None:
            return first_valid
        target = (self.files / cleaned).resolve()
        return target if target.is_relative_to(root) and target != root else None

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

    def apply_attention_mutation(self, path: str, got: dict | None) -> None:
        """Keep front's cached attention list immediately consistent after dismiss/resolve/open
        so an immediate refresh() or reload never resurrects a dismissed/answered item."""
        if not got or not (200 <= int(got.get("code", 0)) < 300):
            return
        m = re.fullmatch(r"/api/attention/([A-Za-z0-9._-]+)/(dismiss|resolve)", path)
        if m:
            uid = m.group(1)
            body_obj = None
            try:
                body_obj = json.loads((got.get("body") or b"").decode("utf-8"))
            except Exception:
                body_obj = None
            with self.lock:
                cur = self.state.get("attention")
                if isinstance(cur, list):
                    nxt = [it for it in cur if not (isinstance(it, dict) and it.get("uid") == uid)]
                    if len(nxt) != len(cur):
                        self.state["attention"] = nxt
                        self.changes += 1
                rp = body_obj.get("reply_post") if isinstance(body_obj, dict) else None
                if isinstance(rp, dict) and rp.get("id") is not None:
                    self.posts[rp["id"]] = rp
                    self.changes += 1
                self.save()
            return
        if path == "/api/attention":
            try:
                body_obj = json.loads((got.get("body") or b"").decode("utf-8"))
            except Exception:
                return
            item = body_obj.get("item") if isinstance(body_obj, dict) else None
            if isinstance(item, dict) and item.get("uid") and item.get("status") == "open":
                with self.lock:
                    cur = list(self.state.get("attention") or [])
                    cur = [it for it in cur if not (isinstance(it, dict) and it.get("uid") == item["uid"])]
                    cur.insert(0, item)
                    self.state["attention"] = cur
                    self.changes += 1
                    self.save()

    def apply_orders_mutation(self, got: dict | None) -> None:
        """Keep front's cached orders list immediately consistent after reorder/migrate
        so an immediate refresh() or reload never snaps tasks back to the pre-reorder order."""
        if not got or not (200 <= int(got.get("code", 0)) < 300):
            return
        try:
            body_obj = json.loads((got.get("body") or b"").decode("utf-8"))
        except Exception:
            return
        orders = body_obj.get("orders") if isinstance(body_obj, dict) else None
        if isinstance(orders, list):
            with self.lock:
                self.state["orders"] = orders
                self.changes += 1
                self.save()

    def tidy(self) -> None:
        for f in self.files.rglob("*"):
            if f.is_file() and time.time() - f.stat().st_mtime > FILE_DAYS * 86400:
                f.unlink(missing_ok=True)


def zlib_name(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def handler(board: Board, key: str, review_webhook_secret: str | None = None):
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

        def client_ip(self) -> str:
            for hdr in ("CF-Connecting-IP", "X-Real-IP"):
                val = (self.headers.get(hdr) or "").strip()
                if val:
                    return val
            xff = (self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                return xff.split(",", 1)[0].strip()
            return str(self.client_address[0]) if self.client_address else ""

        def is_api_path(self) -> bool:
            p = urlsplit(getattr(self, "path", "") or "").path
            return p == "/api" or p.startswith("/api/") or p == "/sync" or p.startswith("/sync/")

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            if self.is_api_path():
                try:
                    phrase = HTTPStatus(code).phrase
                except ValueError:
                    phrase = f"HTTP {code}"
                self.close_connection = True
                self.reply(code, {"error": message or phrase})
                return
            super().send_error(code, message, explain)

        def refuse(self) -> None:
            self.close_connection = True  # what it was sending is left unread
            if self.is_api_path():
                self.reply(403, {"error": "Session expired — reload the board."})
                return
            self.reply(403, "<!doctype html><meta name=viewport content='width=device-width'>"
                            "<meta name='color-scheme' content='light dark'><title>Board</title>"
                            "<style>:root{color-scheme:light dark}html,body{background:#fff;color:#111}"
                            "@media(prefers-color-scheme:dark){html,body{background:#111;color:#f4f4f4}}</style>"
                            "<p>Open the board once from its usual address on this device, and it brings you here.</p>", "text/html; charset=utf-8")

        def do_HEAD(self):
            u = urlsplit(self.path)
            if u.path == "/healthz":
                return self.reply(200, b"", "text/plain")
            if not self.ben():
                return self.reply(403, b"", "text/plain")
            if (m := re.fullmatch(r"/api/ci/audio/([A-Za-z0-9._-]+)", u.path)):
                uid = m.group(1)
                if ".." in uid:
                    return self.reply(400, b"", "text/plain")
                target = board.inside(f"_ci_audio/{uid}.wav")
                if not target:
                    return self.reply(404, b"", "text/plain")
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"}, head_only=True)
                got = board.fetch_file(u.path, target, wait=90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"}, head_only=True)
                return self.reply(got["code"] if got else 504, b"", "text/plain")
            if (m := re.fullmatch(r"/api/ci/sentinels/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/audio", u.path)):
                parsed = ci_sentinel_cache_rel(m.group(1), m.group(2), u.query)
                if not parsed:
                    return self.reply(400, b"", "text/plain")
                _, cache_rel, fetch_path = parsed
                target = board.inside(cache_rel)
                if not target:
                    return self.reply(404, b"", "text/plain")
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=3600"}, head_only=True)
                got = board.fetch_file(fetch_path, target, wait=90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=3600"}, head_only=True)
                return self.reply(got["code"] if got else 504, b"", "text/plain")
            if (m := re.fullmatch(r"/api/attention/([A-Za-z0-9._-]+)/audio/([0-9]+)", u.path)):
                uid, idx_str = m.group(1), m.group(2)
                if ".." in uid:
                    return self.reply(400, b"", "text/plain")
                target = board.inside(f"_att_audio/{uid}__{idx_str}.audio")
                if not target:
                    return self.reply(404, b"", "text/plain")
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"}, head_only=True)
                got = board.fetch_file(u.path, target, wait=90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"}, head_only=True)
                return self.reply(got["code"] if got else 504, b"", "text/plain")
            if u.path.startswith("/files/"):
                raw_rel = u.path[len("/files/"):]
                is_web = parse_qs(u.query).get("web") == ["1"]
                target = board.inside(web_preview_rel(raw_rel)) if is_web else board.inside(raw_rel)
                if not target:
                    return self.reply(404, b"", "text/plain")
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"}, head_only=True)
                fetch_path = f"{u.path}?web=1" if is_web else u.path
                got = board.fetch_file(fetch_path, target, wait=120 if is_web else 90)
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
            q = parse_qs(u.query)
            is_interactive = u.path in ("/", "/index.html") or q.get("active") == ["1"] or self.headers.get("X-Board-Active") == "1"
            board.record_activity(client_ip=self.client_ip(), path=u.path, interactive=is_interactive)
            if u.path in ("/", "/index.html"):
                if not board.template:
                    return self.reply(503, "The board has not reached this server yet.", "text/plain")
                data = json.dumps(board.view(everything=False)).replace("</", "<\\/")
                return self.reply(200, board.template.replace("__BOARD_DATA__", data), "text/html; charset=utf-8")
            if u.path == "/api/version":
                return self.reply(200, {"v": board.version()})
            if u.path == "/api/state":
                return self.reply(200, board.view(changes_wanted(u.query)))
            if (m := re.fullmatch(r"/api/ci/audio/([A-Za-z0-9._-]+)", u.path)):
                uid = m.group(1)
                if ".." in uid:
                    return self.reply(400, {"error": "bad run_uid"})
                target = board.inside(f"_ci_audio/{uid}.wav")
                if not target:
                    return self.reply(404, {"error": "audio not found"})
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"})
                got = board.fetch_file(u.path, target, wait=90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"})
                return self.pass_on(got)
            if (m := re.fullmatch(r"/api/ci/sentinels/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/audio", u.path)):
                parsed = ci_sentinel_cache_rel(m.group(1), m.group(2), u.query)
                if not parsed:
                    return self.reply(400, {"error": "bad sentinel identifier"})
                _, cache_rel, fetch_path = parsed
                target = board.inside(cache_rel)
                if not target:
                    return self.reply(404, {"error": "audio not found"})
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=3600"})
                got = board.fetch_file(fetch_path, target, wait=90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=3600"})
                return self.pass_on(got)
            if (m := re.fullmatch(r"/api/attention/([A-Za-z0-9._-]+)/audio/([0-9]+)", u.path)):
                uid, idx_str = m.group(1), m.group(2)
                if ".." in uid:
                    return self.reply(400, {"error": "bad uid"})
                target = board.inside(f"_att_audio/{uid}__{idx_str}.audio")
                if not target:
                    return self.reply(404, {"error": "audio not found"})
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"})
                got = board.fetch_file(u.path, target, wait=90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"})
                return self.pass_on(got)
            if u.path in ("/api/attention", "/api/read", "/api/workers", "/api/active", "/api/usage", "/api/orders", "/api/simq", "/api/ci") or u.path.startswith(("/api/workers/", "/api/ci/")):
                return self.pass_on(board.ask("GET", self.path, wait=25))
            if u.path.startswith("/files/"):
                raw_rel = u.path[len("/files/"):]
                is_web = parse_qs(u.query).get("web") == ["1"]
                target = board.inside(web_preview_rel(raw_rel)) if is_web else board.inside(raw_rel)
                if not target:
                    return self.reply(404, "not found", "text/plain")
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"})
                fetch_path = f"{u.path}?web=1" if is_web else u.path
                got = board.fetch_file(fetch_path, target, wait=120 if is_web else 90)
                if target.is_file():
                    return send_file(self, target, {"Cache-Control": "private, max-age=86400"})
                return self.pass_on(got)
            if self.is_api_path():
                return self.reply(404, {"error": "not found"})
            self.reply(404, "not found", "text/plain")

        def pass_on(self, got: dict | None) -> None:
            if got:
                code = int(got["code"])
                body = got["body"]
                ctype = got.get("type") or ""
                if self.is_api_path() and code >= 400:
                    raw = body if isinstance(body, bytes) else str(body).encode("utf-8", "replace")
                    head = raw.lstrip()[:32].lower()
                    if "html" in ctype.lower() or head.startswith((b"<!doctype", b"<html")):
                        return self.reply(code, {"error": f"Upstream error ({code})."})
                return self.reply(code, body, ctype, got.get("headers") or None)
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
            if u.path == "/api/attention/events":
                secret = (review_webhook_secret if review_webhook_secret is not None else os.environ.get("REVIEW_WEBHOOK_SECRET", "")).strip()
                if not secret:
                    return self.reply(403, {"error": "attention webhook not configured"})
                data = self.body()
                sig = (self.headers.get("X-Continuo-Signature") or "").strip()
                expected = "sha256=" + hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()
                if not sig or not hmac.compare_digest(sig, expected):
                    return self.reply(403, {"error": "invalid signature"})
                got = board.ask("POST", "/api/attention/events", "application/json", data, wait=25)
                if not got:
                    return self.reply(202, {"ok": True, "queued": True})
                return self.pass_on(got)
            if u.path == "/api/review-reply":
                secret = (review_webhook_secret if review_webhook_secret is not None else os.environ.get("REVIEW_WEBHOOK_SECRET", "")).strip()
                if not secret:
                    return self.reply(403, {"error": "review webhook not configured"})
                data = self.body()
                sig = (self.headers.get("X-Continuo-Signature") or "").strip()
                expected = "sha256=" + hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()
                if not sig or not hmac.compare_digest(sig, expected):
                    return self.reply(403, {"error": "invalid signature"})
                try:
                    payload = json.loads(data.decode("utf-8"))
                except Exception:
                    return self.reply(400, {"error": "invalid json"})
                if not isinstance(payload, dict):
                    return self.reply(400, {"error": "invalid payload"})
                body_text = str(payload.get("body") or "").strip()
                choice_text = str(payload.get("choice") or "").strip()
                if choice_text and not body_text:
                    body_text = choice_text
                ctx = payload.get("reply_context")
                ctx = ctx if isinstance(ctx, dict) else {}
                raw_post_id = ctx.get("post_id")
                try:
                    post_id = int(raw_post_id) if not isinstance(raw_post_id, bool) and raw_post_id is not None else 0
                except (TypeError, ValueError):
                    post_id = 0
                is_mix_ci = (ctx.get("kind") == "mix_ci" or str(payload.get("source_id") or "").startswith("mix-ci:")) and post_id <= 0
                if not body_text or (post_id <= 0 and not is_mix_ci):
                    return self.reply(400, {"error": "body and reply_context (post_id or mix_ci) are required"})
                if post_id > 0:
                    post_payload = {
                        "reply": post_id,
                        "body": body_text,
                        "author": "ben",
                        "source": "continuo",
                    }
                else:
                    slug = str(ctx.get("project_slug") or str(payload.get("source_id") or "").removeprefix("mix-ci:"))
                    run_uid = str(ctx.get("run_uid") or "")
                    item_title = str(payload.get("item_title") or slug or "Mix CI")
                    meta_suffix = f" ({slug}" + (f" · {run_uid}" if run_uid else "") + ")" if slug else ""
                    post_payload = {
                        "board": str(ctx.get("channel") or "continuo-mix"),
                        "title": f"Mix CI feedback: {item_title}",
                        "tags": "mix-ci,feedback",
                        "body": f"{body_text}{meta_suffix}",
                        "author": "ben",
                        "source": "continuo",
                    }
                if payload.get("reply_id") is not None:
                    post_payload["external_reply_id"] = f"continuo:reply:{payload['reply_id']}"
                got = board.ask("POST", "/api/posts", "application/json", json.dumps(post_payload).encode("utf-8"), wait=25)
                if not got:
                    return self.reply(202, {"ok": True, "queued": True})
                return self.pass_on(got)
            if not self.ben() or not from_own_page(self) or not self.headers.get("Origin"):
                return self.refuse()
            board.record_activity(client_ip=self.client_ip(), path=u.path, interactive=True)
            try:
                data = self.body()
            except (ValueError, OSError, gzip.BadGzipFile):
                return self.reply(400, {"error": "invalid request body"})
            # Stay strictly under OFFER_AGAIN (60s) so a slow transcribe never double-dispatches.
            got = board.ask("POST", self.path, self.headers.get("Content-Type", ""), data, wait=55 if u.path == "/api/transcribe" else 25)
            if u.path == "/api/attention" or u.path.startswith("/api/attention/"):
                board.apply_attention_mutation(u.path, got)
            elif u.path == "/api/orders/reorder" or u.path.startswith("/api/orders/"):
                board.apply_orders_mutation(got)
            if not got and u.path == "/api/posts":
                return self.reply(202, {"queued": True})
            self.pass_on(got)

    return Handler


class _FrontServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def server_bind(self) -> None:
        # Skip HTTPServer's socket.getfqdn(host) reverse-DNS lookup, which can stall on macOS/offline hosts.
        import socketserver
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port


if __name__ == "__main__":
    folder = Path(os.environ.get("BOARD_DATA", "/data"))
    host = os.environ.get("HOST", "0.0.0.0")
    _FrontServer((host, int(os.environ.get("PORT", "8080"))), handler(Board(folder), os.environ["BOARD_FRONT_KEY"])).serve_forever()
