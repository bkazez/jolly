"""Sync pending chat audio shares AND Mix CI renders into continuo.fm's unified
evaluation playlist (`/:user/review`) with crisp structured listening questions
(zero description slop), and drain answers back onto originating board threads
or `#continuo-mix` for Mix CI feedback.
"""
from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
import re
import sqlite3
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from jolly_identity import USER

AUDIO_EXTS = {
    ".wav", ".flac", ".aif", ".aiff", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus",
}
SINGLE_UPLOAD_LIMIT = 8 * 1024 * 1024  # 8 MB; larger files use chunked upload parts
CHUNK_SIZE = 8 * 1024 * 1024
DEFAULT_CONTINUO_URL = "https://continuo.fm"
DEFAULT_WEBHOOK_URL = ""
DEFAULT_BOARD_DB = Path("~/.local/state/board/board.db").expanduser()

_webhook_cache: set[tuple[str, str, str]] = set()

_METRIC_NOISE_RE = re.compile(
    r"\b(?:-?\d+(?:\.\d+)?\s*(?:dBTP|dBFS|dB|LUFS|RMS|Hz|kHz|ms|phon|pct|%)|"
    r"Q\s*\d+(?:\.\d+)?|cno\s+\d+|match_to=\w+|prep\.[a-z0-9_]+|"
    r"Voc\d+|Pno\d+|match\d+|reverb\d+|compiled\s+declaratively|wet\s+share|"
    r"predelay|highshelf|low\s*shelf|auto-excluded|zero\s+continuo\.fm|"
    r"local\s+24-bit\s+WAV|bands\s+on\s+(?:Voc|AB|Org|Pno))\b",
    re.I,
)
_HASH_PAREN_RE = re.compile(r"\(\s*(?:commit\s+)?(?:[0-9a-f]{7,40}|cno\s+\d+[^)]*)\s*\)", re.I)
_TRAILING_HASH_RE = re.compile(r"(?:[\s._-]+(?:commit\s+)?[0-9a-f]{7,40})+$", re.I)
_TS_RE = re.compile(r"\b(\d{1,2}):([0-5]\d(?:\.\d)?)\b")


def _is_isolated_test_db() -> bool:
    """True when BOARD_DB points to an isolated/temp DB outside the real board state."""
    raw = (os.environ.get("BOARD_DB") or "").strip()
    if not raw:
        return False
    try:
        p = Path(raw).expanduser().resolve()
        return p != DEFAULT_BOARD_DB.resolve()
    except OSError:
        return True


def _parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        if not path.is_file():
            return out
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k:
                out[k] = v
    except OSError:
        pass
    return out


def load_config() -> dict[str, str]:
    # Never inherit production credentials from local config files when running against
    # a temp/test BOARD_DB unless the test explicitly sets BOARD_CONTINUO_URL.
    use_env_local = not _is_isolated_test_db() or bool(os.environ.get("BOARD_CONTINUO_URL"))
    env_local_path = Path(os.environ.get("BOARD_CONTINUO_ENV_FILE", "~/.config/jolly/continuo.env")).expanduser()
    env_local = _parse_env_file(env_local_path) if use_env_local else {}
    url = (
        os.environ.get("BOARD_CONTINUO_URL")
        or os.environ.get("CONTINUO_URL")
        or env_local.get("CONTINUO_URL")
        or DEFAULT_CONTINUO_URL
    ).strip().rstrip("/")
    token = (
        os.environ.get("BOARD_CONTINUO_TOKEN")
        or os.environ.get("CONTINUO_TOKEN")
        or env_local.get("CONTINUO_TOKEN")
        or ""
    ).strip()

    if "BOARD_REVIEW_WEBHOOK_URL" in os.environ:
        webhook_url = os.environ.get("BOARD_REVIEW_WEBHOOK_URL", "").strip()
    else:
        webhook_url = DEFAULT_WEBHOOK_URL

    webhook_secret = (
        os.environ.get("BOARD_REVIEW_WEBHOOK_SECRET")
        or os.environ.get("REVIEW_WEBHOOK_SECRET")
        or ""
    ).strip()
    secret_path = Path(os.environ.get("BOARD_REVIEW_WEBHOOK_SECRET_FILE", "~/.config/jolly/review-webhook-secret.txt")).expanduser()
    if not webhook_secret and use_env_local and secret_path.is_file():
        try:
            webhook_secret = secret_path.read_text(encoding="utf-8").strip()
        except OSError:
            webhook_secret = ""

    return {
        "url": url,
        "token": token,
        "webhook_url": webhook_url,
        "webhook_secret": webhook_secret,
    }


def is_enabled(cfg: dict[str, str] | None = None) -> bool:
    if os.environ.get("BOARD_NO_CONTINUO") == "1":
        return False
    c = cfg if cfg is not None else load_config()
    return bool(c.get("url") and c.get("token"))


def should_sync_share(to_val: str | None, tags_raw: str | None) -> bool:
    recipients = {x.strip().lower() for x in (to_val or "").split(",") if x.strip()}
    if USER not in recipients:
        return False
    tags = {x.strip().lower() for x in (tags_raw or "").split(",") if x.strip()}
    if tags & {"fyi", "no-reply", "withdrawn"}:
        return False
    return True


def _humanize_slug(raw: str) -> str:
    s = Path(raw).name
    s = re.sub(r"^\d{4}-\d{2}-\d{2}[-_]+", "", s)
    s = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", s)
    s = re.sub(r"^\d{1,3}[-_.\s]+", "", s)
    s = _HASH_PAREN_RE.sub("", s)
    s = _TRAILING_HASH_RE.sub("", s)
    s = re.sub(r"[-_]+", " ", s).strip()
    s = re.sub(r"\s{2,}", " ", s)
    if not s:
        return ""
    if s == s.lower():
        s = s[0].upper() + s[1:]
    return s


def clean_plain_title(raw_title: str) -> str:
    """Clean technical/internal noise (extensions, commit SHAs, DSP flags) out of an item title."""
    s = str(raw_title or "").strip()
    if not s:
        return ""
    # Strip trailing audio extension
    s = re.sub(r"\.(?:wav|flac|aif|aiff|mp3|m4a|aac|ogg|opus)$", "", s, flags=re.I).strip()
    # Strip leading track numbers
    s = re.sub(r"^\d{1,3}[-_.\s]+", "", s).strip()
    # Strip parenthetical commit/telemetry dumps like (+2.84 phon, 3c027a1) or (10pct Hall, Voc 80ms pd)
    def _clean_paren(m: re.Match) -> str:
        inner = m.group(1).strip()
        if re.fullmatch(r"(?:commit\s+)?[0-9a-f]{7,40}", inner, re.I):
            return ""
        if _METRIC_NOISE_RE.search(inner):
            return ""
        return f"({inner})"
    s = re.sub(r"\(([^)]*)\)", _clean_paren, s)
    # Strip trailing/inline shorthand parameter clumps like `- match60 Voc45-Pno35 8pct`
    s = re.sub(r"\s*[-—–]\s*(?:match\d+|Voc\d+|Pno\d+|reverb\d+|cno\s+\d+).*$", "", s, flags=re.I)
    s = re.sub(r"\b(?:reverb\d+|match\d+|Voc\d+|Pno\d+|\d+pct)\b", "", s, flags=re.I)
    s = _TRAILING_HASH_RE.sub("", s)
    if " " not in s and ("-" in s or "_" in s):
        s = _humanize_slug(s)
    else:
        s = re.sub(r"[_]+", " ", s)
        s = re.sub(r"\s+-\s*$", "", s)
        s = re.sub(r"\s{2,}", " ", s).strip(" -—–·,:;")
    if s and s == s.lower():
        s = s[0].upper() + s[1:]
    # Normalize take numbers like `t6` -> `T6` and common audio abbreviations like `hf` -> `HF`
    s = re.sub(r"\bt(\d+)\b", lambda m: f"T{m.group(1)}", s)
    s = re.sub(r"\bhf\b", "HF", s, flags=re.I)
    return s


def extract_cues(text: str) -> list[dict]:
    """Extract structured {t, label} listening cue timestamps from plain text."""
    if not text:
        return []
    cues: list[dict] = []
    seen_tenths: set[int] = set()
    # Skip bare clip-span prefixes like `0:00-0:30` / `0:00–0:30` that describe the whole clip.
    cleaned_text = re.sub(r"\b0:00\s*[-–—]\s*\d{1,2}:[0-5]\d\b", "", str(text))
    for raw_line in cleaned_text.splitlines():
        line = raw_line.strip()
        for m in _TS_RE.finditer(line):
            mins = int(m.group(1))
            secs = float(m.group(2))
            t = round(mins * 60.0 + secs, 1)
            key = int(round(t * 10))
            if key in seen_tenths:
                continue
            seen_tenths.add(key)
            # Optional short label if the line names a cue right after the timestamp
            after = line[m.end():].strip(" -—–·:,;.()")
            after = re.sub(r"[`*_]+", "", after).strip()
            label = ""
            if after and not _METRIC_NOISE_RE.search(after[:40]) and not _TS_RE.match(after):
                words = after.split()[:5]
                cand = " ".join(words).rstrip(".,;:?()")
                if 3 <= len(cand) <= 44 and not cand.startswith(("http", "@", "#")):
                    label = cand
            cues.append({"t": t, "label": label})
            if len(cues) >= 8:
                break
        if len(cues) >= 8:
            break
    cues.sort(key=lambda c: c["t"])
    return cues


