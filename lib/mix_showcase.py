"""Publish and auto-refresh the Continuo Automix Before & After showcase playlist
on continuo.fm (`/:user/before-after`) with level-matched raw pre-automix
(`Before`) vs latest passing Mix CI (`After`) versions using the native album
version segmented control (`versions = "album"`).
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unicodedata
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import continuo_review
import mix_ci

DEFAULT_SHOWCASE_SLUG = "before-after"
DEFAULT_SHOWCASE_TITLE = "Continuo Automix — Before & After"
DEFAULT_SHOWCASE_DESCRIPTION = (
    "Raw unmixed microphones (Before) compared against Continuo's latest "
    "automated mix (After), loudness-matched for each piece. Use the Version "
    "switch above to toggle mid-phrase."
)
RAW_MASTER_HEADROOM_DB = -12.0
MAX_TRUE_PEAK_DBTP = -0.5
LUFS_REUSE_TOLERANCE_DB = 1.5
SINGLE_UPLOAD_LIMIT = continuo_review.SINGLE_UPLOAD_LIMIT
CHUNK_SIZE = continuo_review.CHUNK_SIZE

_LOUDNORM_I_RE = re.compile(r'"input_i"\s*:\s*"?(-?\d+(?:\.\d+)?)"?')
_LOUDNORM_TP_RE = re.compile(r'"input_tp"\s*:\s*"?(-?\d+(?:\.\d+)?)"?')
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def _fold_ascii(text: str) -> str:
    norm = unicodedata.normalize("NFKD", str(text or ""))
    no_marks = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", no_marks.lower()).strip()


def clean_showcase_title(project_name: str, region_name: str = "") -> str:
    """Derive a crisp, listener-facing musical track title from Mix CI metadata."""
    n = unicodedata.normalize("NFC", re.sub(r"\s{2,}", " ", str(project_name or "").strip()))
    r = unicodedata.normalize("NFC", str(region_name or "").strip())

    # Strip keeper stars, leading track numbers, and trailing session/take markers.
    r = re.sub(r"\*+$", "", r).strip()
    r = re.sub(r"^\d{1,3}\.\s+", "", r).strip()
    r = re.sub(r"\s+\b(?:video|audio|horizontal|vertical)\b$", "", r, flags=re.I).strip()
    r = re.sub(r"\s+\b[TE]\d+\b$", "", r).strip()
    r = re.sub(r"\b([A-Za-zÀ-ÿ]{3,})(\d+)\b", r"\1 \2", r)

    if n:
        r = re.sub(
            r"\s*[-—–]\s*" + re.escape(n) + r"$",
            "",
            r,
            flags=re.I,
        ).strip()
    r = re.sub(r"\b([A-ZÀ-Ý]{4,})\b", lambda m: m.group(1).capitalize(), r)
    r = re.sub(r"\s+-\s+", " — ", r)
    r = re.sub(r"\s*/\s*", " — ", r)
    r = re.sub(r"\s{2,}", " ", r).strip(" -—–:")

    if not r:
        return re.sub(r"\s*/\s*", " — ", n).strip()
    if not n:
        return r

    fold_n = _fold_ascii(n)
    fold_r = _fold_ascii(r)
    if fold_n == fold_r or (fold_r in fold_n and len(fold_r) >= 4):
        return re.sub(r"\s*/\s*", " — ", n).strip()
    if fold_n in fold_r:
        return r

    # Avoid repeating a parenthetical composer/program tag already named in the region.
    m_par = re.match(r"^(.*\S)\s+\(([^)]+)\)$", n)
    if m_par:
        base_n, par = m_par.group(1), m_par.group(2)
        par_words = [w for w in _fold_ascii(par).split() if len(w) >= 4]
        if "/" in par or any(w in fold_r for w in par_words):
            n = base_n

    n = re.sub(r"\s*/\s*", " — ", n).strip()
    return f"{n} — {r}"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, name: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({name})").fetchall()}


def strip_cno_to_raw(cno_copy_path: Path) -> dict[str, int]:
    """Strip all mix processing from a temporary copy of a `.cno`/`.arc` SQLite
    document so `cno render` produces the raw, unmixed microphone sum:
      - Removes all track/master FX (`fx`, `fx_param`)
      - Removes all sends (`send`) and mutes `role='return'` buses (preserving
        all other tracks' existing `mute` flags so unrelated mics stay muted)
      - Removes all automation lanes/points (`lane`, `point`)
      - Flattens track faders (`volume_db = 0.0`) and pan (`pan = 0.0`) across
        both mix and embedded session sequences, plus `scene_track`/`scene_master`
      - Applies uniform headroom (`RAW_MASTER_HEADROOM_DB`) on `master.volume_db`
        so summing raw mics at unity never clips integer PCM before level-matching.
    """
    counts = {"fx_deleted": 0, "sends_deleted": 0, "lanes_deleted": 0, "returns_muted": 0, "tracks_flattened": 0}
    conn = sqlite3.connect(str(cno_copy_path))
    try:
        with conn:
            if _table_exists(conn, "fx_param"):
                conn.execute("DELETE FROM fx_param")
            if _table_exists(conn, "fx"):
                # Identify return tracks whose only purpose was an artificial reverb/hall bus
                # even if `role` wasn't explicitly set to 'return'.
                hall_track_ids = [
                    r[0] for r in conn.execute(
                        "SELECT DISTINCT owner_id FROM fx WHERE owner_kind='track' "
                        "AND (LOWER(plugin) LIKE '%hall%' OR LOWER(COALESCE(slot_key,'')) LIKE 'space.%')"
                    ).fetchall()
                ]
                cur = conn.execute("DELETE FROM fx")
                counts["fx_deleted"] = cur.rowcount or 0
            else:
                hall_track_ids = []

            if _table_exists(conn, "send"):
                cur = conn.execute("DELETE FROM send")
                counts["sends_deleted"] = cur.rowcount or 0

            if _table_exists(conn, "point"):
                conn.execute("DELETE FROM point")
            if _table_exists(conn, "lane"):
                cur = conn.execute("DELETE FROM lane")
                counts["lanes_deleted"] = cur.rowcount or 0

            if _table_exists(conn, "track"):
                tcols = _table_columns(conn, "track")
                if "role" in tcols and "mute" in tcols:
                    cur = conn.execute("UPDATE track SET mute = 1 WHERE LOWER(COALESCE(role,'')) = 'return'")
                    counts["returns_muted"] = cur.rowcount or 0
                    if hall_track_ids:
                        # Only mute hall-FX tracks that have no audio items of their own.
                        for tid in hall_track_ids:
                            has_item = (
                                _table_exists(conn, "item")
                                and conn.execute("SELECT 1 FROM item WHERE track_id = ? LIMIT 1", (tid,)).fetchone() is not None
                            )
                            if not has_item:
                                cur2 = conn.execute("UPDATE track SET mute = 1 WHERE id = ? AND COALESCE(mute,0) = 0", (tid,))
                                counts["returns_muted"] += cur2.rowcount or 0
                set_bits = []
                if "volume_db" in tcols:
                    set_bits.append("volume_db = 0.0")
                if "pan" in tcols:
                    set_bits.append("pan = 0.0")
                if "play_offset_samples" in tcols:
                    set_bits.append("play_offset_samples = 0")
                if set_bits:
                    cur = conn.execute(f"UPDATE track SET {', '.join(set_bits)}")
                    counts["tracks_flattened"] = cur.rowcount or 0

            if _table_exists(conn, "master"):
                mcols = _table_columns(conn, "master")
                if "volume_db" in mcols:
                    conn.execute("UPDATE master SET volume_db = ?", (RAW_MASTER_HEADROOM_DB,))
                    # Ensure every sequence has a master row carrying headroom trim so summing
                    # multiple unmixed tracks at unity never clips 24-bit PCM during render.
                    if _table_exists(conn, "sequence") and {"id", "sequence_id", "volume_db"} <= mcols:
                        missing_sids = [
                            r[0] for r in conn.execute(
                                "SELECT id FROM sequence WHERE id NOT IN (SELECT sequence_id FROM master)"
                            ).fetchall()
                        ]
                        for sid in missing_sids:
                            conn.execute(
                                "INSERT INTO master (id, sequence_id, volume_db) VALUES (?, ?, ?)",
                                (f"rawm{uuid.uuid4().hex[:8]}", sid, RAW_MASTER_HEADROOM_DB),
                            )

            if _table_exists(conn, "scene_track"):
                scols = _table_columns(conn, "scene_track")
                s_bits = []
                if "volume_db" in scols:
                    s_bits.append("volume_db = 0.0")
                if "pan" in scols:
                    s_bits.append("pan = 0.0")
                if "play_offset_samples" in scols:
                    s_bits.append("play_offset_samples = 0")
                if "replaces_fx" in scols:
                    s_bits.append("replaces_fx = 0")
                if "replaces_automation" in scols:
                    s_bits.append("replaces_automation = 0")
                if s_bits:
                    conn.execute(f"UPDATE scene_track SET {', '.join(s_bits)}")

            if _table_exists(conn, "scene_master"):
                smcols = _table_columns(conn, "scene_master")
                if "volume_db" in smcols:
                    conn.execute("UPDATE scene_master SET volume_db = ?", (RAW_MASTER_HEADROOM_DB,))
    finally:
        conn.close()
    return counts


def measure_loudness(audio_path: Path) -> dict[str, float]:
    """Measure integrated LUFS, true peak (dBTP), and duration (s) with ffmpeg loudnorm
    (identical ITU-R BS.1770 measurement pass used by continuo.fm, 0.01 LUFS resolution)."""
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    r = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostats",
            "-i", str(audio_path),
            "-af", "loudnorm=print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg loudnorm failed on {audio_path.name}: {r.stderr.strip()[-300:]}")
    err = r.stderr or ""
    m_i = _LOUDNORM_I_RE.search(err)
    m_tp = _LOUDNORM_TP_RE.search(err)
    if not m_i:
        raise RuntimeError(f"could not parse input_i from ffmpeg loudnorm output for {audio_path.name}")
    lufs = float(m_i.group(1))
    tp = float(m_tp.group(1)) if m_tp else -1.0
    dur = 0.0
    m_dur = _DURATION_RE.search(err)
    if m_dur:
        dur = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
    return {"lufs": lufs, "true_peak_dbtp": tp, "duration_s": dur}


def compute_level_match_gains(
    before_lufs: float,
    before_tp_dbtp: float,
    after_lufs: float,
    after_tp_dbtp: float,
    *,
    max_tp_dbtp: float = MAX_TRUE_PEAK_DBTP,
) -> tuple[float, float, float]:
    """Return `(before_gain_db, after_gain_db, target_lufs)` using pure linear gain
    (zero limiting) so Before and After land on identical integrated LUFS while
    keeping both files at or below `max_tp_dbtp`."""
    before_gain = after_lufs - before_lufs
    after_gain = 0.0

    proj_before_tp = before_tp_dbtp + before_gain
    proj_after_tp = after_tp_dbtp + after_gain
    worst_tp = max(proj_before_tp, proj_after_tp)
    if worst_tp > max_tp_dbtp:
        trim = max_tp_dbtp - worst_tp  # negative dB
        before_gain += trim
        after_gain += trim

    target_lufs = after_lufs + after_gain
    return round(before_gain, 3), round(after_gain, 3), round(target_lufs, 2)


def encode_gain_flac(src_path: Path, dst_flac: Path, *, gain_db: float = 0.0) -> None:
    """Encode lossless FLAC with optional exact linear gain and clean title metadata."""
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(src_path)]
    if abs(gain_db) > 0.005:
        cmd += ["-af", f"volume={gain_db:.3f}dB:precision=double"]
    cmd += [
        "-map_metadata", "0",
        "-metadata", "title=",
        "-metadata", "artist=",
        "-metadata", "album_artist=",
        "-metadata", "album=",
        "-c:a", "flac",
        "-compression_level", "5",
        str(dst_flac),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if r.returncode != 0 or not dst_flac.is_file():
        raise RuntimeError(f"ffmpeg FLAC encode failed for {src_path.name}: {r.stderr.strip()[-300:]}")


def render_raw_before(
    proj: dict[str, Any],
    proj_path: Path,
    out_wav: Path,
    *,
    cno_bin: str = "cno",
    use_simq: bool = True,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Render the raw pre-automix (`Before`) WAV on a temporary `.cno` sibling copy
    so relative `Media/` symlinks resolve identically and the cached repo is untouched.
    """
    span_args: list[str] = []
    if proj.get("sequence"):
        span_args += ["--sequence", str(proj["sequence"])]
    if proj.get("stage_a_region"):
        span_args += ["--region", str(proj["stage_a_region"])]
    if proj.get("stage_a_from_s") is not None:
        span_args += ["--from", str(proj["stage_a_from_s"])]
    if proj.get("stage_a_to_s") is not None:
        span_args += ["--to", str(proj["stage_a_to_s"])]

    suffix = proj_path.suffix or ".cno"
    fd, tmp_name = tempfile.mkstemp(prefix=".showcase-raw-", suffix=suffix, dir=str(proj_path.parent))
    os.close(fd)
    tmp_cno = Path(tmp_name)
    try:
        shutil.copy2(proj_path, tmp_cno)
        strip_info = strip_cno_to_raw(tmp_cno)
        cmd = [cno_bin, "render", str(tmp_cno), *span_args, "--no-tests", "--out", str(out_wav)]
        r = mix_ci._run_cmd(cmd, env=env, timeout=300, use_simq=use_simq, heavy=True)
        if r.returncode != 0 or not out_wav.is_file() or out_wav.stat().st_size == 0:
            err = (r.stderr or r.stdout or f"cno render exited {r.returncode}").strip()[-400:]
            raise RuntimeError(f"raw Before render failed for {proj.get('slug')}: {err}")
        return strip_info
    finally:
        for extra in (tmp_cno, Path(f"{tmp_cno}-wal"), Path(f"{tmp_cno}-shm")):
            with contextlib.suppress(OSError):
                if extra.exists():
                    extra.unlink()


def _resolve_existing_project_file(proj: dict[str, Any], cache_root: Path) -> tuple[Path | None, str]:
    """Locate the cached Mix CI project file without mutating or resetting the repo."""
    slug = str(proj.get("slug") or "")
    proj_file = str(proj.get("project_file") or "")
    work_dir = cache_root / "repos" / slug
    proj_sha = str(proj.get("last_project_sha") or "").strip()

    if work_dir.is_dir():
        if not proj_sha and (work_dir / ".git").exists():
            with contextlib.suppress(Exception):
                r = subprocess.run(
                    ["git", "-C", str(work_dir), "rev-parse", "--short=12", "HEAD"],
                    capture_output=True, text=True, timeout=10,
                )
                if r.returncode == 0:
                    proj_sha = r.stdout.strip()
        if proj_file:
            cand = work_dir / proj_file
            if cand.is_file():
                return cand, proj_sha
            stem_path = Path(proj_file)
            alt_ext = ".cno" if stem_path.suffix.lower() == ".arc" else (".arc" if stem_path.suffix.lower() == ".cno" else "")
            if alt_ext:
                alt = work_dir / stem_path.with_suffix(alt_ext)
                if alt.is_file():
                    return alt, proj_sha
        for pat in ("*.cno", "*.arc"):
            hits = sorted(work_dir.glob(pat))
            if hits:
                return hits[0], proj_sha

    # Fallback: prepare isolated project through mix_ci if cache dir hasn't been cloned yet.
    p, sha, _, _ = mix_ci.prepare_isolated_project(proj, cache_root)
    return p, sha or proj_sha


def ensure_showcase_share(
    cfg: dict[str, str],
    *,
    share_slug: str = DEFAULT_SHOWCASE_SLUG,
    title: str = DEFAULT_SHOWCASE_TITLE,
    description: str = DEFAULT_SHOWCASE_DESCRIPTION,
    is_public: bool = True,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Ensure the showcase share exists on continuo.fm with `versions='album'`."""
    base = cfg["url"]
    token = cfg["token"]

    st, resp = continuo_review._http_json(
        "POST",
        f"{base}/api/v1/shares",
        token=token,
        payload={
            "slug": share_slug,
            "title": title,
            "is_public": bool(is_public),
            "versions": "album",
            "auto_advance": False,
        },
        timeout=timeout,
    )
    created = 200 <= st < 300
    if not created and st != 409:
        return {"ok": False, "status": st, "error": resp}

    # Ensure title, versions mode, visibility, artist, and description match our spec.
    # Resetting artist to "" credits the share owner rather than letting one
    # track's embedded WAV ARTIST tag hijack the whole multi-project showcase.
    for path_suffix, body in (
        ("title", {"title": title}),
        ("versions", {"versions": "album"}),
        ("auto-advance", {"auto_advance": False}),
        ("visibility", {"is_public": bool(is_public)}),
        ("artist", {"artist": ""}),
        ("description", {"description": description}),
    ):
        ust, uresp = continuo_review._http_json(
            "PUT",
            f"{base}/api/v1/shares/{urllib.parse.quote(share_slug, safe='')}/{path_suffix}",
            token=token,
            payload=body,
            timeout=timeout,
        )
        if not (200 <= ust < 300):
            return {"ok": False, "status": ust, "endpoint": path_suffix, "error": uresp}

    lst, links = continuo_review._http_json(
        "GET",
        f"{base}/api/v1/shares/{urllib.parse.quote(share_slug, safe='')}/links",
        token=token,
        timeout=timeout,
    )
    user_slug = os.environ.get("BOARD_CONTINUO_USER", "").strip().strip("/")
    fallback_url = f"{base}/{user_slug}/{share_slug}" if user_slug else f"{base}/{share_slug}"
    share_url = links.get("url", "") if (200 <= lst < 300 and isinstance(links, dict)) else fallback_url
    return {"ok": True, "created": created, "slug": share_slug, "url": share_url}


def upload_share_file(
    cfg: dict[str, str],
    share_slug: str,
    filename: str,
    file_path: Path,
    *,
    timeout: float = 180.0,
) -> tuple[bool, dict | str]:
    """Upload or replace a single file in a continuo.fm share (auto-chunks > 8 MB)."""
    base = cfg["url"]
    token = cfg["token"]
    enc_slug = urllib.parse.quote(share_slug, safe="")
    enc_file = urllib.parse.quote(filename, safe="")
    size = file_path.stat().st_size

    if size <= SINGLE_UPLOAD_LIMIT:
        url = f"{base}/api/v1/shares/{enc_slug}/upload/{enc_file}?notify=defer"
        st, resp = continuo_review._http_json(
            "PUT",
            url,
            token=token,
            payload=file_path.read_bytes(),
            content_type="application/octet-stream",
            timeout=timeout,
        )
        return (200 <= st < 300), resp

    part_idx = 0
    with file_path.open("rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            part_url = f"{base}/api/v1/shares/{enc_slug}/upload/{enc_file}/parts/{part_idx}?notify=defer"
            st, resp = continuo_review._http_json(
                "PUT",
                part_url,
                token=token,
                payload=chunk,
                content_type="application/octet-stream",
                timeout=timeout,
            )
            if not (200 <= st < 300):
                return False, resp
            part_idx += 1

    complete_url = f"{base}/api/v1/shares/{enc_slug}/upload/{enc_file}/complete"
    st, resp = continuo_review._http_json(
        "POST",
        complete_url,
        token=token,
        payload={"parts": part_idx, "size": size, "notify": "defer"},
        timeout=timeout,
    )
    return (200 <= st < 300), resp


def _state_path(cache_root: Path) -> Path:
    return cache_root / "showcase-state.json"


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with contextlib.suppress(Exception):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".showcase-state-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp_name, path)
    finally:
        with contextlib.suppress(OSError):
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)


def _fetch_remote_tracks(cfg: dict[str, str], share_slug: str, *, timeout: float = 30.0) -> dict[str, dict[str, Any]]:
    st, resp = continuo_review._http_json(
        "GET",
        f"{cfg['url']}/api/v1/shares/{urllib.parse.quote(share_slug, safe='')}/tracks",
        token=cfg["token"],
        timeout=timeout,
    )
    if not (200 <= st < 300) or not isinstance(resp, dict):
        return {}
    by_group: dict[str, dict[str, Any]] = {}
    for tr in resp.get("tracks") or []:
        g = str(tr.get("group") or "")
        if g:
            by_group[g] = tr
    return by_group


def _select_passing_after_wav(
    conn: sqlite3.Connection,
    proj: dict[str, Any],
    *,
    cache_root: Path,
    resolve_audio_fn: Callable[[sqlite3.Connection, str], Path | None] | None = None,
) -> tuple[str, Path | None]:
    """Return `(run_uid, wav_path)` for the latest passing Stage a run of `proj`."""
    candidates: list[str] = []
    for uid in (proj.get("last_run_uid"), proj.get("baseline_run_uid")):
        u = str(uid or "").strip()
        if u and u not in candidates:
            candidates.append(u)

    def _find_wav(uid: str) -> Path | None:
        if resolve_audio_fn is not None:
            p = resolve_audio_fn(conn, uid)
            if p and p.is_file() and p.stat().st_size > 0:
                return p
        cand = cache_root / "renders" / f"{uid}.wav"
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
        return None

    for uid in candidates:
        row = conn.execute("SELECT uid, stage, status FROM ci_runs WHERE uid = ?", (uid,)).fetchone()
        if row and row["status"] == "pass" and row["stage"] == "a":
            wav = _find_wav(uid)
            if wav:
                return uid, wav

    # Fallback: baseline_wav_path if recorded and last_status is pass.
    bwav = str(proj.get("baseline_wav_path") or "").strip()
    if bwav:
        p = Path(bwav)
        if p.is_file() and p.stat().st_size > 0:
            return str(proj.get("last_run_uid") or proj.get("baseline_run_uid") or ""), p
    return "", None


def has_pending_updates(
    conn: sqlite3.Connection,
    *,
    share_slug: str = DEFAULT_SHOWCASE_SLUG,
    cache_root: Path | None = None,
) -> bool:
    """Fast local check (<1 ms, zero HTTP) whether any active passing Mix CI project
    has a newer passing Stage a run than last synced to the showcase playlist."""
    croot = cache_root or mix_ci.default_cache_root()
    state = _load_state(_state_path(croot)).get(share_slug)
    synced = state if isinstance(state, dict) else {}
    try:
        rows = conn.execute(
            "SELECT slug, last_run_uid, baseline_run_uid, baseline_wav_path "
            "FROM ci_projects WHERE status = 'active' AND last_status = 'pass'"
        ).fetchall()
    except sqlite3.OperationalError:
        return False
    for r in rows:
        proj = dict(r)
        run_uid, wav = _select_passing_after_wav(conn, proj, cache_root=croot)
        if not run_uid or not wav:
            continue
        prev = synced.get(proj["slug"])
        if not isinstance(prev, dict) or prev.get("after_run_uid") != run_uid:
            return True
    return False


def _safe_lock_token(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", str(value or "").strip()) or "default"


def _full_lock_path(cache_root: Path, share_slug: str) -> Path:
    return cache_root / f"showcase-{_safe_lock_token(share_slug)}.full.lock"


def _project_lock_path(cache_root: Path, share_slug: str, slug: str) -> Path:
    return cache_root / f"showcase-{_safe_lock_token(share_slug)}-proj-{_safe_lock_token(slug)}.lock"


def _state_lock_path(cache_root: Path, share_slug: str) -> Path:
    return cache_root / f"showcase-{_safe_lock_token(share_slug)}.state.lock"


def _try_acquire_nonblocking_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        with contextlib.suppress(OSError):
            fh.close()
        return None


def _release_lock(fh) -> None:
    if fh is None:
        return
    with contextlib.suppress(OSError):
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        fh.close()


def _is_lock_held(path: Path) -> bool:
    if not path.exists():
        return False
    fh = _try_acquire_nonblocking_lock(path)
    if fh is None:
        return True
    _release_lock(fh)
    return False


def is_showcase_sync_running(
    *,
    share_slug: str = DEFAULT_SHOWCASE_SLUG,
    slug: str | None = None,
    cache_root: Path | None = None,
) -> bool:
    """Non-blocking probe whether a showcase-sync covering `slug` (or full share) is already running."""
    croot = cache_root or mix_ci.default_cache_root()
    if _is_lock_held(_full_lock_path(croot, share_slug)):
        return True
    if slug and _is_lock_held(_project_lock_path(croot, share_slug, slug)):
        return True
    return False


def _save_state_entry(cache_root: Path, share_slug: str, slug: str, entry: dict[str, Any]) -> None:
    slock_path = _state_lock_path(cache_root, share_slug)
    slock_path.parent.mkdir(parents=True, exist_ok=True)
    with slock_path.open("a+") as sfh:
        fcntl.flock(sfh.fileno(), fcntl.LOCK_EX)
        try:
            st_path = _state_path(cache_root)
            all_state = _load_state(st_path)
            all_state.setdefault(share_slug, {})[slug] = entry
            _save_state(st_path, all_state)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(sfh.fileno(), fcntl.LOCK_UN)


def sync_mix_ci_showcase(
    conn: sqlite3.Connection,
    *,
    share_slug: str = DEFAULT_SHOWCASE_SLUG,
    title: str = DEFAULT_SHOWCASE_TITLE,
    description: str = DEFAULT_SHOWCASE_DESCRIPTION,
    slugs: list[str] | None = None,
    cfg: dict[str, str] | None = None,
    resolve_audio_fn: Callable[[sqlite3.Connection, str], Path | None] | None = None,
    cache_root: Path | None = None,
    cno_bin: str = "cno",
    use_simq: bool = True,
    force: bool = False,
    dry_run: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Publish or incrementally refresh the Before vs After Mix CI showcase on continuo.fm."""
    c = cfg if cfg is not None else continuo_review.load_config()
    if not dry_run and not continuo_review.is_enabled(c):
        return {
            "ok": False,
            "skipped": "disabled",
            "share_slug": share_slug,
            "synced": [],
            "unchanged": [],
            "pending_red": [],
            "errors": [],
        }

    croot = cache_root or mix_ci.default_cache_root()
    if dry_run:
        return _sync_mix_ci_showcase_locked(
            conn,
            share_slug=share_slug,
            title=title,
            description=description,
            slugs=slugs,
            cfg=c,
            resolve_audio_fn=resolve_audio_fn,
            cache_root=croot,
            cno_bin=cno_bin,
            use_simq=use_simq,
            force=force,
            dry_run=True,
            timeout=timeout,
        )
    croot.mkdir(parents=True, exist_ok=True)
    held_locks: list[Any] = []
    prelocked_slugs: set[str] = set()
    try:
        if not slugs:
            full_fh = _try_acquire_nonblocking_lock(_full_lock_path(croot, share_slug))
            if full_fh is None:
                return {
                    "ok": True,
                    "skipped": "already_running",
                    "share_slug": share_slug,
                    "synced": [],
                    "unchanged": [],
                    "pending_red": [],
                    "errors": [],
                }
            held_locks.append(full_fh)
        else:
            if _is_lock_held(_full_lock_path(croot, share_slug)):
                return {
                    "ok": True,
                    "skipped": "already_running",
                    "share_slug": share_slug,
                    "slugs": list(slugs),
                    "synced": [],
                    "unchanged": [],
                    "pending_red": [],
                    "errors": [],
                }
            for s in sorted({str(x).strip() for x in slugs if str(x).strip()}):
                pfh = _try_acquire_nonblocking_lock(_project_lock_path(croot, share_slug, s))
                if pfh is None:
                    return {
                        "ok": True,
                        "skipped": "already_running",
                        "share_slug": share_slug,
                        "slugs": list(slugs),
                        "synced": [],
                        "unchanged": [],
                        "pending_red": [],
                        "errors": [],
                    }
                held_locks.append(pfh)
                prelocked_slugs.add(s)
        return _sync_mix_ci_showcase_locked(
            conn,
            share_slug=share_slug,
            title=title,
            description=description,
            slugs=slugs,
            cfg=c,
            resolve_audio_fn=resolve_audio_fn,
            cache_root=croot,
            cno_bin=cno_bin,
            use_simq=use_simq,
            force=force,
            dry_run=dry_run,
            timeout=timeout,
            prelocked_slugs=prelocked_slugs,
        )
    finally:
        for fh in reversed(held_locks):
            _release_lock(fh)


def _sync_mix_ci_showcase_locked(
    conn: sqlite3.Connection,
    *,
    share_slug: str,
    title: str,
    description: str,
    slugs: list[str] | None,
    cfg: dict[str, str],
    resolve_audio_fn: Callable[[sqlite3.Connection, str], Path | None] | None,
    cache_root: Path,
    cno_bin: str,
    use_simq: bool,
    force: bool,
    dry_run: bool,
    timeout: float,
    prelocked_slugs: set[str] | None = None,
) -> dict[str, Any]:
    c = cfg
    croot = cache_root
    want = set(slugs) if slugs else None
    rows = conn.execute("SELECT * FROM ci_projects ORDER BY name ASC").fetchall()

    passing: list[dict[str, Any]] = []
    pending_red: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for r in rows:
        proj = dict(r)
        slug = proj["slug"]
        if want is not None and slug not in want:
            continue
        if proj.get("status") != "active":
            skipped.append({"slug": slug, "reason": f"status:{proj.get('status')}"})
            continue
        if proj.get("last_status") != "pass":
            pending_red.append({
                "slug": slug,
                "title": clean_showcase_title(proj.get("name", ""), proj.get("stage_a_region", "")),
                "last_status": proj.get("last_status") or "never",
                "summary": proj.get("last_summary") or "",
            })
            continue
        run_uid, after_wav = _select_passing_after_wav(
            conn, proj, cache_root=croot, resolve_audio_fn=resolve_audio_fn,
        )
        if not run_uid or not after_wav:
            skipped.append({"slug": slug, "reason": "no_passing_stage_a_wav"})
            continue
        proj["_after_run_uid"] = run_uid
        proj["_after_wav"] = after_wav
        proj["_showcase_title"] = clean_showcase_title(proj.get("name", ""), proj.get("stage_a_region", ""))
        passing.append(proj)

    passing.sort(key=lambda p: p["_showcase_title"].lower())

    user_slug = os.environ.get("BOARD_CONTINUO_USER", "").strip().strip("/")
    base_url = c.get("url", continuo_review.DEFAULT_CONTINUO_URL).rstrip("/")
    share_url = f"{base_url}/{user_slug}/{share_slug}" if user_slug else f"{base_url}/{share_slug}"
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "share_slug": share_slug,
            "url": share_url,
            "passing": [
                {
                    "slug": p["slug"],
                    "title": p["_showcase_title"],
                    "run_uid": p["_after_run_uid"],
                    "after_wav": str(p["_after_wav"]),
                }
                for p in passing
            ],
            "pending_red": pending_red,
            "skipped": skipped,
        }

    ensured = ensure_showcase_share(
        c, share_slug=share_slug, title=title, description=description, is_public=True, timeout=min(timeout, 30.0),
    )
    if not ensured.get("ok"):
        return {
            "ok": False,
            "share_slug": share_slug,
            "error": ensured,
            "synced": [],
            "unchanged": [],
            "pending_red": pending_red,
            "errors": [ensured],
        }
    share_url = str(ensured.get("url") or share_url)

    remote_tracks = _fetch_remote_tracks(c, share_slug, timeout=min(timeout, 30.0))
    st_path = _state_path(croot)
    all_state = _load_state(st_path)
    share_state: dict[str, Any] = all_state.setdefault(share_slug, {})

    synced: list[dict[str, Any]] = []
    unchanged: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    already_locked = prelocked_slugs or set()
    for proj in passing:
        slug = proj["slug"]
        track_title = proj["_showcase_title"]
        run_uid = proj["_after_run_uid"]
        after_wav: Path = proj["_after_wav"]
        before_fname = f"{track_title} T1 (Before).flac"
        after_fname = f"{track_title} T2 (After).flac"

        proj_lock_fh = None
        if slug not in already_locked:
            proj_lock_fh = _try_acquire_nonblocking_lock(_project_lock_path(croot, share_slug, slug))
            if proj_lock_fh is None:
                skipped.append({"slug": slug, "reason": "already_running"})
                continue

        try:
            prev = share_state.get(slug) if isinstance(share_state.get(slug), dict) else {}
            remote_group = remote_tracks.get(track_title) or {}
            remote_labels = {
                str(tk.get("label") or ""): tk
                for tk in (remote_group.get("takes") or [])
            }
            has_remote_before = "Before" in remote_labels
            has_remote_after = "After" in remote_labels

            proj_path, proj_sha = _resolve_existing_project_file(proj, croot)
            if not proj_path or not proj_path.is_file():
                errors.append({"slug": slug, "title": track_title, "error": "cached project file missing"})
                continue

            if (
                not force
                and has_remote_before
                and has_remote_after
                and prev.get("after_run_uid") == run_uid
                and (not proj_sha or prev.get("project_sha") == proj_sha)
            ):
                unchanged.append({"slug": slug, "title": track_title, "run_uid": run_uid})
                continue

            after_stats = measure_loudness(after_wav)
            prev_target = float(prev["target_lufs"]) if prev.get("target_lufs") is not None else None
            reuse_trim = (prev_target - after_stats["lufs"]) if prev_target is not None else 0.0
            can_reuse_before = (
                not force
                and has_remote_before
                and prev.get("project_sha") == proj_sha
                and prev_target is not None
                and abs(reuse_trim) <= LUFS_REUSE_TOLERANCE_DB
                and (after_stats["true_peak_dbtp"] + reuse_trim) <= MAX_TRUE_PEAK_DBTP
            )

            with tempfile.TemporaryDirectory(prefix=f"cno-showcase-{slug}-") as td:
                tdir = Path(td)
                uploaded_files: list[str] = []

                if can_reuse_before:
                    after_flac = tdir / after_fname
                    # Match exact target_lufs already uploaded for Before so toggling stays level-matched.
                    encode_gain_flac(after_wav, after_flac, gain_db=reuse_trim)
                    ok_a, resp_a = upload_share_file(c, share_slug, after_fname, after_flac, timeout=timeout)
                    if not ok_a:
                        raise RuntimeError(f"upload After failed: {resp_a}")
                    uploaded_files.append(after_fname)
                    target_lufs = round(prev_target, 2)
                    before_raw_lufs = prev.get("before_raw_lufs")
                    before_gain_db = prev.get("before_gain_db", 0.0)
                    after_gain_db = round(reuse_trim, 3)
                    before_dur = prev.get("duration_s", after_stats["duration_s"])
                else:
                    raw_wav = tdir / "raw-before.wav"
                    render_raw_before(proj, proj_path, raw_wav, cno_bin=cno_bin, use_simq=use_simq)
                    before_stats = measure_loudness(raw_wav)
                    before_gain_db, after_gain_db, target_lufs = compute_level_match_gains(
                        before_stats["lufs"],
                        before_stats["true_peak_dbtp"],
                        after_stats["lufs"],
                        after_stats["true_peak_dbtp"],
                    )
                    before_flac = tdir / before_fname
                    after_flac = tdir / after_fname
                    encode_gain_flac(raw_wav, before_flac, gain_db=before_gain_db)
                    # Free raw WAV right away before encoding After.
                    with contextlib.suppress(OSError):
                        raw_wav.unlink()
                    encode_gain_flac(after_wav, after_flac, gain_db=after_gain_db)

                    ok_b, resp_b = upload_share_file(c, share_slug, before_fname, before_flac, timeout=timeout)
                    if not ok_b:
                        raise RuntimeError(f"upload Before failed: {resp_b}")
                    uploaded_files.append(before_fname)

                    ok_a, resp_a = upload_share_file(c, share_slug, after_fname, after_flac, timeout=timeout)
                    if not ok_a:
                        raise RuntimeError(f"upload After failed: {resp_a}")
                    uploaded_files.append(after_fname)

                    before_raw_lufs = round(before_stats["lufs"], 2)
                    before_dur = round(before_stats["duration_s"], 2)

            entry = {
                "slug": slug,
                "title": track_title,
                "after_run_uid": run_uid,
                "project_sha": proj_sha,
                "before_file": before_fname,
                "after_file": after_fname,
                "before_raw_lufs": before_raw_lufs,
                "after_raw_lufs": round(after_stats["lufs"], 2),
                "target_lufs": target_lufs,
                "before_gain_db": before_gain_db,
                "after_gain_db": after_gain_db,
                "duration_s": round(after_stats["duration_s"], 2),
                "before_duration_s": before_dur,
                "uploaded": uploaded_files,
                "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            share_state[slug] = entry
            _save_state_entry(croot, share_slug, slug, entry)
            synced.append(entry)
        except Exception as exc:
            errors.append({"slug": slug, "title": track_title, "error": str(exc)})
        finally:
            _release_lock(proj_lock_fh)

    # Keep playlist order deterministic (alphabetical by clean musical track title).
    desired_order = [p["_showcase_title"] for p in passing]
    if desired_order and (synced or force):
        continuo_review._http_json(
            "PUT",
            f"{c['url']}/api/v1/shares/{urllib.parse.quote(share_slug, safe='')}/order",
            token=c["token"],
            payload={"order": desired_order},
            timeout=min(timeout, 30.0),
        )

    return {
        "ok": len(errors) == 0,
        "share_slug": share_slug,
        "url": share_url,
        "included_count": len(passing) - len(errors),
        "synced": synced,
        "unchanged": unchanged,
        "pending_red": pending_red,
        "skipped": skipped,
        "errors": errors,
    }
