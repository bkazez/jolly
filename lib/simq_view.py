"""What `simq ls --json` says, for anyone who wants it without starting a second simq: `board serve` asks for it at every refresh
of the page, and a new process for that is worth a whole Python start (compiling simq and loading its modules)."""
import time

import simq_lead
import simq_machine as machine
import simq_sched as sched
import simq_store as store


def everything():
    """(running, waiting in order, what the leader last said). With no leader the machine is read here."""
    jobs = [j for j in store.read_jobs() if store.alive(j)]
    for j in jobs:
        simq_lead.time_held(j)
    running = [j for j in jobs if j["state"] == "running"]
    line = store.read_json(store.LINE)
    if not line or not 0 <= machine.clock() - line["beat"] <= 10:
        before = machine.cpu_ticks()
        m = machine.read()
        rules = machine.policy(m)
        time.sleep(0.2)
        line = {"why": {}, "machine": m, "cpu_busy_pct": machine.busy_pct(before, machine.cpu_ticks()),
                **{k: rules[k] for k in ("mode", "reason", "stop", "budget")}}
    return running, sched.in_line([j for j in jobs if j["state"] == "waiting"]), line


def usage_text(running, line):
    cores, ram = sched.used(running)
    busy = "" if line["cpu_busy_pct"] is None else f"; CPU {line['cpu_busy_pct']:.0f}% busy"
    why = " and ".join(t for t in (line["reason"], line["stop"]) if t)
    return f"cores {round(cores, 1):g}/{line['budget'][0]:g}, ram {ram:.1f}/{line['budget'][1]:.1f} GB{busy}" + (f"; {why}" if why else "")


def as_json(running, waiting, line):
    cores, ram = sched.used(running)
    busy, waits = line["cpu_busy_pct"], [time.time() - j["enqueued"] for j in waiting]
    cap = min(85.0, 100.0 * line["budget"][0] / machine.full_budget(line["machine"])[0])
    return {**line["machine"], "mode": line["mode"], "reason": line["reason"], "paused": line["mode"] == "low_battery",
            "cpu_busy_pct": busy, "cpu_cap_pct": round(cap, 1), "utilization_pct": round(busy or 0), "at_cap": (busy or 0) >= cap,
            "status": usage_text(running, line), "simq_waiting": len(waiting),
            "simq_waiting_for_room": sum(line["why"].get(str(j["id"])) != sched.SAME_CHECKOUT for j in waiting),
            "oldest_wait_sec": round(max(waits, default=0.0), 1),
            "budget": {"cores_used": cores, "cores_allocatable": line["budget"][0], "ram_gb_used": round(ram, 2),
                       "ram_gb_allocatable": round(line["budget"][1], 2), "text": usage_text(running, line)}}


def ls_json():
    running, waiting, line = everything()
    placed = [{**j, "queue_pos": i, "sort_order": i, "why": line["why"].get(str(j["id"]), "")} for i, j in enumerate(waiting, 1)]
    away = [j for j in store.read_jobs() if j["state"] == "placed" and store.alive(j)]   # running on another computer
    return {"jobs": running + away + placed, **as_json(running, waiting, line)}
