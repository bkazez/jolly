"""Kubernetes-style node capabilities and workload selector matching.

Each host/runner advertises a compact `capabilities` dict:
  {
    "os": "macos" | "linux" | ...,
    "arch": "arm64" | "x86_64" | ...,
    "plugins": ["AU: ...", "VST3: ...", ...],
    "labels": {"os": "macos", "arch": "arm64", "gpu": "mps", ...},
  }

Each workload/project declares or derives requirements:
  {
    "plugins": ["VST3: EQuilibrium", ...],
    "labels": {"os": "macos", "gpu": "mps", ...},
  }

`node_satisfies(node_caps, requirements)` decides whether a candidate node can
run the workload and lists every missing capability when it cannot.
"""
from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

THIRD_PARTY_PREFIXES = ("VST3", "AU", "AAX", "CLAP")
_PLUGIN_ID_RE = re.compile(r"^\s*(VST3|AU|AAX|CLAP)\s*:\s*(.+?)\s*$", re.I)

# Missing-plugin runtime errors emitted by cno (e.g. `no VST3 called "EQuilibrium"`).
_MISSING_PLUGIN_PATTERNS = (
    re.compile(r'\bno\s+(VST3|AU|AAX|CLAP)\s+called\s+["\']([^"\'\r\n]+?)["\']', re.I),
    re.compile(r'\bno\s+(VST3|AU|AAX|CLAP)\s+called\s+([^"\'\r\n.;,)\]]+?)(?:[.;,)\]]|\s*$)', re.I),
    re.compile(r'\bcannot\s+load\s+(VST3|AU|AAX|CLAP)\s*:?\s*["\']([^"\'\r\n]+?)["\']', re.I),
    re.compile(r'\bcannot\s+load\s+(VST3|AU|AAX|CLAP)\s*:?\s*([^"\'\r\n.;,)\]]+?)(?:[.;,)\]]|\s*$)', re.I),
    re.compile(r'\b(VST3|AU|AAX|CLAP)\s+plugin\s+["\']?([^"\'\r\n]+?)["\']?\s+not\s+(?:found|available)\b', re.I),
    re.compile(r'\b(VST3|AU|AAX|CLAP)\s+["\']([^"\'\r\n]+?)["\']\s+(?:is\s+)?not\s+(?:found|available|installed)\b', re.I),
)
_GENERIC_MISSING_PLUGIN_RE = re.compile(
    r"\bno\s+(?:VST3|AU|AAX|CLAP)\s+called\b|\bcannot\s+load\s+(?:VST3|AU|AAX|CLAP)\b|\b(?:VST3|AU|AAX|CLAP)\s+plugin\b.*\bnot\s+(?:found|available)\b",
    re.I,
)