def clean_client_note(body: str) -> str:
    """Turn an internal board note into a short, plain-English listening question
    (zero @mentions, commit SHAs, internal board refs, paths, or DSP telemetry dumps).
    """
    if not body:
        return ""
    cleaned_lines: list[str] = []
    for raw_line in str(body).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^(?:```|board\s+|cno\s+|simq\s+|git\s+|Order\s+#\d+)", line, re.I):
            continue
        # Drop markdown section headings like "**What fixed the timeout...**"
        if re.match(r"^(?:#{1,4}\s+|\*\*(?:What\s+fixed|What\s+changed|Root\s+cause|How\s+it\s+works|Verification|Tests?)\b)", line, re.I):
            continue
        # Strip `By hand:` technical suffix lines
        if re.match(r"^By hand:\s*(?:Compiled|Rendered|Generated|cno\b)", line, re.I):
            continue
        line = re.sub(r"^By hand:\s*", "", line, flags=re.I)
        # Strip leading bullet / file-index / clip-span markers like `•`, `-`, `01/02 `, `0:00-0:30 `
        line = re.sub(r"^(?:[•*\-]\s+|\d{2}(?:/\d{2})?\s+)+", "", line).strip()
        line = re.sub(r"^0:00\s*[-–—]\s*\d{1,2}:[0-5]\d\s*[-–—:]?\s*", "", line).strip()
        # Strip @mentions, URLs, paths, internal refs, commits, markdown formatting
        line = re.sub(r"(?:^|\s)@[A-Za-z0-9._/-]+", " ", line)
        line = re.sub(r"https?://\S+", "", line)
        line = re.sub(r"(?:/Users/|~/|From Agents/)\S+", "", line)
        line = re.sub(r"\(\s*(?:order\s+|post\s+|re\s+)?#\d+(?:\s*,\s*#\d+)*\s*\)", "", line, flags=re.I)
        line = re.sub(r"\b(?:order|post|issue|thread)\s+#\d+\b", "", line, flags=re.I)
        line = re.sub(r"(?<![A-Za-z0-9])#\d+\b", "", line)
        line = re.sub(r"\bcommit\s+[0-9a-f]{7,40}\b", "", line, flags=re.I)
        line = re.sub(r"`[^`]{1,80}`", lambda m: "" if (_METRIC_NOISE_RE.search(m.group(0)) or re.fullmatch(r"`[0-9a-f]{7,40}`", m.group(0), re.I)) else m.group(0).strip("`"), line)
        line = line.replace("`", "").replace("**", "")
        # Drop parenthetical telemetry dumps
        line = re.sub(r"\(([^)]*)\)", lambda m: "" if (_METRIC_NOISE_RE.search(m.group(1)) or re.search(r"\b[0-9a-f]{7,40}\b", m.group(1), re.I)) else f"({m.group(1)})", line)
        line = re.sub(r"\(\s*[,;/\s]*\)", "", line)
        line = re.sub(r"\s+([.,;:?!])", r"\1", line)
        line = re.sub(r"\s{2,}", " ", line).strip(" -—–·,;:")
        if len(line) < 12:
            continue
        # Drop lines that are internal DSP/telemetry dumps rather than plain-English listening questions
        if "?" not in line and _METRIC_NOISE_RE.search(line):
            continue
        cleaned_lines.append(line)

    if not cleaned_lines:
        return ""

    # Prefer explicit questions or listening cues first.
    all_sentences: list[str] = []
    for ln in cleaned_lines:
        for sent in re.split(r"(?<=[.!?])\s+", ln):
            s = sent.strip()
            if len(s) >= 12 and not re.match(r"^(?:What\s+fixed|What\s+changed|Root\s+cause)\b", s, re.I):
                all_sentences.append(s)

    questions = [s for s in all_sentences if "?" in s]
    cues = [s for s in all_sentences if s not in questions and re.search(r"\b(listen|compare|check|hear|which|prefer|sound|feel|balance|room|voice)\b", s, re.I)]
    picked = (questions[:2] if questions else (cues[:2] if cues else all_sentences[:1]))
    joined = " ".join(picked).strip()
    if len(joined) > 260:
        cut = joined[:260].rsplit(" ", 1)[0].rstrip(".,;:")
        joined = cut + "…"
    return joined


def extract_review_prompt(raw_title: str, raw_body: str, track_names: list[str]) -> dict:
    """Turn a raw board share into a clean structured Review prompt (title, question,
    cues, choices, details) with zero description slop."""
    title = clean_plain_title(raw_title) or (clean_plain_title(track_names[0]) if track_names else "Audio review")
    question = clean_client_note(raw_body)
    norm_q = re.sub(r"[^a-z0-9]+", "", question.lower())
    norm_t = re.sub(r"[^a-z0-9]+", "", title.lower())
    # If cleaning left only a bare title echo (no actual listening prompt), use a clear fallback question.
    if not question or (norm_q and (norm_q == norm_t or (norm_t in norm_q and len(norm_q) - len(norm_t) < 12))):
        if len(track_names) >= 2:
            question = "Compare these versions and let me know which one works best."
        else:
            question = "Listen to this mix and let me know how it sounds to you."
    cues = extract_cues(raw_body)
    choices: list[str] = []
    if len(track_names) == 2:
        t1 = clean_plain_title(track_names[0]) or "Version 1"
        t2 = clean_plain_title(track_names[1]) or "Version 2"
        if t1.lower() != t2.lower() and len(t1) <= 36 and len(t2) <= 36:
            choices = [t1, t2]
        else:
            choices = ["Version 1", "Version 2"]
    elif len(track_names) == 1:
        choices = ["Sounds good"]
    return {
        "title": title,
        "question": question,
        "cues": cues,
        "choices": choices,
    }


def _track_display_and_order(filename: str, fallback_order: int) -> tuple[str, int]:
    stem = Path(filename).stem
    order = fallback_order
    m = re.match(r"^(\d{1,3})[-_.\s]+(.+)$", stem)
    if m:
        order = int(m.group(1))
        stem = m.group(2).strip()
    clean = clean_plain_title(stem) or stem.strip()
    return (clean or Path(filename).stem), order


def _derive_item_title(conn: sqlite3.Connection, post: sqlite3.Row, attachments: list[dict]) -> str:
    raw_title = (post["title"] or "").strip()
    if raw_title:
        cleaned = clean_plain_title(raw_title)
        if cleaned:
            return cleaned
    tid = post["thread_id"]
    if tid and tid != post["id"]:
        root = conn.execute("SELECT title FROM posts WHERE id = ?", (tid,)).fetchone()
        if root and (root["title"] or "").strip():
            cleaned = clean_plain_title(root["title"])
            if cleaned:
                return cleaned
    for att in attachments:
        lbl = (att.get("label") or att.get("rel_path") or "").strip()
        if lbl:
            h = _humanize_slug(lbl)
            if h:
                return h
    note = clean_client_note(post["body"] or "")
    if note:
        first = note.splitlines()[0].strip()
        return first[:80] + ("…" if len(first) > 80 else "")
    return f"Audio share #{post['id']}"


def _http_json(
    method: str,
    url: str,
    *,
    token: str,
    payload: dict | bytes | None = None,
    content_type: str | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict | str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "board-continuo-review/2",
    }
    data: bytes | None = None
    if isinstance(payload, bytes):
        data = payload
        headers["Content-Type"] = content_type or "application/octet-stream"
    elif payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = content_type or "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {"error": f"HTTP {e.code}"}
        except json.JSONDecodeError:
            parsed = {"error": raw or f"HTTP {e.code}"}
        return e.code, parsed


def ensure_webhook(cfg: dict[str, str], *, timeout: float = 15.0) -> dict:
    webhook_url = (cfg.get("webhook_url") or "").strip()
    if not webhook_url:
        return {"ok": True, "skipped": "no_webhook_url"}
    secret = (cfg.get("webhook_secret") or "").strip()
    cache_key = (
        cfg["url"],
        webhook_url,
        hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12] if secret else "",
    )
    if cache_key in _webhook_cache:
        return {"ok": True, "cached": True}
    body: dict[str, str] = {"url": webhook_url}
    if secret:
        body["secret"] = secret
    status, resp = _http_json(
        "PUT",
        f"{cfg['url']}/api/v1/review/webhook",
        token=cfg["token"],
        payload=body,
        timeout=timeout,
    )
    if 200 <= status < 300:
        _webhook_cache.add(cache_key)
        return {"ok": True, "status": status, "response": resp}
    return {"ok": False, "status": status, "error": resp}


def _collect_audio_files(attachments: list[dict], share_root_dir: Path) -> tuple[list[tuple[str, Path]], list[str]]:
    found: list[tuple[str, Path]] = []
    missing: list[str] = []
    seen_names: set[str] = set()
    for att in attachments:
        files = att.get("files") or []
        abs_p = Path(att["abs_path"]) if att.get("abs_path") else None
        if files:
            for entry in files:
                name = str(entry.get("name") or "").strip()
                if not name:
                    continue
                ext = Path(name).suffix.lower()
                if entry.get("kind") != "audio" and ext not in AUDIO_EXTS:
                    continue
                rel = str(entry.get("rel") or "").strip()
                candidates = []
                if rel:
                    candidates.append(share_root_dir / rel)
                if abs_p:
                    if att.get("kind") == "dir":
                        sub = str(entry.get("sub") or "").strip()
                        candidates.append((abs_p / sub / name) if sub else (abs_p / name))
                    else:
                        candidates.append(abs_p)
                resolved = next((p for p in candidates if p.is_file()), None)
                if not resolved:
                    missing.append(rel or name)
                    continue
                if name in seen_names:
                    continue
                seen_names.add(name)
                found.append((name, resolved))
        elif abs_p and abs_p.is_file() and abs_p.suffix.lower() in AUDIO_EXTS:
            if abs_p.name not in seen_names:
                seen_names.add(abs_p.name)
                found.append((abs_p.name, abs_p))
    return found, missing


def _extract_ab_meta(attachments: list[dict]) -> dict:
    """Read blind/A-B metadata (slots, reveal key, loudness match) from attachment files."""
    blind = False
    ab = False
    blind_key: dict[str, str] = {}
    slot_by_name: dict[str, str] = {}
    lufs_diff_lu: float | None = None
    gain_matched = False
    for att in attachments:
        for entry in att.get("files") or []:
            name = str(entry.get("name") or "").strip()
            ext = Path(name).suffix.lower()
            if entry.get("kind") != "audio" and ext not in AUDIO_EXTS:
                continue
            if entry.get("blind"):
                blind = True
                ab = True
            if entry.get("ab"):
                ab = True
            slot = str(entry.get("ab_slot") or "").strip().upper()
            if slot in ("A", "B"):
                slot_by_name[name] = slot
                if entry.get("blind"):
                    reveal = str(entry.get("blind_label") or entry.get("blind_filename") or "").strip()
                    if reveal:
                        blind_key[slot] = reveal
            if entry.get("gain_matched"):
                gain_matched = True
            if lufs_diff_lu is None and entry.get("lufs_diff_lu") is not None:
                try:
                    lufs_diff_lu = float(entry["lufs_diff_lu"])
                except (TypeError, ValueError):
                    pass
    # Two audio files are NOT an A/B test by themselves (#7842): only an explicit --ab/--blind flag on the files says so.
    return {
        "blind": blind,
        "ab": ab,
        "blind_key": blind_key,
        "slot_by_name": slot_by_name,
        "gain_matched": gain_matched,
        "lufs_diff_lu": lufs_diff_lu,
    }


def _upload_track(
    cfg: dict[str, str],
    item_id: int,
    filename: str,
    file_path: Path,
    *,
    display_name: str,
    sort_order: int,
    timeout: float = 120.0,
) -> tuple[bool, dict | str]:
    encoded = urllib.parse.quote(filename, safe="")
    size = file_path.stat().st_size
    if size <= SINGLE_UPLOAD_LIMIT:
        qs = urllib.parse.urlencode({"display_name": display_name, "sort_order": str(sort_order)})
        url = f"{cfg['url']}/api/v1/review/items/{item_id}/files/{encoded}?{qs}"
        status, resp = _http_json(
            "PUT",
            url,
            token=cfg["token"],
            payload=file_path.read_bytes(),
            content_type="application/octet-stream",
            timeout=timeout,
        )
        return (200 <= status < 300), resp

    part_idx = 0
    with file_path.open("rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            part_url = f"{cfg['url']}/api/v1/review/items/{item_id}/files/{encoded}/parts/{part_idx}"
            st, resp = _http_json(
                "PUT",
                part_url,
                token=cfg["token"],
                payload=chunk,
                content_type="application/octet-stream",
                timeout=timeout,
            )
            if not (200 <= st < 300):
                return False, resp
            part_idx += 1

    complete_url = f"{cfg['url']}/api/v1/review/items/{item_id}/files/{encoded}/complete"
    st, resp = _http_json(
        "POST",
        complete_url,
        token=cfg["token"],
        payload={
            "parts": part_idx,
            "size": size,
            "display_name": display_name,
            "sort_order": sort_order,
        },
        timeout=timeout,
    )
    return (200 <= st < 300), resp


def _delete_remote_track(cfg: dict[str, str], item_id: int, filename: str, *, timeout: float = 20.0) -> bool:
    encoded = urllib.parse.quote(filename, safe="")
    st, _ = _http_json(
        "DELETE",
        f"{cfg['url']}/api/v1/review/items/{item_id}/files/{encoded}",
        token=cfg["token"],
        timeout=timeout,
    )
    return 200 <= st < 300


def sync_share_post(
    conn: sqlite3.Connection,
    post_id: int,
    *,
    cfg: dict[str, str] | None = None,
    share_root_dir: Path | None = None,
    timeout: float = 60.0,
    force_upload: bool = False,
) -> dict:
    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled"}
    post = conn.execute("SELECT * FROM posts WHERE id = ?", (int(post_id),)).fetchone()
    if not post:
        return {"ok": False, "error": f"post #{post_id} not found"}

    att_rows = conn.execute("SELECT * FROM attachments WHERE post_id = ? ORDER BY id ASC", (int(post_id),)).fetchall()
    attachments = []
    for r in att_rows:
        d = dict(r)
        try:
            d["files"] = json.loads(d.get("files_json") or "[]")
        except Exception:
            d["files"] = []
        attachments.append(d)

    root_dir = share_root_dir or Path(os.environ.get("BOARD_SHARE_DIR") or "~/.local/state/board/shared").expanduser()
    audio_files, missing_files = _collect_audio_files(attachments, root_dir)
    if not audio_files:
        return {"ok": True, "skipped": "no_audio", "post_id": int(post_id), "missing_files": missing_files}

    ensure_webhook(c, timeout=min(timeout, 15.0))

    raw_title = _derive_item_title(conn, post, attachments)
    raw_body = (post["body"] or "").strip()
    ab_meta = _extract_ab_meta(attachments)
    is_blind = bool(ab_meta["blind"])
    is_ab = bool(ab_meta["ab"])
    if is_blind:
        track_names = [
            ab_meta["slot_by_name"].get(fname) or ("A" if idx == 1 else "B")
            for idx, (fname, _) in enumerate(audio_files, start=1)
        ]
        prompt = extract_review_prompt(raw_title, raw_body, track_names)
        if not clean_client_note(raw_body):
            prompt["question"] = "Which sounds better?"
        prompt["choices"] = ["Prefer A", "Prefer B", "Same"]
    else:
        track_names = [_track_display_and_order(fname, idx)[0] for idx, (fname, _) in enumerate(audio_files, start=1)]
        prompt = extract_review_prompt(raw_title, raw_body, track_names)

    reply_context: dict = {
        "kind": "chat",
        "post_id": int(post["id"]),
        "thread_id": int(post["thread_id"] or post["id"]),
        "channel": post["channel"],
        "author": post["author"],
        "session_id": post["session_id"] or "",
    }
    if is_ab:
        reply_context["ab"] = True
    if is_blind:
        reply_context["blind"] = True
        if ab_meta["blind_key"]:
            reply_context["blind_key"] = ab_meta["blind_key"]
    if ab_meta["gain_matched"]:
        reply_context["gain_matched"] = True
        if ab_meta["lufs_diff_lu"] is not None:
            reply_context["lufs_diff_lu"] = ab_meta["lufs_diff_lu"]

    upsert_body: dict = {
        "source_id": f"board:post:{post['id']}",
        "source_kind": "chat",
        "title": prompt["title"],
        "question": prompt["question"],
        "cues": prompt["cues"],
        "choices": prompt["choices"],
        "note": prompt["question"],
        "client_note": prompt["question"],
        "source_label": f"#{post['channel']} · #{post['id']}",
        "reply_context": reply_context,
        "status": "pending",
    }
    if is_ab:
        upsert_body["ab"] = True
    if is_blind:
        upsert_body["blind"] = True
    if ab_meta["gain_matched"]:
        upsert_body["gain_matched"] = True
        if ab_meta["lufs_diff_lu"] is not None:
            upsert_body["lufs_diff_lu"] = ab_meta["lufs_diff_lu"]
    status, resp = _http_json(
        "POST",
        f"{c['url']}/api/v1/review/items",
        token=c["token"],
        payload=upsert_body,
        timeout=timeout,
    )
    if not (200 <= status < 300) or not isinstance(resp, dict) or "item" not in resp:
        return {"ok": False, "post_id": int(post_id), "status": status, "error": resp}

    item = resp["item"]
    item_id = int(item["id"])
    existing_stems = {
        Path(str(t.get("filename") or "")).stem.lower()
        for t in (item.get("tracks") or [])
        if t.get("filename") and (t.get("size") or 0) > 0
    }

    uploaded: list[str] = []
    skipped_tracks: list[str] = []
    errors: list[dict] = []
    tracks_out = list(item.get("tracks") or [])

    for idx, (fname, fpath) in enumerate(audio_files, start=1):
        stem_key = Path(fname).stem.lower()
        if not force_upload and stem_key in existing_stems:
            skipped_tracks.append(fname)
            continue
        if is_blind:
            slot = ab_meta["slot_by_name"].get(fname) or ("A" if idx == 1 else "B")
            disp, sort_order = slot, (1 if slot == "A" else 2)
        else:
            disp, sort_order = _track_display_and_order(fname, idx)
        ok, up_resp = _upload_track(
            c, item_id, fname, fpath,
            display_name=disp, sort_order=sort_order, timeout=max(timeout, 120.0),
        )
        if ok and isinstance(up_resp, dict) and "track" in up_resp:
            uploaded.append(fname)
            tracks_out.append(up_resp["track"])
        else:
            errors.append({"file": fname, "error": up_resp})

    return {
        "ok": len(errors) == 0,
        "post_id": int(post_id),
        "item_id": item_id,
        "title": prompt["title"],
        "question": prompt["question"],
        "review_url": resp.get("review_url") or "",
        "uploaded": uploaded,
        "skipped_tracks": skipped_tracks,
        "missing_files": missing_files,
        "errors": errors,
        "tracks": tracks_out,
    }


def _fmt_mmss(sec: float) -> str:
    total = max(0, int(round(sec)))
    return f"{total // 60}:{total % 60:02d}"


def _clean_region_name(region: str) -> str:
    s = str(region or "").strip()
    s = re.sub(r"\*+$", "", s).strip()
    s = re.sub(r"\s{2,}", " ", s)
    return s


def _plain_ci_issue(assertions: list[dict], summary: str) -> str:
    failed = [a for a in assertions if not a.get("ok")]
    names = []
    mapping = {
        "verify_balance_miss": "voice/instrument balance",
        "phase_inversion": "phase alignment",
        "true_peak": "peak headroom",
        "lufs": "loudness level",
        "mono_fold": "mono compatibility",
        "stereo_image": "stereo image",
        "room_resonance": "room resonance",
        "joins": "edit joins",
    }
    for a in failed[:2]:
        aid = str(a.get("assertion_id") or a.get("id") or "").lower()
        names.append(mapping.get(aid, aid.replace("_", " ")))
    if names:
        return " and ".join(names)
    if summary and "fail" in summary.lower():
        return "an automated mix check"
    return "a mix check"


def _build_mix_ci_prompt(
    proj: dict,
    run: dict,
    assertions: list[dict],
    *,
    has_ab_pair: bool,
) -> dict:
    name = str(proj.get("name") or proj.get("slug") or "Mix").strip()
    stage = str(run.get("stage") or proj.get("stage") or "a").lower()
    region = _clean_region_name(proj.get("stage_a_region") or proj.get("stage_b_region") or "")
    from_s = proj.get("stage_a_from_s")
    to_s = proj.get("stage_a_to_s")
    span = ""
    if stage == "a" and from_s is not None and to_s is not None:
        span = f"{_fmt_mmss(float(from_s))}–{_fmt_mmss(float(to_s))}"
    excerpt = region if region else name
    if span:
        excerpt_desc = f"{excerpt} ({span})"
    else:
        excerpt_desc = excerpt

    run_status = str(run.get("status") or "").lower()
    if has_ab_pair:
        question = f"Compare the previous and latest {excerpt_desc} mixes — does the new mix sound better?"
        choices = ["Latest mix", "Previous mix"]
    elif run_status == "pass":
        question = f"Automated checks passed on {excerpt_desc}. Does the balance, tone, and room sound right to you?"
        choices = ["Sounds good"]
    else:
        issue = _plain_ci_issue(assertions, str(run.get("summary") or ""))
        question = f"Listen to {excerpt_desc} — automated checks flagged {issue}. How does it sound to your ears?"
        choices = ["Sounds fine"]

    cues: list[dict] = []
    seen: set[int] = set()
    base_from = float(from_s) if (stage == "a" and from_s is not None) else 0.0
    max_clip_dur = (
        max(1.0, float(to_s) - float(from_s))
        if (stage == "a" and from_s is not None and to_s is not None)
        else 600.0
    )
    for a in assertions:
        if a.get("ok") or a.get("at_s") is None:
            continue
        try:
            raw_at = float(a["at_s"])
        except (TypeError, ValueError):
            continue
        rel_t = raw_at - base_from
        # Only surface cue timestamps that actually land inside the rendered clip
        # (ignoring absolute multi-hour session timeline offsets).
        if rel_t < 0.0 or rel_t > max_clip_dur:
            continue
        k = int(round(rel_t * 10))
        if k in seen:
            continue
        seen.add(k)
        lbl = str(a.get("assertion_id") or "").replace("_", " ").strip()[:40]
        cues.append({"t": round(rel_t, 1), "label": lbl})
        if len(cues) >= 4:
            break

    return {
        "title": name,
        "question": question,
        "cues": cues,
        "choices": choices,
        "source_label": f"Mix CI · Stage {stage.upper()}",
        "region": region,
    }


def _select_ci_project_audio(
    conn: sqlite3.Connection,
    proj: dict,
    *,
    resolve_audio_fn,
) -> tuple[dict | None, Path | None, dict | None, Path | None]:
    """Return (primary_run, primary_wav, previous_run, previous_wav) for a Mix CI project."""
    slug = proj["slug"]
    last_uid = (proj.get("last_run_uid") or "").strip()
    base_uid = (proj.get("baseline_run_uid") or "").strip()

    runs = conn.execute(
        "SELECT * FROM ci_runs WHERE project_slug = ? ORDER BY COALESCE(NULLIF(finished_at,''), started_at) DESC LIMIT 20",
        (slug,),
    ).fetchall()
    runs_by_uid = {r["uid"]: dict(r) for r in runs}
    for extra in (last_uid, base_uid):
        if extra and extra not in runs_by_uid:
            row = conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (extra,)).fetchone()
            if row:
                runs_by_uid[extra] = dict(row)

    primary_run = None
    primary_wav = None
    candidates = []
    for uid in (last_uid, base_uid):
        if uid and uid not in candidates:
            candidates.append(uid)
    for r in runs:
        if r["uid"] not in candidates:
            candidates.append(r["uid"])

    for uid in candidates:
        r_obj = runs_by_uid.get(uid)
        if not r_obj or r_obj.get("status") not in ("pass", "fail"):
            continue
        # Only passing Mix CI builds enter Ben's evaluation queue (#7626):
        # if the latest completed run failed, do not bother him with it or fall back to an older run.
        if r_obj.get("status") != "pass":
            return None, None, None, None
        wav = resolve_audio_fn(conn, uid)
        if wav and wav.is_file() and wav.stat().st_size > 0:
            primary_run = r_obj
            primary_wav = wav
            break

    if not primary_run or not primary_wav:
        return None, None, None, None

    # Optional before/after comparison pair when a distinct prior passing baseline exists
    prev_run = None
    prev_wav = None
    if base_uid and base_uid != primary_run["uid"] and primary_run.get("diff_notable"):
        cand_run = runs_by_uid.get(base_uid)
        if cand_run and cand_run.get("status") == "pass":
            cand_wav = resolve_audio_fn(conn, base_uid)
            if cand_wav and cand_wav.is_file() and cand_wav.stat().st_size > 0:
                prev_run = cand_run
                prev_wav = cand_wav

    return primary_run, primary_wav, prev_run, prev_wav


def sync_mix_ci_project(
    conn: sqlite3.Connection,
    slug: str,
    *,
    cfg: dict[str, str] | None = None,
    resolve_audio_fn=None,
    existing_remote: dict | None = None,
    timeout: float = 90.0,
    force_upload: bool = False,
) -> dict:
    """Upsert ONE clean, deduped review item for a Mix CI project (`mix-ci:<slug>`)."""
    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled", "slug": slug}

    row = conn.execute("SELECT * FROM ci_projects WHERE slug = ?", (slug,)).fetchone()
    if not row:
        return {"ok": False, "error": f"unknown CI project {slug}", "slug": slug}
    proj = dict(row)
    if proj.get("status") != "active":
        return {"ok": True, "skipped": f"status:{proj.get('status')}", "slug": slug}

    if resolve_audio_fn is None:
        def _local_resolve(_conn, uid: str) -> Path | None:
            cand = Path("~/.cache/board-mix-ci/renders").expanduser() / f"{uid}.wav"
            return cand if cand.is_file() else None
        resolve_audio_fn = _local_resolve

    primary_run, primary_wav, prev_run, prev_wav = _select_ci_project_audio(
        conn, proj, resolve_audio_fn=resolve_audio_fn,
    )
    if not primary_run or not primary_wav:
        # Clear any previously synced failing Mix CI item from Ben's pending queue (#7626).
        if existing_remote and existing_remote.get("status") == "pending" and existing_remote.get("id"):
            _http_json(
                "PATCH",
                f"{c['url']}/api/v1/review/items/{existing_remote['id']}",
                token=c["token"],
                payload={"status": "done"},
                timeout=min(timeout, 20.0),
            )
        return {"ok": True, "skipped": "no_passing_audio", "slug": slug}

    ensure_webhook(c, timeout=min(timeout, 15.0))

    assertions = [
        dict(r) for r in conn.execute(
            "SELECT * FROM ci_stage_results WHERE run_uid = ? ORDER BY ok ASC, assertion_id ASC",
            (primary_run["uid"],),
        ).fetchall()
    ]
    has_ab = bool(prev_run and prev_wav)
    prompt = _build_mix_ci_prompt(proj, primary_run, assertions, has_ab_pair=has_ab)
    source_id = f"mix-ci:{slug}"

    prev_remote_run = ""
    if existing_remote and isinstance(existing_remote.get("reply_context"), dict):
        prev_remote_run = str(existing_remote["reply_context"].get("run_uid") or "")
    run_changed = prev_remote_run != primary_run["uid"]

    upsert_body: dict = {
        "source_id": source_id,
        "source_kind": "mix_ci",
        "title": prompt["title"],
        "question": prompt["question"],
        "cues": prompt["cues"],
        "choices": prompt["choices"],
        "note": prompt["question"],
        "client_note": prompt["question"],
        "source_label": prompt["source_label"],
        "reply_context": {
            "kind": "mix_ci",
            "project_slug": slug,
            "run_uid": primary_run["uid"],
            "stage": str(primary_run.get("stage") or proj.get("stage") or "a"),
            "channel": "continuo-mix",
            "cno_sha": str(primary_run.get("cno_sha") or ""),
        },
    }
    # Reopen to pending only when a genuinely new CI run lands (or item is brand new)
    # AND the stage has NOT already been approved on an unchanged passing build.
    approved_stage = str(proj.get("approved_stage") or "").strip().lower()
    approved_run = str(proj.get("approved_run_uid") or "").strip()
    cur_stage = str(primary_run.get("stage") or proj.get("stage") or "a").strip().lower()
    already_approved_unchanged = bool(
        approved_run
        and approved_stage == cur_stage
        and str(primary_run.get("status") or "").lower() == "pass"
        and not bool(primary_run.get("diff_notable"))
    )
    try:
        import mix_ci as _mc
        sentinels_ok = _mc.project_sentinels_all_approved(conn, slug)
    except Exception:
        sentinels_ok = False
    if sentinels_ok and str(primary_run.get("status") or "").lower() == "pass":
        # Every sentinel is approved (possibly carried within 0.1 dB): never re-prompt Ben (#309).
        upsert_body["status"] = "done"
    elif already_approved_unchanged:
        if existing_remote is None:
            upsert_body["status"] = "done"
    elif existing_remote is None or run_changed:
        upsert_body["status"] = "pending"

    status, resp = _http_json(
        "POST",
        f"{c['url']}/api/v1/review/items",
        token=c["token"],
        payload=upsert_body,
        timeout=timeout,
    )
    if not (200 <= status < 300) or not isinstance(resp, dict) or "item" not in resp:
        return {"ok": False, "slug": slug, "status": status, "error": resp}

    item = resp["item"]
    item_id = int(item["id"])
    existing_tracks = {
        Path(str(t.get("filename") or "")).stem.lower(): t
        for t in (item.get("tracks") or [])
        if t.get("filename")
    }

    stage_lbl = str(primary_run.get("stage") or proj.get("stage") or "a").upper()
    if has_ab and prev_wav is not None:
        desired = [
            ("01-previous-mix.wav", prev_wav, "Previous mix", 1),
            ("02-latest-mix.wav", primary_wav, "Latest mix", 2),
        ]
    else:
        clip_title = prompt["region"] or f"Stage {stage_lbl} mix"
        desired = [
            ("01-current-mix.wav", primary_wav, clip_title, 1),
        ]

    uploaded: list[str] = []
    skipped_tracks: list[str] = []
    errors: list[dict] = []
    desired_stems = {Path(fn).stem.lower() for fn, _, _, _ in desired}

    for fname, fpath, disp, sort_order in desired:
        stem = Path(fname).stem.lower()
        already = existing_tracks.get(stem)
        if not force_upload and not run_changed and already and (already.get("size") or 0) > 0:
            skipped_tracks.append(fname)
            continue
        ok, up_resp = _upload_track(
            c, item_id, fname, fpath,
            display_name=disp, sort_order=sort_order, timeout=max(timeout, 120.0),
        )
        if ok:
            uploaded.append(fname)
        else:
            errors.append({"file": fname, "error": up_resp})

    # Clean up obsolete track filenames when switching between single-clip and A/B pair
    for stem, track_obj in existing_tracks.items():
        if stem not in desired_stems and track_obj.get("filename"):
            _delete_remote_track(c, item_id, str(track_obj["filename"]))

    return {
        "ok": len(errors) == 0,
        "slug": slug,
        "run_uid": primary_run["uid"],
        "item_id": item_id,
        "title": prompt["title"],
        "uploaded": uploaded,
        "skipped_tracks": skipped_tracks,
        "errors": errors,
    }


def sync_mix_ci_projects(
    conn: sqlite3.Connection,
    *,
    slugs: list[str] | None = None,
    cfg: dict[str, str] | None = None,
    resolve_audio_fn=None,
    timeout: float = 90.0,
    force_upload: bool = False,
) -> dict:
    """Sync all active Mix CI projects (or a subset of slugs) into the unified review playlist."""
    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled", "synced": [], "skipped_projects": [], "errors": []}

    try:
        rows = conn.execute(
            "SELECT slug, status FROM ci_projects ORDER BY name ASC"
        ).fetchall()
    except sqlite3.OperationalError:
        return {"ok": True, "synced": [], "skipped_projects": [], "errors": []}

    # Fetch current remote items once so we can compare run_uids and skip unchanged uploads.
    remote_by_source: dict[str, dict] = {}
    st, remote = _http_json(
        "GET",
        f"{c['url']}/api/v1/review/items?status=all",
        token=c["token"],
        timeout=min(timeout, 20.0),
    )
    if 200 <= st < 300 and isinstance(remote, dict):
        for it in remote.get("items") or []:
            sid = str(it.get("source_id") or "")
            if sid:
                remote_by_source[sid] = it

    want = set(slugs) if slugs else None
    synced: list[dict] = []
    skipped_projects: list[dict] = []
    errors: list[dict] = []

    for r in rows:
        slug = r["slug"]
        if want is not None and slug not in want:
            continue
        if r["status"] != "active":
            # Mark paused/inactive Mix CI items done if still pending remotely.
            rem = remote_by_source.get(f"mix-ci:{slug}")
            if rem and rem.get("status") == "pending":
                _http_json(
                    "PATCH",
                    f"{c['url']}/api/v1/review/items/{rem['id']}",
                    token=c["token"],
                    payload={"status": "done"},
                    timeout=min(timeout, 20.0),
                )
            skipped_projects.append({"slug": slug, "reason": r["status"]})
            continue
        res = sync_mix_ci_project(
            conn,
            slug,
            cfg=c,
            resolve_audio_fn=resolve_audio_fn,
            existing_remote=remote_by_source.get(f"mix-ci:{slug}"),
            timeout=timeout,
            force_upload=force_upload,
        )
        if res.get("skipped"):
            skipped_projects.append({"slug": slug, "reason": res["skipped"]})
        elif res.get("ok"):
            synced.append(res)
        else:
            errors.append(res)

    # Also sync per-mix sentinels directly to continuo.fm > Projects (/api/v1/projects/:slug/sentinels).
    sentinel_res = sync_project_sentinels(
        conn,
        slugs=slugs,
        cfg=c,
        resolve_audio_fn=resolve_audio_fn,
        timeout=timeout,
        force_upload=force_upload,
    )
    if sentinel_res.get("errors"):
        errors.extend(sentinel_res["errors"])

    return {
        "ok": len(errors) == 0,
        "synced": synced,
        "project_sentinels": sentinel_res.get("synced") or [],
        "skipped_projects": skipped_projects,
        "errors": errors,
    }


def _upload_project_sentinel_audio(
    cfg: dict[str, str],
    project_slug: str,
    mix_key: str,
    wav_path: Path,
    *,
    mix_name: str,
    excerpt_title: str = "",
    stage: str = "a",
    ci_status: str = "",
    run_uid: str = "",
    commit_sha: str = "",
    rendered_at: str = "",
    sort_order: int = 0,
    track: str = "",
    timeout: float = 120.0,
) -> tuple[bool, dict | str]:
    params: dict[str, str] = {
        "filename": wav_path.name,
        "mix_name": mix_name,
        "sort_order": str(int(sort_order)),
    }
    if track in ("lead", "residual"):
        params["track"] = track
    if excerpt_title:
        params["excerpt_title"] = excerpt_title
    if stage:
        params["stage"] = stage
    if ci_status:
        params["ci_status"] = ci_status
    if run_uid:
        params["run_uid"] = run_uid
    if commit_sha:
        params["commit_sha"] = commit_sha
    if rendered_at:
        params["rendered_at"] = rendered_at
    qs = urllib.parse.urlencode(params)
    enc_slug = urllib.parse.quote(project_slug, safe="")
    enc_key = urllib.parse.quote(mix_key, safe="")
    url = f"{cfg['url']}/api/v1/projects/{enc_slug}/sentinels/{enc_key}/audio?{qs}"
    st, resp = _http_json(
        "PUT",
        url,
        token=cfg["token"],
        payload=wav_path.read_bytes(),
        content_type="application/octet-stream",
        timeout=timeout,
    )
    return (200 <= st < 300), resp


def _reconcile_sentinel_approval(conn, cfg, slug, mix_key, rec, rem, run_uid, *, timeout=20.0) -> str:
    import mix_ci as _mix_ci
    row = conn.execute(
        "SELECT approved_at FROM ci_mix_sentinels WHERE project_slug = ? AND mix_key = ?", (slug, mix_key),
    ).fetchone()
    local_ok = bool(row and row["approved_at"])
    remote_ok = bool(rem.get("approved") or rem.get("approved_at"))
    if remote_ok and not local_ok:
        rem_run = str(rem.get("run_uid") or "")
        if rem_run and run_uid and rem_run != run_uid:
            return "stale_remote_approval"
        _mix_ci.set_sentinel_approval(conn, slug, mix_key, approved=True, auto_promote=True)
        return "pulled"
    if local_ok and not remote_ok:
        st, _ = _http_json(
            "POST",
            f"{cfg['url']}/api/v1/projects/{urllib.parse.quote(slug, safe='')}/sentinels/{urllib.parse.quote(mix_key, safe='')}/approve",
            token=cfg["token"], payload={"approved": True}, timeout=timeout,
        )
        return "pushed" if 200 <= st < 300 else "push_failed"
    return "in_sync"


SENTINEL_SHARE_PREFIX = "ci-"


def sentinel_share_slug(project_slug: str, mix_key: str) -> str:
    """Deterministic, SLUG_RE-safe (3-30 chars) continuo.fm share slug for a sentinel."""
    h = hashlib.sha1(f"{project_slug}|{mix_key}".encode("utf-8")).hexdigest()[:12]
    return f"{SENTINEL_SHARE_PREFIX}{h}"


def sentinel_embed_url(share_url: str, *, stems: bool = False) -> str:
    """Turn `https://host/<user>/<share>` into the chromeless `/embed/<user>/<share>` player URL.

    Single-track sentinels use the compact bar (`tracks=0`); sentinels with solo/residual
    stems keep the track list so each take stays playable."""
    parsed = urllib.parse.urlparse(str(share_url or ""))
    parts = [x for x in parsed.path.split("/") if x]
    if not parsed.scheme or not parsed.netloc or len(parts) != 2:
        return ""
    base = f"{parsed.scheme}://{parsed.netloc}/embed/{parts[0]}/{parts[1]}"
    return base if stems else f"{base}?tracks=0"


def sync_sentinel_embed_share(
    c: dict[str, str],
    conn: sqlite3.Connection,
    project_slug: str,
    mix_key: str,
    *,
    title: str,
    files: list[tuple[str, Path]],
    sig: str,
    timeout: float = 120.0,
    force: bool = False,
) -> dict:
    """Mirror a sentinel's audio into an unlisted continuo.fm share and persist its
    share/embed URLs on the sentinel row, so the board can render the native R2-backed
    continuo.fm embed player instead of local /api/ci/audio URLs."""
    import mix_ci as _mix_ci
    import mix_showcase as _ms

    row = conn.execute(
        "SELECT continuo_share_slug, continuo_share_url, continuo_embed_url, continuo_embed_sig "
        "FROM ci_mix_sentinels WHERE project_slug = ? AND mix_key = ?",
        (project_slug, mix_key),
    ).fetchone()
    if row is None or not files:
        return {"ok": True, "skipped": "no_sentinel_or_audio"}
    if not force and row["continuo_embed_url"] and row["continuo_embed_sig"] == sig:
        return {"ok": True, "skipped": "unchanged", "embed_url": row["continuo_embed_url"]}

    share_slug = sentinel_share_slug(project_slug, mix_key)
    enc = urllib.parse.quote(share_slug, safe="")
    st, resp = _http_json(
        "POST", f"{c['url']}/api/v1/shares", token=c["token"],
        payload={"slug": share_slug, "title": title, "is_public": False, "versions": "album", "auto_advance": False},
        timeout=min(timeout, 30.0),
    )
    if not (200 <= st < 300 or st == 409):
        return {"ok": False, "error": resp, "status": st}
    for suffix, body in (("title", {"title": title}), ("visibility", {"is_public": False})):
        _http_json("PUT", f"{c['url']}/api/v1/shares/{enc}/{suffix}", token=c["token"], payload=body, timeout=min(timeout, 30.0))
    for fname, fpath in files:
        ok, uresp = _ms.upload_share_file(c, share_slug, fname, fpath, timeout=timeout)
        if not ok:
            return {"ok": False, "error": uresp}
    lst, links = _http_json("GET", f"{c['url']}/api/v1/shares/{enc}/links", token=c["token"], timeout=min(timeout, 30.0))
    share_url = ""
    if 200 <= lst < 300 and isinstance(links, dict):
        share_url = str(links.get("url") or "")
    if not share_url:
        user_slug = os.environ.get("BOARD_CONTINUO_USER", "").strip().strip("/")
        if user_slug:
            share_url = f"{c['url']}/{user_slug}/{share_slug}"
    embed_url = sentinel_embed_url(share_url, stems=len(files) > 1)
    if not embed_url:
        return {"ok": False, "error": "no share url from continuo.fm"}
    _mix_ci.set_sentinel_continuo_embed(
        conn, project_slug, mix_key,
        share_slug=share_slug, share_url=share_url, embed_url=embed_url, sig=sig,
    )
    return {"ok": True, "uploaded": True, "share_url": share_url, "embed_url": embed_url}


def _sentinel_embed_files(rec: dict, wav: Path | None) -> tuple[list[tuple[str, Path]], str]:
    files: list[tuple[str, Path]] = []
    if wav is not None and wav.is_file() and wav.stat().st_size > 0:
        files.append(("Mix.wav", wav))
    for fname, col in (("Solo.wav", "stem_lead_path"), ("Residual.wav", "stem_residual_path")):
        raw = str((rec or {}).get(col) or "")
        if raw and Path(raw).is_file() and Path(raw).stat().st_size > 0:
            files.append((fname, Path(raw)))
    sig = hashlib.sha1(
        "|".join(f"{n}:{p.name}:{p.stat().st_size}" for n, p in files).encode("utf-8")
        + f"|{(rec or {}).get('run_uid') or ''}|{(rec or {}).get('rendered_at') or ''}".encode("utf-8")
    ).hexdigest()[:16] if files else ""
    return files, sig


def sync_project_sentinels(
    conn: sqlite3.Connection,
    *,
    slugs: list[str] | None = None,
    cfg: dict[str, str] | None = None,
    resolve_audio_fn=None,
    cache_root: Path | None = None,
    timeout: float = 90.0,
    force_upload: bool = False,
) -> dict:
    """Sync every active Mix CI project and all of its per-mix sentinels to
    continuo.fm > Projects (`/api/v1/projects/:slug/sentinels/:mixKey`)."""
    import mix_ci as _mix_ci

    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled", "synced": [], "errors": []}

    try:
        rows = conn.execute("SELECT * FROM ci_projects WHERE status = 'active' ORDER BY name ASC").fetchall()
    except sqlite3.OperationalError:
        return {"ok": True, "synced": [], "errors": []}

    want = set(slugs) if slugs else None
    croot = cache_root or _mix_ci.default_cache_root()

    # Read existing continuo.fm projects once.
    remote_projects: set[str] = set()
    st_p, resp_p = _http_json("GET", f"{c['url']}/api/v1/projects", token=c["token"], timeout=min(timeout, 20.0))
    if st_p == 404:
        return {"ok": True, "skipped": "projects_api_unavailable", "synced": [], "errors": []}
    if 200 <= st_p < 300 and isinstance(resp_p, list):
        for rp in resp_p:
            if rp.get("slug"):
                remote_projects.add(str(rp["slug"]).lower())

    synced: list[dict] = []
    errors: list[dict] = []

    for r in rows:
        proj = dict(r)
        slug = str(proj["slug"]).lower()
        if want is not None and slug not in want:
            continue

        # Ensure project exists on continuo.fm (non-destructive).
        if slug not in remote_projects:
            create_payload: dict = {"slug": slug, "title": str(proj.get("name") or slug)}
            if proj.get("project_file"):
                create_payload["project_file"] = str(proj["project_file"])
            if proj.get("repo"):
                create_payload["repo"] = str(proj["repo"])
            if proj.get("deliver_share"):
                create_payload["share_slug"] = str(proj["deliver_share"])
            cst, cresp = _http_json(
                "POST", f"{c['url']}/api/v1/projects", token=c["token"], payload=create_payload, timeout=min(timeout, 20.0),
            )
            if 200 <= cst < 300 or cst == 409:
                remote_projects.add(slug)
            else:
                errors.append({"slug": slug, "error": cresp})
                continue

        # Discover all mixes on this project (1 for single-mix, N for multi-mix).
        proj_path = _mix_ci._locate_existing_isolated_project(proj, croot)
        if proj_path is None and proj.get("local_dir") and proj.get("project_file"):
            cand = Path(str(proj["local_dir"])).expanduser() / str(proj["project_file"])
            if cand.is_file():
                proj_path = cand
        sib_seqs = _mix_ci._sibling_project_sequences(conn, proj)
        mixes = _mix_ci.discover_project_mixes(proj_path, proj, sibling_sequences=sib_seqs)

        # Read recorded per-mix sentinels from board.db and union with discovered mixes so
        # multi-mix sentinels sync reliably even on hosts without a local repo clone.
        stored_rows = _mix_ci.list_mix_sentinels(conn, slug)
        stored_by_key = {s["mix_key"]: s for s in stored_rows}
        seen_keys = {m["mix_key"] for m in mixes}
        for sr in stored_rows:
            mk = str(sr.get("mix_key") or "")
            if mk and mk not in seen_keys:
                seen_keys.add(mk)
                mixes.append({
                    "mix_key": mk,
                    "mix_name": str(sr.get("mix_name") or sr.get("sequence_name") or mk),
                    "sequence": str(sr.get("sequence_name") or ""),
                    "region": str(sr.get("excerpt_title") or ""),
                    "from_s": sr.get("from_s"),
                    "to_s": sr.get("to_s"),
                    "is_primary": False,
                    "sort_order": int(sr.get("sort_order") or len(mixes)),
                })
        mixes.sort(key=lambda m: (int(m.get("sort_order") or 0), str(m.get("mix_key") or "")))
        primary_run, primary_wav, _, _ = _select_ci_project_audio(
            conn,
            proj,
            resolve_audio_fn=resolve_audio_fn or (lambda _c, uid: (croot / "renders" / f"{uid}.wav") if (croot / "renders" / f"{uid}.wav").is_file() else None),
        )

        # Read existing remote sentinels for this project so unchanged audio isn't re-uploaded.
        remote_sentinels: dict[str, dict] = {}
        sst, sresp = _http_json(
            "GET", f"{c['url']}/api/v1/projects/{urllib.parse.quote(slug, safe='')}/sentinels",
            token=c["token"], timeout=min(timeout, 20.0),
        )
        if 200 <= sst < 300 and isinstance(sresp, dict):
            for rs in sresp.get("sentinels") or []:
                if rs.get("mix_key"):
                    remote_sentinels[str(rs["mix_key"])] = rs

        for m in mixes:
            mix_key = m["mix_key"]
            mix_name = m["mix_name"]
            excerpt = _clean_region_name(m.get("region") or "")
            sort_order = int(m.get("sort_order") or 0)
            rec = stored_by_key.get(mix_key)
            wav: Path | None = None
            run_uid = ""
            ci_status = str(proj.get("last_status") or "")
            commit_sha = str(proj.get("last_project_sha") or "")
            if rec and rec.get("wav_path"):
                cand_w = Path(str(rec["wav_path"]))
                if cand_w.is_file() and cand_w.stat().st_size > 0:
                    wav = cand_w
                    run_uid = str(rec.get("run_uid") or "")
                    ci_status = str(rec.get("status") or ci_status)
                    commit_sha = str(rec.get("project_sha") or commit_sha)
            if wav is None and m.get("is_primary") and primary_wav and primary_wav.is_file():
                wav = primary_wav
                run_uid = str((primary_run or {}).get("uid") or "")
                ci_status = str((primary_run or {}).get("status") or ci_status)
                commit_sha = str((primary_run or {}).get("project_sha") or commit_sha)

            rem = remote_sentinels.get(mix_key)
            rendered_at = str((rec or {}).get("rendered_at") or "")
            same_run = bool(
                not force_upload
                and rem
                and rem.get("has_audio")
                and run_uid
                and str(rem.get("run_uid") or "") == run_uid
            )
            if wav is not None and not same_run:
                ok, uresp = _upload_project_sentinel_audio(
                    c, slug, mix_key, wav,
                    mix_name=mix_name,
                    excerpt_title=excerpt,
                    stage=str(proj.get("stage") or "a"),
                    ci_status=ci_status if ci_status in ("pass", "fail", "running", "queued") else "",
                    run_uid=run_uid,
                    commit_sha=commit_sha,
                    rendered_at=rendered_at,
                    sort_order=sort_order,
                    timeout=max(timeout, 120.0),
                )
                if ok:
                    synced.append({"slug": slug, "mix_key": mix_key, "uploaded": True})
                    if isinstance(uresp, dict) and isinstance(uresp.get("sentinel"), dict):
                        rem = uresp["sentinel"]
                else:
                    errors.append({"slug": slug, "mix_key": mix_key, "error": uresp})
            else:
                meta_payload = {
                    "mix_name": mix_name,
                    "excerpt_title": excerpt or None,
                    "stage": str(proj.get("stage") or "a"),
                    "ci_status": ci_status if ci_status in ("pass", "fail", "running", "queued") else None,
                    "run_uid": run_uid or None,
                    "commit_sha": commit_sha or None,
                    "sort_order": sort_order,
                }
                mst, mresp = _http_json(
                    "PUT",
                    f"{c['url']}/api/v1/projects/{urllib.parse.quote(slug, safe='')}/sentinels/{urllib.parse.quote(mix_key, safe='')}",
                    token=c["token"],
                    payload=meta_payload,
                    timeout=min(timeout, 20.0),
                )
                if 200 <= mst < 300:
                    synced.append({"slug": slug, "mix_key": mix_key, "uploaded": False})
                    if isinstance(mresp, dict) and isinstance(mresp.get("sentinel"), dict):
                        rem = mresp["sentinel"]
                else:
                    errors.append({"slug": slug, "mix_key": mix_key, "error": mresp})

            # Reconcile approval both ways so Ben never re-verifies an unchanged mix (#309):
            #  - approved on continuo.fm but unknown locally  -> record it (audio signature + stage c promotion)
            #  - carried locally (hash differs <= 0.1 dB)     -> re-assert it remotely after the new upload
            if rec and isinstance(rem, dict):
                with contextlib.suppress(Exception):
                    _reconcile_sentinel_approval(conn, c, slug, mix_key, rec, rem, run_uid, timeout=min(timeout, 20.0))

            # Also upload computed solo stem + accompaniment residual alongside the sentinel (#6834).
            if rec:
                rem_stems = (rem or {}).get("stems") if isinstance(rem, dict) else None
                for track_key, col_name in (("lead", "stem_lead_path"), ("residual", "stem_residual_path")):
                    raw_sp = str(rec.get(col_name) or "")
                    if not raw_sp:
                        continue
                    sp = Path(raw_sp)
                    if not (sp.is_file() and sp.stat().st_size > 0):
                        continue
                    rem_stem = (rem_stems or {}).get(track_key) if isinstance(rem_stems, dict) else None
                    if not force_upload and same_run and isinstance(rem_stem, dict) and rem_stem.get("url"):
                        continue
                    ok_s, sresp = _upload_project_sentinel_audio(
                        c, slug, mix_key, sp,
                        mix_name=mix_name,
                        excerpt_title=excerpt,
                        stage=str(proj.get("stage") or "a"),
                        ci_status=ci_status if ci_status in ("pass", "fail", "running", "queued") else "",
                        run_uid=run_uid,
                        commit_sha=commit_sha,
                        rendered_at=rendered_at,
                        sort_order=sort_order,
                        track=track_key,
                        timeout=max(timeout, 120.0),
                    )
                    if ok_s:
                        synced.append({"slug": slug, "mix_key": mix_key, "track": track_key, "uploaded": True})
                    else:
                        # Older continuo-web deploys before stem support return 400 on unknown track; don't abort mix sync.
                        errors.append({"slug": slug, "mix_key": mix_key, "track": track_key, "error": sresp})

            # Mirror into an unlisted continuo.fm share so the board embeds the native R2-backed player.
            try:
                efiles, esig = _sentinel_embed_files(rec or {}, wav)
                if efiles:
                    eres = sync_sentinel_embed_share(
                        c, conn, slug, mix_key,
                        title=f"{proj.get('name') or slug} · {mix_name}",
                        files=efiles, sig=esig, timeout=max(timeout, 120.0), force=force_upload,
                    )
                    if eres.get("ok") and eres.get("uploaded"):
                        synced.append({"slug": slug, "mix_key": mix_key, "embed": True})
                    elif not eres.get("ok"):
                        errors.append({"slug": slug, "mix_key": mix_key, "embed": True, "error": eres.get("error")})
            except Exception as exc:  # embed mirroring must never abort sentinel sync
                errors.append({"slug": slug, "mix_key": mix_key, "embed": True, "error": str(exc)})

        # Prune stale remote sentinels removed/filtered locally (e.g. scratch/duplicate sequences, #7256).
        if (proj_path is not None and proj_path.is_file()) or stored_rows:
            valid_remote_keys = {m["mix_key"] for m in mixes}
            for stale_key in sorted(set(remote_sentinels) - valid_remote_keys):
                dst, _ = _http_json(
                    "DELETE",
                    f"{c['url']}/api/v1/projects/{urllib.parse.quote(slug, safe='')}/sentinels/{urllib.parse.quote(stale_key, safe='')}",
                    token=c["token"],
                    timeout=min(timeout, 20.0),
                )
                if 200 <= dst < 300 or dst == 404:
                    synced.append({"slug": slug, "mix_key": stale_key, "deleted": True})

    return {"ok": len(errors) == 0, "synced": synced, "errors": errors}


def mark_source_done(
    source_id: str,
    *,
    cfg: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> dict:
    """Immediately mark a continuo.fm review item done by source_id (e.g. board:post:123 or mix-ci:slug)."""
    sid = str(source_id or "").strip()
    if not sid:
        return {"ok": False, "error": "empty source_id"}
    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled"}
    st, resp = _http_json(
        "POST",
        f"{c['url']}/api/v1/review/items/dismiss-by-source",
        token=c["token"],
        payload={"source_id": sid, "status": "done"},
        timeout=timeout,
    )
    if 200 <= st < 300:
        return {"ok": True, "source_id": sid, "response": resp}
    # Fallback for older continuo-web deploys before /dismiss-by-source exists.
    if st == 404:
        lst, remote = _http_json(
            "GET",
            f"{c['url']}/api/v1/review/items?status=pending",
            token=c["token"],
            timeout=timeout,
        )
        if 200 <= lst < 300 and isinstance(remote, dict):
            matched = 0
            for it in remote.get("items") or []:
                if str(it.get("source_id") or "") == sid and it.get("id"):
                    pst, presp = _http_json(
                        "PATCH",
                        f"{c['url']}/api/v1/review/items/{it['id']}",
                        token=c["token"],
                        payload={"status": "done"},
                        timeout=timeout,
                    )
                    if 200 <= pst < 300:
                        matched += 1
                    else:
                        return {"ok": False, "source_id": sid, "status": pst, "error": presp}
            return {"ok": True, "source_id": sid, "matched": matched}
    return {"ok": False, "source_id": sid, "status": st, "error": resp}


def mark_item_done(
    item_id: int,
    *,
    cfg: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> dict:
    """Immediately mark a continuo.fm review item done by numeric item id."""
    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled"}
    st, resp = _http_json(
        "PATCH",
        f"{c['url']}/api/v1/review/items/{int(item_id)}",
        token=c["token"],
        payload={"status": "done"},
        timeout=timeout,
    )
    return {"ok": 200 <= st < 300, "item_id": int(item_id), "status": st, "response": resp}


def is_post_still_pending(conn: sqlite3.Connection, post_id: int) -> bool:
    pid = int(post_id)
    row = conn.execute("SELECT id, thread_id, status, tags FROM posts WHERE id = ?", (pid,)).fetchone()
    if not row or row["status"] != "open":
        return False
    tags = {t.strip().lower() for t in (row["tags"] or "").split(",") if t.strip()}
    if tags & {"fyi", "no-reply", "withdrawn"}:
        return False
    replied = conn.execute(
        """SELECT 1 FROM posts
           WHERE (parent_id = ? AND (LOWER(author) = ? OR ',' || tags || ',' LIKE '%,withdrawn,%'))
              OR (thread_id = ? AND id > ? AND LOWER(author) = ?)
           LIMIT 1""",
        (pid, USER, int(row["thread_id"] or row["id"]), pid, USER),
    ).fetchone()
    if replied is not None:
        return False
    # If the corresponding attention item was answered/withdrawn/superseded on board, it is no longer pending.
    try:
        closed_att = conn.execute(
            """SELECT 1 FROM attention_items
               WHERE status IN ('answered', 'withdrawn', 'superseded')
                 AND (source_ref = ? OR subject_key IN (?, ?))
               LIMIT 1""",
            (f"post:{pid}", f"board:post:{pid}", f"post:{pid}"),
        ).fetchone()
        if closed_att is not None:
            return False
    except sqlite3.OperationalError:
        pass
    # If Ben already listened to a non-blind audio share on board, it is no longer pending.
    try:
        heard = conn.execute(
            "SELECT 1 FROM read_items WHERE item_key = ? LIMIT 1",
            (f"audio-heard:post:{pid}",),
        ).fetchone()
        if heard is not None:
            return False
    except sqlite3.OperationalError:
        pass
    return True


def _is_remote_review_item_closed_locally(conn: sqlite3.Connection, item: dict) -> bool:
    """True when a pending continuo.fm review item (board:post:*, mix-ci:*, or cnt-rv-<id>)
    has already been answered, dismissed, approved, or heard on the board."""
    item_id = item.get("id")
    sid = str(item.get("source_id") or "").strip()

    # 1. Check board attention_items for cnt-rv-<id> or matching subject_key.
    try:
        att_uid = f"cnt-rv-{int(item_id)}" if item_id is not None else ""
        if att_uid:
            row = conn.execute(
                "SELECT 1 FROM attention_items WHERE uid = ? AND status IN ('answered', 'withdrawn', 'superseded') LIMIT 1",
                (att_uid,),
            ).fetchone()
            if row is not None:
                return True
        if sid:
            row = conn.execute(
                "SELECT 1 FROM attention_items WHERE subject_key = ? AND status IN ('answered', 'withdrawn', 'superseded') LIMIT 1",
                (sid,),
            ).fetchone()
            if row is not None:
                return True
    except (sqlite3.OperationalError, TypeError, ValueError):
        pass

    # 2. Check audio-heard read_items for cnt-rv-<id> or source_id.
    try:
        heard_keys = []
        if item_id is not None:
            heard_keys.append(f"audio-heard:cnt-rv-{int(item_id)}")
        if sid:
            heard_keys.append(f"audio-heard:{sid}")
        for hk in heard_keys:
            if conn.execute("SELECT 1 FROM read_items WHERE item_key = ? LIMIT 1", (hk,)).fetchone() is not None:
                return True
    except (sqlite3.OperationalError, TypeError, ValueError):
        pass

    # 3. Board post checks.
    if sid.startswith("board:post:"):
        try:
            pid = int(sid.split(":")[-1])
        except ValueError:
            return False
        return not is_post_still_pending(conn, pid)

    # 4. Mix CI checks: if all sentinels are approved locally (or project is inactive), clear it.
    if sid.startswith("mix-ci:"):
        rest = sid[len("mix-ci:"):]
        slug = rest.split(":", 1)[0].strip()
        if slug:
            try:
                proj = conn.execute("SELECT status FROM ci_projects WHERE slug = ?", (slug,)).fetchone()
                if proj and proj["status"] != "active":
                    return True
                import mix_ci as _mc
                if _mc.project_sentinels_all_approved(conn, slug):
                    return True
            except Exception:
                pass

    return False


def reconcile_done(
    conn: sqlite3.Connection,
    *,
    cfg: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> dict:
    """Mark pending continuo.fm evaluation items as done if their board thread,
    attention item, or Mix CI sentinel has already been answered/dismissed/approved/heard."""
    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled", "reconciled_done": [], "errors": []}
    reconciled_done: list[dict] = []
    errors: list[dict] = []
    st, remote = _http_json(
        "GET",
        f"{c['url']}/api/v1/review/items?status=pending",
        token=c["token"],
        timeout=timeout,
    )
    if not (200 <= st < 300) or not isinstance(remote, dict):
        return {"ok": False, "status": st, "reconciled_done": [], "errors": [{"error": remote}]}
    for item in remote.get("items") or []:
        if not item.get("id"):
            continue
        if _is_remote_review_item_closed_locally(conn, item):
            sid = str(item.get("source_id") or "")
            pid = None
            if sid.startswith("board:post:"):
                with contextlib.suppress(ValueError):
                    pid = int(sid.split(":")[-1])
            pst, presp = _http_json(
                "PATCH",
                f"{c['url']}/api/v1/review/items/{item['id']}",
                token=c["token"],
                payload={"status": "done"},
                timeout=timeout,
            )
            if 200 <= pst < 300:
                entry = {"item_id": item["id"], "source_id": sid}
                if pid is not None:
                    entry["post_id"] = pid
                reconciled_done.append(entry)
            else:
                errors.append({"item_id": item["id"], "source_id": sid, "error": presp})
    return {"ok": len(errors) == 0, "reconciled_done": reconciled_done, "errors": errors}


def backfill_pending(
    conn: sqlite3.Connection,
    *,
    waiting_rows: list[sqlite3.Row],
    cfg: dict[str, str] | None = None,
    share_root_dir: Path | None = None,
    resolve_audio_fn=None,
    include_mix_ci: bool = True,
    timeout: float = 60.0,
) -> dict:
    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled", "synced": [], "mix_ci_synced": [], "reconciled_done": [], "errors": []}

    ensure_webhook(c, timeout=min(timeout, 15.0))
    synced: list[dict] = []
    errors: list[dict] = []
    seen_post_ids: set[int] = set()

    # 1. Sync pending chat audio shares awaiting Ben's feedback.
    for row in waiting_rows:
        pid = int(row["id"])
        if pid in seen_post_ids:
            continue
        seen_post_ids.add(pid)
        has_att = conn.execute("SELECT 1 FROM attachments WHERE post_id = ? LIMIT 1", (pid,)).fetchone()
        if not has_att:
            continue
        res = sync_share_post(conn, pid, cfg=c, share_root_dir=share_root_dir, timeout=timeout)
        if res.get("skipped") == "no_audio":
            continue
        if res.get("ok"):
            synced.append(res)
        else:
            errors.append(res)

    # 2. Sync active Mix CI renders into the exact same playlist.
    mix_ci_synced: list[dict] = []
    if include_mix_ci:
        ci_res = sync_mix_ci_projects(
            conn, cfg=c, resolve_audio_fn=resolve_audio_fn, timeout=max(timeout, 90.0),
        )
        mix_ci_synced = ci_res.get("synced") or []
        errors.extend(ci_res.get("errors") or [])

    rec = reconcile_done(conn, cfg=c, timeout=min(timeout, 20.0))
    reconciled_done = rec.get("reconciled_done") or []
    errors.extend(rec.get("errors") or [])

    return {
        "ok": len(errors) == 0,
        "synced": synced,
        "mix_ci_synced": mix_ci_synced,
        "reconciled_done": reconciled_done,
        "errors": errors,
    }


def _format_answer_for_board(reply_obj: dict) -> str:
    body = str(reply_obj.get("body") or "").strip()
    choice = str(reply_obj.get("choice") or "").strip()
    ts = reply_obj.get("timestamp_seconds")
    parts: list[str] = []
    if choice and not body.lower().startswith(f"[{choice.lower()}]"):
        parts.append(f"[{choice}]")
    if ts is not None:
        try:
            t_f = float(ts)
            if t_f > 0:
                ts_tag = f"[{_fmt_mmss(t_f)}]"
                if ts_tag not in body:
                    parts.append(ts_tag)
        except (TypeError, ValueError):
            pass
    if body and (not choice or body.lower() != choice.lower()):
        parts.append(body)
    return " ".join(parts).strip() or body or choice


def _reveal_blind_answer(formatted: str, reply_obj: dict, ctx: dict) -> str:
    if not ctx.get("blind"):
        return formatted
    key = ctx.get("blind_key")
    if not isinstance(key, dict) or not (key.get("A") and key.get("B")):
        return formatted
    choice = str(reply_obj.get("choice") or "").strip().lower()
    low = formatted.lower()
    if key["A"].lower() in low or key["B"].lower() in low:
        return formatted
    if choice in ("prefer a", "a") or low.startswith("[prefer a]"):
        return f"{formatted} (A = {key['A']}, B = {key['B']})"
    if choice in ("prefer b", "b") or low.startswith("[prefer b]"):
        return f"{formatted} (B = {key['B']}, A = {key['A']})"
    if choice == "same" or low.startswith("[same]"):
        return f"{formatted} (A = {key['A']}, B = {key['B']})"
    return formatted


def pull_replies(
    conn: sqlite3.Connection,
    *,
    create_reply_fn,
    create_mix_ci_feedback_fn=None,
    cfg: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> dict:
    c = cfg if cfg is not None else load_config()
    if not is_enabled(c):
        return {"ok": False, "skipped": "disabled", "delivered": [], "errors": []}

    st, resp = _http_json(
        "GET",
        f"{c['url']}/api/v1/review/replies?undelivered=1",
        token=c["token"],
        timeout=timeout,
    )
    if not (200 <= st < 300) or not isinstance(resp, dict):
        return {"ok": False, "status": st, "error": resp, "delivered": [], "errors": [{"error": resp}]}

    delivered: list[dict] = []
    errors: list[dict] = []
    for r in resp.get("replies") or []:
        rid = r.get("id")
        ctx = r.get("reply_context") or {}
        if not isinstance(ctx, dict):
            ctx = {}
        formatted = _reveal_blind_answer(_format_answer_for_board(r), r, ctx)
        raw_pid = ctx.get("post_id")
        try:
            pid = int(raw_pid) if raw_pid is not None and not isinstance(raw_pid, bool) else 0
        except (TypeError, ValueError):
            pid = 0
        is_mix_ci = (ctx.get("kind") == "mix_ci" or str(r.get("source_id") or "").startswith("mix-ci:")) and pid <= 0
        if not rid or not formatted:
            continue
        ext_key = f"continuo:reply:{rid}"
        try:
            if pid > 0:
                created = create_reply_fn(conn, post_id=pid, body=formatted, external_reply_id=ext_key)
            elif is_mix_ci and create_mix_ci_feedback_fn is not None:
                slug = str(ctx.get("project_slug") or str(r.get("source_id") or "").removeprefix("mix-ci:"))
                run_uid = str(ctx.get("run_uid") or "")
                title = str(r.get("item_title") or slug or "Mix CI")
                kwargs = {
                    "project_slug": slug,
                    "run_uid": run_uid,
                    "item_title": title,
                    "body": formatted,
                    "external_reply_id": ext_key,
                }
                sig = inspect.signature(create_mix_ci_feedback_fn)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_varkw or "choice" in sig.parameters:
                    ans = r.get("answer") if isinstance(r.get("answer"), dict) else {}
                    kwargs["choice"] = str(r.get("choice") or ans.get("choice") or r.get("selected_choice") or "")
                if has_varkw or "stage" in sig.parameters:
                    kwargs["stage"] = str(ctx.get("stage") or "")
                if has_varkw or "cno_sha" in sig.parameters:
                    kwargs["cno_sha"] = str(ctx.get("cno_sha") or "")
                created = create_mix_ci_feedback_fn(conn, **kwargs)
            else:
                continue
        except Exception as exc:
            errors.append({"reply_id": rid, "post_id": pid, "error": str(exc)})
            continue
        created_id = int(created["id"])
        ast, aresp = _http_json(
            "POST",
            f"{c['url']}/api/v1/review/replies/{rid}/ack",
            token=c["token"],
            payload={"external_id": f"board:post:{created_id}"},
            timeout=timeout,
        )
        if 200 <= ast < 300:
            delivered.append({"reply_id": rid, "post_id": pid, "board_post_id": created_id})
        else:
            errors.append({"reply_id": rid, "board_post_id": created_id, "ack_error": aresp})

    return {
        "ok": len(errors) == 0,
        "delivered": delivered,
        "errors": errors,
    }
