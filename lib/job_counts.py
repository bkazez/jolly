"""The count of the Jobs page: one for each row, in the lane of the gem that row wears, so the lanes add up to the total.

The tab, the graph's numbers and its stored samples all read this one count. `partitionActiveWork` in board.html lays
the same rows out; board-test job_counts_537 runs both over the same work.
"""
from __future__ import annotations

import re
from collections import Counter

LANES = ("running", "waiting", "queued", "blocked")
COUNTS = (*LANES, "total")


def _low(v) -> str:
    return str(v or "").strip().lower()


def _cwd(v) -> str:
    return re.sub(r"^/private(?=/(?:var|tmp)\b)", "", str(v or "").strip()).rstrip("/")


def _short(v) -> str:
    return re.sub(r"^w-", "", str(v or "").strip())


class _Workers:
    """Finds the worker that a name, a session id or a directory belongs to."""

    def __init__(self, workers: list[dict], local_host: str) -> None:
        self.local = _low(local_host)
        self.by_name: dict[str, dict] = {}
        self.by_host_name: dict[tuple[str, str], dict] = {}
        self.by_sid: dict[str, dict] = {}
        self.by_cwd: dict[tuple[str, str], list[dict]] = {}
        for w in workers:
            host = _low(w.get("host")) or self.local
            name = _short(w.get("session") or w.get("name"))
            if name:
                self.by_name[name] = self.by_host_name[host, name] = w
            sid = str(w.get("session_id") or (w.get("order") or {}).get("worker_session_id") or "").strip()
            if sid:
                self.by_sid.setdefault(sid, w)
            if _cwd(w.get("cwd")):
                self.by_cwd.setdefault((host, _cwd(w["cwd"])), []).append(w)

    def named(self, ref, host) -> dict | None:
        name = _short(ref)
        return (self.by_host_name.get((_low(host), name)) or self.by_name.get(name)) if name else None

    def session(self, sid) -> dict | None:
        return self.by_sid.get(str(sid or "").strip())

    def alone_in(self, cwd, host) -> dict | None:
        found = self.by_cwd.get((_low(host) or self.local, _cwd(cwd)), [])
        return found[0] if len(found) == 1 else None


def _order_owns_job(o: dict, j: dict, local: str) -> bool:
    if (_low(j.get("host")) or local) != (_low(o.get("host")) or local):
        return False
    if j.get("worker") and o.get("worker") and _short(j["worker"]).lower() == _short(o["worker"]).lower():
        return True
    tree, cwd = _cwd(o.get("worktree")), _cwd(j.get("cwd"))
    if tree and (cwd == tree or cwd.startswith(f"{tree}/")):
        return True
    label, title = str(j.get("label") or "").lower(), _low(o.get("title"))
    return bool(re.search(rf"(?:#|\border[-_ ]?){o['id']}(?!\w)", label)) or (len(title) >= 12 and title in label)


def _worker_lane(w: dict) -> str:
    if w.get("parked") or w.get("state") == "parked":
        return "queued"
    return "waiting" if w.get("waiting") or w.get("state") == "waiting" else "running"


def _order_lane(o: dict) -> str:
    """`o` comes from enrich_orders_with_est_eta. A parked worker's order has a gray gem, as one not started."""
    status = o.get("effective_status") or o.get("status")
    if status in ("blocked", "waiting"):
        return status
    return "running" if status == "running" and not o.get("worker_parked") else "queued"


def job_counts(workers: list[dict], orders: list[dict], active_work: dict) -> dict[str, int]:
    """Rows by lane and in all. An agent with an order, and a job or subagent of an agent or order, is no row of its own."""
    local = _low(active_work.get("local_host"))
    find = _Workers(workers, local)
    started = [o for o in orders if o.get("status") in ("running", "waiting")]
    busy = {id(find.named(o.get("worker"), o.get("host"))) for o in started}
    busy |= {id(w) for w in workers if w.get("order") and w["order"].get("status") not in ("open", "blocked")}
    lanes = [_order_lane(o) for o in orders]
    lanes += [_worker_lane(w) for w in workers if id(w) not in busy and _short(w.get("name")).lower() != "overlord"]
    for a in active_work.get("subagents") or []:
        if not (find.session(a.get("id")) or find.session(a.get("parent_id")) or find.alone_in(a.get("cwd"), a.get("host"))):
            lanes.append("running" if a.get("state") == "running" else "waiting")
    for j in active_work.get("simq") or []:
        owner = find.named(j.get("worker"), j.get("host")) or find.session(j.get("session_id")) or find.alone_in(j.get("cwd"), j.get("host"))
        if not owner and not any(_order_owns_job(o, j, local) for o in started):
            lanes.append("running" if j.get("state") == "running" else "waiting")
    for j in ((active_work.get("ops_worker") or {}).get("jobs") or {}).get("active") or []:
        if j.get("state") in ("running", "queued"):
            lanes.append("running" if j["state"] == "running" else "waiting")
    n = Counter(lanes)
    return {**{k: n[k] for k in LANES}, "total": len(lanes)}