# In-process caches so repeated host_state/routing reads cost ~0ms.
_PLUGINS_JSON_CACHE: dict[str, tuple[int, int, tuple[str, ...], frozenset[str]]] = {}
_BUNDLE_SCAN_CACHE: dict[tuple[str, ...], tuple[float, tuple[str, ...]]] = {}
_BUNDLE_SCAN_TTL_SEC = 30.0


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_os(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if s in ("darwin", "macos", "osx", "mac"):
        return "macos"
    if s.startswith("linux"):
        return "linux"
    if s in ("win32", "windows", "win"):
        return "windows"
    return s


def normalize_arch(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if s in ("arm64", "aarch64"):
        return "arm64"
    if s in ("x86_64", "amd64", "x64"):
        return "x86_64"
    return s


def normalize_plugin_id(raw: Any) -> str:
    """Canonicalize a third-party plugin ID ('VST3: Name', 'AU: Name', 'AAX: Name', 'CLAP: Name')."""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = _PLUGIN_ID_RE.match(s)
    if not m:
        return ""
    fmt = m.group(1).upper()
    name = m.group(2).strip()
    # Unwrap accidental double prefix like "VST3: VST3: EQuilibrium"
    inner = _PLUGIN_ID_RE.match(name)
    if inner:
        fmt = inner.group(1).upper()
        name = inner.group(2).strip()
    return f"{fmt}: {name}" if name else ""


def _parse_plugins_json(path: Path) -> tuple[tuple[str, ...], frozenset[str]]:
    """Read third-party plugin IDs from ~/.cno/plugins.json, cached by (mtime_ns, size)."""
    key = str(path)
    try:
        st = path.stat()
    except OSError:
        return (), frozenset()
    cached = _PLUGINS_JSON_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2], cached[3]
    found: set[str] = set()
    refused: set[str] = set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (), frozenset()
    entries = data.items() if isinstance(data, dict) else enumerate(data) if isinstance(data, list) else ()
    for raw_k, val in entries:
        verdict = ""
        cand_id = ""
        if isinstance(val, dict):
            verdict = str(val.get("verdict") or "").strip().lower()
            cand_id = str(val.get("id") or "").strip()
            if not cand_id and isinstance(raw_k, str):
                cand_id = raw_k.split("|", 1)[0].strip()
        elif isinstance(val, str):
            cand_id = val.strip()
        elif isinstance(raw_k, str):
            cand_id = raw_k.split("|", 1)[0].strip()
        pid = normalize_plugin_id(cand_id)
        if not pid:
            continue
        if verdict == "refused":
            refused.add(pid.lower())
        else:
            found.add(pid)
    sorted_found = tuple(sorted(found, key=lambda x: (x.lower(), x)))
    frozen_refused = frozenset(refused)
    _PLUGINS_JSON_CACHE[key] = (st.st_mtime_ns, st.st_size, sorted_found, frozen_refused)
    return sorted_found, frozen_refused


def _default_plugin_bundle_dirs(os_name: str) -> list[tuple[str, Path, str]]:
    home = Path.home()
    if os_name == "macos":
        return [
            ("VST3", Path("/Library/Audio/Plug-Ins/VST3"), ".vst3"),
            ("VST3", home / "Library/Audio/Plug-Ins/VST3", ".vst3"),
            ("AU", Path("/Library/Audio/Plug-Ins/Components"), ".component"),
            ("AU", home / "Library/Audio/Plug-Ins/Components", ".component"),
            ("CLAP", Path("/Library/Audio/Plug-Ins/CLAP"), ".clap"),
            ("CLAP", home / "Library/Audio/Plug-Ins/CLAP", ".clap"),
            ("AAX", Path("/Library/Application Support/Avid/Audio/Plug-Ins"), ".aaxplugin"),
        ]
    if os_name == "linux":
        return [
            ("VST3", Path("/usr/lib/vst3"), ".vst3"),
            ("VST3", Path("/usr/local/lib/vst3"), ".vst3"),
            ("VST3", home / ".vst3", ".vst3"),
            ("CLAP", Path("/usr/lib/clap"), ".clap"),
            ("CLAP", Path("/usr/local/lib/clap"), ".clap"),
            ("CLAP", home / ".clap", ".clap"),
        ]
    return []


def _scan_bundle_dirs(os_name: str) -> tuple[str, ...]:
    """Fast shallow directory listing (depth <= 2, no plugin loading) of OS plugin bundle dirs."""
    specs = _default_plugin_bundle_dirs(os_name)
    cache_key = tuple(f"{fmt}:{p}" for fmt, p, _ in specs)
    now = time.monotonic()
    cached = _BUNDLE_SCAN_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _BUNDLE_SCAN_TTL_SEC:
        return cached[1]
    found: set[str] = set()
    for fmt, root, ext in specs:
        if not root.is_dir():
            continue
        ext_low = ext.lower()
        with contextlib.suppress(OSError):
            with os.scandir(root) as it:
                for ent in it:
                    name = ent.name
                    if name.startswith("."):
                        continue
                    if name.lower().endswith(ext_low):
                        stem = name[: -len(ext_low)].strip()
                        if stem:
                            found.add(f"{fmt}: {stem}")
                    elif ent.is_dir(follow_symlinks=True):
                        # Vendor subfolder (e.g. /Library/Audio/Plug-Ins/VST3/Flux/*.vst3)
                        with contextlib.suppress(OSError):
                            with os.scandir(ent.path) as sub_it:
                                for sub in sub_it:
                                    sname = sub.name
                                    if not sname.startswith(".") and sname.lower().endswith(ext_low):
                                        stem = sname[: -len(ext_low)].strip()
                                        if stem:
                                            found.add(f"{fmt}: {stem}")
    out = tuple(sorted(found, key=lambda x: (x.lower(), x)))
    _BUNDLE_SCAN_CACHE[cache_key] = (now, out)
    return out


def read_installed_plugins(
    plugins_json_path: Path | str | None = None,
    *,
    include_bundle_dirs: bool = True,
    os_name: str = "",
) -> list[str]:
    """Fast list of installed third-party plugins from ~/.cno/plugins.json (+ optional bundle dirs)."""
    eff_os = normalize_os(os_name) or normalize_os(sys.platform)
    env_p = os.environ.get("CNO_PLUGINS_JSON", "").strip()
    explicit_path = plugins_json_path is not None or bool(env_p)
    p = Path(plugins_json_path or env_p or "~/.cno/plugins.json").expanduser()
    json_plugins, refused = _parse_plugins_json(p)
    merged: dict[str, str] = {}
    for pid in json_plugins:
        merged[pid.lower()] = pid
    if include_bundle_dirs and not explicit_path:
        for pid in _scan_bundle_dirs(eff_os):
            low = pid.lower()
            if low not in refused and low not in merged:
                merged[low] = pid
    return sorted(merged.values(), key=lambda x: (x.lower(), x))


def _normalize_label_val(key: str, val: Any) -> str:
    k = key.strip().lower()
    if isinstance(val, bool):
        return "true" if val else "false"
    s = str(val or "").strip()
    if k == "os":
        return normalize_os(s)
    if k == "arch":
        return normalize_arch(s)
    return s.lower()


def normalize_node_capabilities(
    raw_caps: dict[str, Any] | None = None,
    *,
    host: str = "",
    host_load: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize any node's capability payload into canonical {os, arch, plugins, labels}."""
    src = raw_caps if isinstance(raw_caps, dict) else {}
    hl = host_load if isinstance(host_load, dict) else {}
    hlow = (host or "").strip().lower()

    os_val = normalize_os(src.get("os") or (src.get("labels") or {}).get("os") or hl.get("os"))
    if not os_val:
        if hlow == "ops" or hlow.startswith("ops-") or str(hl.get("role") or "").lower() == "cloud_worker":
            os_val = "linux"
        elif hlow:
            os_val = "macos"

    arch_raw = src.get("arch") or (src.get("labels") or {}).get("arch") or hl.get("arch") or ""
    if "/" in str(arch_raw):
        parts = [p.strip() for p in str(arch_raw).split("/", 1)]
        if not os_val and parts[0]:
            os_val = normalize_os(parts[0])
        arch_raw = parts[1] if len(parts) > 1 else ""
    arch_val = normalize_arch(arch_raw) or "arm64"

    raw_plugins = src.get("plugins")
    plugins_map: dict[str, str] = {}
    if isinstance(raw_plugins, (list, tuple, set)):
        for item in raw_plugins:
            pid = normalize_plugin_id(item)
            if pid:
                plugins_map[pid.lower()] = pid
    plugins_list = sorted(plugins_map.values(), key=lambda x: (x.lower(), x))

    labels: dict[str, str] = {}
    raw_labels = src.get("labels")
    if isinstance(raw_labels, dict):
        for k, v in raw_labels.items():
            ks = str(k or "").strip().lower()
            if ks and v is not None and str(v).strip() != "":
                labels[ks] = _normalize_label_val(ks, v)
    # Also promote direct hardware keys (e.g. gpu, xcode, resolve) if placed at top level.
    for extra_k in ("gpu", "xcode", "resolve", "coreaudio", "iterm2"):
        if extra_k in src and extra_k not in labels and src[extra_k] is not None and str(src[extra_k]).strip() != "":
            labels[extra_k] = _normalize_label_val(extra_k, src[extra_k])
    if os_val:
        labels["os"] = os_val
    if arch_val:
        labels["arch"] = arch_val

    return {
        "os": os_val,
        "arch": arch_val,
        "plugins": plugins_list,
        "labels": labels,
    }


def collect_local_capabilities(
    *,
    plugins_json_path: Path | str | None = None,
    include_bundle_dirs: bool = True,
) -> dict[str, Any]:
    """Collect this host's compact k8s-style capabilities fast (zero slow rescans)."""
    override_raw = os.environ.get("BOARD_HOST_CAPABILITIES_JSON")
    if override_raw is not None and override_raw.strip():
        raw = override_raw.strip()
        try:
            parsed = json.loads(raw) if raw.startswith("{") else json.loads(Path(raw).expanduser().read_text())
            if isinstance(parsed, dict):
                return normalize_node_capabilities(parsed)
        except (OSError, ValueError):
            pass

    os_name = normalize_os(sys.platform)
    arch_name = normalize_arch(platform.machine()) or "arm64"
    env_p = os.environ.get("CNO_PLUGINS_JSON", "").strip()
    if os.environ.get("BOARD_NO_OS_SCAN") == "1" and plugins_json_path is None and not env_p:
        return {
            "os": os_name,
            "arch": arch_name,
            "plugins": [],
            "labels": {"os": os_name, "arch": arch_name},
        }

    plugins = read_installed_plugins(
        plugins_json_path=plugins_json_path,
        include_bundle_dirs=include_bundle_dirs,
        os_name=os_name,
    )
    labels: dict[str, str] = {"os": os_name, "arch": arch_name}
    if os_name == "macos":
        labels["coreaudio"] = "true"
        if arch_name == "arm64":
            labels["gpu"] = "mps"
        if os.path.exists("/Applications/Xcode.app") or os.path.exists("/Library/Developer/CommandLineTools"):
            labels["xcode"] = "true"
        if os.path.exists("/Applications/DaVinci Resolve/DaVinci Resolve.app"):
            labels["resolve"] = "true"
        if os.path.exists("/Applications/iTerm.app"):
            labels["iterm2"] = "true"
    elif os_name == "linux":
        if os.path.exists("/dev/nvidia0"):
            labels["gpu"] = "cuda"

    return {
        "os": os_name,
        "arch": arch_name,
        "plugins": plugins,
        "labels": labels,
    }


def ops_worker_capabilities(ops_worker: dict[str, Any] | None = None) -> dict[str, Any]:
    """Derive/read capabilities for ops-cno-worker from its live status payload (defaulting cleanly)."""
    ow = ops_worker if isinstance(ops_worker, dict) else {}
    ops_raw = ow.get("ops") if isinstance(ow.get("ops"), dict) else {}
    ops_specs = ow.get("ops_specs") if isinstance(ow.get("ops_specs"), dict) else {}
    base_caps = (
        ops_raw.get("capabilities")
        if isinstance(ops_raw.get("capabilities"), dict)
        else (ow.get("capabilities") if isinstance(ow.get("capabilities"), dict) else {})
    )
    merged: dict[str, Any] = dict(base_caps)
    if "os" not in merged and "arch" not in merged:
        arch_spec = str(ops_raw.get("arch") or ops_specs.get("arch") or "linux/arm64")
        if "/" in arch_spec:
            p_os, p_arch = arch_spec.split("/", 1)
            merged["os"] = p_os
            merged["arch"] = p_arch
        else:
            merged["os"] = "linux"
            merged["arch"] = arch_spec
    if "os" not in merged:
        merged["os"] = "linux"
    if "arch" not in merged:
        merged["arch"] = "arm64"
    if "plugins" not in merged:
        for src in (ops_raw, ow):
            if isinstance(src.get("plugins"), (list, tuple)):
                merged["plugins"] = list(src["plugins"])
                break
        else:
            merged["plugins"] = []
    if "labels" not in merged:
        for src in (ops_raw, ow):
            if isinstance(src.get("labels"), dict):
                merged["labels"] = dict(src["labels"])
                break
    return normalize_node_capabilities(merged, host="ops-cno-worker")


def extract_cno_required_plugins(project_path: Path | str | None, *, sequence: str = "") -> list[str]:
    """Read active (unbypassed, non-muted) third-party plugins from a .cno SQLite database.

    Safely returns [] if the file does not exist or is not a valid SQLite database.
    """
    if not project_path:
        return []
    p = Path(project_path)
    if not p.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return []
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "fx" not in tables:
            return []
        fx_cols = {r[1] for r in conn.execute("PRAGMA table_info(fx)").fetchall()}
        if "plugin" not in fx_cols:
            return []
        has_bypass = "bypass" in fx_cols
        has_owner = "owner_kind" in fx_cols and "owner_id" in fx_cols

        active_seq_ids: set[str] | None = None
        seq_clean = (sequence or "").strip()
        if seq_clean and "sequence" in tables and has_owner:
            seq_cols = {r[1] for r in conn.execute("PRAGMA table_info(sequence)").fetchall()}
            has_through = "through" in seq_cols
            s_row = conn.execute(
                f"SELECT id{', through' if has_through else ', NULL'} FROM sequence WHERE name = ? LIMIT 1",
                (seq_clean,),
            ).fetchone()
            if s_row:
                active_seq_ids = set()
                queue: list[str] = [str(s_row[0])]
                if s_row[1]:
                    ref_r = conn.execute("SELECT id FROM sequence WHERE name = ? LIMIT 1", (str(s_row[1]),)).fetchone()
                    if ref_r:
                        queue.append(str(ref_r[0]))
                while queue:
                    sid = queue.pop(0)
                    if sid in active_seq_ids:
                        continue
                    active_seq_ids.add(sid)
                    if has_through:
                        tr = conn.execute("SELECT through FROM sequence WHERE id = ?", (sid,)).fetchone()
                        if tr and tr[0]:
                            r2 = conn.execute("SELECT id FROM sequence WHERE name = ? LIMIT 1", (str(tr[0]),)).fetchone()
                            if r2:
                                queue.append(str(r2[0]))
                    if "embed" in tables:
                        with contextlib.suppress(sqlite3.OperationalError):
                            for (emb_name,) in conn.execute("SELECT of_sequence FROM embed WHERE sequence_id = ?", (sid,)).fetchall():
                                if emb_name:
                                    r2 = conn.execute("SELECT id FROM sequence WHERE name = ? LIMIT 1", (str(emb_name),)).fetchone()
                                    if r2:
                                        queue.append(str(r2[0]))
                    if "item" in tables and "track" in tables:
                        with contextlib.suppress(sqlite3.OperationalError):
                            for (ref_name,) in conn.execute(
                                "SELECT DISTINCT i.ref_sequence FROM item i JOIN track t ON t.id = i.track_id WHERE t.sequence_id = ? AND i.ref_sequence IS NOT NULL",
                                (sid,),
                            ).fetchall():
                                if ref_name:
                                    r2 = conn.execute("SELECT id FROM sequence WHERE name = ? LIMIT 1", (str(ref_name),)).fetchone()
                                    if r2:
                                        queue.append(str(r2[0]))

        bypass_expr = "COALESCE(f.bypass, 0) = 0" if has_bypass else "1=1"
        if not has_owner:
            rows = conn.execute(f"SELECT DISTINCT f.plugin FROM fx f WHERE {bypass_expr}").fetchall()
            plugins_raw = [r[0] for r in rows]
        else:
            has_track = "track" in tables
            has_master = "master" in tables
            has_scene_track = "scene_track" in tables and "scene" in tables
            has_scene_master = "scene_master" in tables and "scene" in tables
            track_cols = {r[1] for r in conn.execute("PRAGMA table_info(track)").fetchall()} if has_track else set()
            st_cols = {r[1] for r in conn.execute("PRAGMA table_info(scene_track)").fetchall()} if has_scene_track else set()

            joins: list[str] = []
            mute_clauses: list[str] = []
            seq_exprs: list[str] = []
            if has_track:
                joins.append("LEFT JOIN track t ON f.owner_kind = 'track' AND t.id = f.owner_id")
                if "mute" in track_cols:
                    mute_clauses.append("NOT (f.owner_kind = 'track' AND COALESCE(t.mute, 0) != 0)")
                if "sequence_id" in track_cols:
                    seq_exprs.append("t.sequence_id")
            if has_master:
                joins.append("LEFT JOIN master m ON f.owner_kind = 'master' AND m.id = f.owner_id")
                seq_exprs.append("m.sequence_id")
            if has_scene_track:
                joins.append("LEFT JOIN scene_track st ON f.owner_kind = 'scene_track' AND st.id = f.owner_id")
                joins.append("LEFT JOIN scene sc1 ON sc1.id = st.scene_id")
                if "mute" in st_cols:
                    mute_clauses.append("NOT (f.owner_kind = 'scene_track' AND COALESCE(st.mute, 0) != 0)")
                seq_exprs.append("sc1.sequence_id")
            if has_scene_master:
                joins.append("LEFT JOIN scene_master sm ON f.owner_kind = 'scene_master' AND sm.id = f.owner_id")
                joins.append("LEFT JOIN scene sc2 ON sc2.id = sm.scene_id")
                seq_exprs.append("sc2.sequence_id")

            where_parts = [bypass_expr] + mute_clauses
            seq_sel = f"COALESCE({', '.join(seq_exprs)})" if seq_exprs else "NULL"
            sql = f"SELECT f.plugin, f.owner_kind, {seq_sel} AS seq_id FROM fx f {' '.join(joins)} WHERE {' AND '.join(where_parts)}"
            plugins_raw = []
            for plugin, owner_kind, seq_id in conn.execute(sql).fetchall():
                if active_seq_ids is not None:
                    # Document-level master (master.sequence_id IS NULL) applies to every sequence.
                    if owner_kind == "master" and seq_id is None:
                        pass
                    elif seq_id is not None and str(seq_id) not in active_seq_ids:
                        continue
                plugins_raw.append(plugin)

        found: dict[str, str] = {}
        for raw_p in plugins_raw:
            pid = normalize_plugin_id(raw_p)
            if pid:
                found[pid.lower()] = pid
        return sorted(found.values(), key=lambda x: (x.lower(), x))
    except sqlite3.Error:
        return []
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def _parse_selector_token(token: str, plugins_out: dict[str, str], labels_out: dict[str, str]) -> None:
    s = (token or "").strip()
    if not s:
        return
    if s.lower().startswith("plugin:"):
        pid = normalize_plugin_id(s[7:])
        if pid:
            plugins_out[pid.lower()] = pid
        return
    pid = normalize_plugin_id(s)
    if pid:
        plugins_out[pid.lower()] = pid
        return
    if "=" in s:
        k, v = s.split("=", 1)
    elif ":" in s:
        k, v = s.split(":", 1)
    else:
        k, v = s, "true"
    ks = k.strip().lower()
    vs = v.strip()
    if ks and vs:
        labels_out[ks] = _normalize_label_val(ks, vs)


def normalize_requirements(raw: Any = None) -> dict[str, Any]:
    """Normalize any requirement/selector spec into {'plugins': [...], 'labels': {...}}."""
    plugins_map: dict[str, str] = {}
    labels: dict[str, str] = {}

    def _ingest(obj: Any) -> None:
        if not obj:
            return
        if isinstance(obj, str):
            s = obj.strip()
            if s.startswith(("{", "[")):
                with contextlib.suppress(ValueError):
                    _ingest(json.loads(s))
                    return
            _parse_selector_token(s, plugins_map, labels)
            return
        if isinstance(obj, (list, tuple, set)):
            for item in obj:
                _ingest(item)
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                ks = str(k or "").strip().lower()
                if not ks or v is None:
                    continue
                if ks in ("plugins", "required_plugins"):
                    if isinstance(v, str):
                        for part in v.split(","):
                            pid = normalize_plugin_id(part)
                            if pid:
                                plugins_map[pid.lower()] = pid
                    elif isinstance(v, (list, tuple, set)):
                        for part in v:
                            pid = normalize_plugin_id(part)
                            if pid:
                                plugins_map[pid.lower()] = pid
                elif ks == "labels" and isinstance(v, dict):
                    for lk, lv in v.items():
                        lks = str(lk or "").strip().lower()
                        if lks and lv is not None and str(lv).strip() != "":
                            labels[lks] = _normalize_label_val(lks, lv)
                elif ks in ("macos_only", "requires_macos"):
                    if v:
                        labels["os"] = "macos"
                elif ks in ("requires", "node_selector", "requires_capabilities"):
                    _ingest(v)
                else:
                    if str(v).strip() != "":
                        labels[ks] = _normalize_label_val(ks, v)

    _ingest(raw)
    return {
        "plugins": sorted(plugins_map.values(), key=lambda x: (x.lower(), x)),
        "labels": labels,
    }


def merge_requirements(*reqs: Any) -> dict[str, Any]:
    plugins_map: dict[str, str] = {}
    labels: dict[str, str] = {}
    for r in reqs:
        nr = normalize_requirements(r)
        for p in nr["plugins"]:
            plugins_map[p.lower()] = p
        labels.update(nr["labels"])
    return {
        "plugins": sorted(plugins_map.values(), key=lambda x: (x.lower(), x)),
        "labels": labels,
    }


def project_requirements(
    proj: dict[str, Any],
    *,
    project_path: Path | str | None = None,
    sequence: str = "",
) -> dict[str, Any]:
    """Compute full workload requirements for a Mix CI project from config + .cno SQLite."""
    parts: list[Any] = []
    if isinstance(proj, dict):
        for key in ("node_selector", "node_selector_json", "requires", "requires_capabilities"):
            val = proj.get(key)
            if val:
                parts.append(val)
        if proj.get("required_plugins"):
            parts.append({"plugins": proj["required_plugins"]})
        # Backward-compatible alias for older configs setting macos_only/requires_macos
        if proj.get("macos_only") or proj.get("requires_macos"):
            parts.append({"labels": {"os": "macos"}})
    if project_path is not None:
        cno_plugins = extract_cno_required_plugins(project_path, sequence=sequence)
        if cno_plugins:
            parts.append({"plugins": cno_plugins})
    return merge_requirements(*parts)


def parse_missing_plugin_error(output: str) -> tuple[bool, str]:
    """Detect a missing-plugin runtime failure in cno stdout/stderr and extract the plugin ID if present."""
    txt = output or ""
    if not txt:
        return False, ""
    for pat in _MISSING_PLUGIN_PATTERNS:
        m = pat.search(txt)
        if m:
            fmt = m.group(1).upper()
            name = m.group(2).strip().strip("\"'")
            pid = normalize_plugin_id(f"{fmt}: {name}")
            return True, pid
    if _GENERIC_MISSING_PLUGIN_RE.search(txt):
        return True, ""
    return False, ""


def _safe_key(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", (s or "").strip()) or "_"


def host_capability_miss_path(cache_root: Path, runner_id: str, slug: str) -> Path:
    return cache_root / "capability-misses" / _safe_key(runner_id) / f"{_safe_key(slug)}.json"


def record_host_capability_miss(
    cache_root: Path,
    runner_id: str,
    slug: str,
    *,
    plugin: str = "",
    detail: str = "",
    advertised_plugins: list[str] | None = None,
) -> Path:
    """Record a runner-scoped missing-plugin failure (never a global OS stamp)."""
    p = host_capability_miss_path(cache_root, runner_id, slug)
    existing = load_host_capability_miss(cache_root, runner_id, slug) or {}
    plugins_map: dict[str, str] = {}
    for prev in existing.get("plugins") or []:
        pid = normalize_plugin_id(prev)
        if pid:
            plugins_map[pid.lower()] = pid
    pid_new = normalize_plugin_id(plugin)
    if pid_new:
        plugins_map[pid_new.lower()] = pid_new
    adv = sorted({normalize_plugin_id(x) for x in (advertised_plugins or []) if normalize_plugin_id(x)})
    rec = {
        "runner_id": str(runner_id),
        "slug": str(slug),
        "plugins": sorted(plugins_map.values(), key=lambda x: (x.lower(), x)),
        "advertised_plugins": adv,
        "detail": (detail or "")[:240],
        "updated_at": _now_utc(),
    }
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
    return p


def load_host_capability_miss(cache_root: Path | None, runner_id: str, slug: str) -> dict[str, Any] | None:
    if cache_root is None or not runner_id or not slug:
        return None
    p = host_capability_miss_path(cache_root, runner_id, slug)
    if not p.is_file():
        return None
    try:
        parsed = json.loads(p.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def clear_host_capability_miss(cache_root: Path | None, runner_id: str, slug: str) -> None:
    if cache_root is None or not runner_id or not slug:
        return
    p = host_capability_miss_path(cache_root, runner_id, slug)
    with contextlib.suppress(OSError):
        if p.exists():
            p.unlink()


def node_satisfies(
    node_caps: dict[str, Any] | None,
    requirements: Any,
    *,
    runner_id: str = "",
    cache_root: Path | None = None,
    slug: str = "",
) -> tuple[bool, list[str]]:
    """Return (ok, missing_reasons) matching a node's capabilities against workload requirements."""
    caps = normalize_node_capabilities(node_caps, host=runner_id)
    reqs = normalize_requirements(requirements)
    missing: list[str] = []
    seen_missing: set[str] = set()

    def _add_missing(reason: str) -> None:
        k = reason.lower()
        if k not in seen_missing:
            seen_missing.add(k)
            missing.append(reason)

    # 1. Label selectors (os, arch, gpu, xcode, resolve, custom hardware labels)
    node_labels = caps.get("labels") or {}
    for k, want in sorted(reqs["labels"].items()):
        have = node_labels.get(k)
        if have is None and k in ("os", "arch"):
            have = caps.get(k)
        if have is None or _normalize_label_val(k, have) != _normalize_label_val(k, want):
            _add_missing(f"{k}:{want}")

    # 2. Required third-party plugins
    avail_plugins = {p.lower() for p in (caps.get("plugins") or [])}
    for req_p in reqs["plugins"]:
        if req_p.lower() not in avail_plugins:
            _add_missing(f"plugin:{req_p}")

    # 3. Host-scoped runtime capability misses (auto-heals once the host advertises the plugin)
    miss = load_host_capability_miss(cache_root, runner_id, slug) if (cache_root and runner_id and slug) else None
    if miss:
        miss_plugins = [normalize_plugin_id(x) for x in (miss.get("plugins") or []) if normalize_plugin_id(x)]
        if miss_plugins:
            for mp in miss_plugins:
                if mp.lower() not in avail_plugins:
                    _add_missing(f"plugin:{mp}")
        else:
            prev_adv = {normalize_plugin_id(x).lower() for x in (miss.get("advertised_plugins") or []) if normalize_plugin_id(x)}
            if avail_plugins == prev_adv:
                _add_missing(f"runtime-plugin-miss:{runner_id}")

    return (len(missing) == 0, missing)
