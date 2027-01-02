#!/usr/bin/env python3
"""Writes plan_cases.json: random lines of jobs with the answers of lib/simq_sched.py, which sched_test.go must match.
Run from the repo root: python3 go/testdata/gen_plan_cases.py"""
import json
import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import simq_sched as sched

rnd = random.Random(593)
cases = []
for n in range(600):
    now = 1_000_000.0
    def job(i, running):
        j = {"id": i, "at": now - rnd.choice([0, 30, 600, 7200, 86400]) + rnd.random() * 100,
             "req_cores": rnd.choice([0.5, 1, 2, 4, 4, 8, 16]), "req_ram_gb": rnd.choice([0.5, 1.5, 4, 8, 32, 64])}
        if rnd.random() < 0.8:
            j["enqueued"] = now - rnd.choice([0, 100, 599, 601, 5000])
        if rnd.random() < 0.85:
            j["timeout_min"] = rnd.choice([5, 30, 30, 90, 600])
        if running:
            j["ran"] = rnd.choice([0, 60, 1800, 99999])
            if rnd.random() < 0.5:
                j["now_gb"] = rnd.choice([0.2, 3, 12])
        if rnd.random() < 0.08:
            j["calm"] = True
        if rnd.random() < 0.5:
            j["cwd"] = rnd.choice(["/a", "/b", "/c"])
            j["reads_only"] = rnd.random() < 0.4
        return j
    nr, nw = rnd.randint(0, 6), rnd.randint(1, 12)
    running = [job(i, True) for i in range(1, nr + 1)]
    waiting = [job(i, False) for i in range(100, 100 + nw)]
    budget = rnd.choice([(16, 64), (14, 88), (8, 32), (4, 8)])
    barred = {str(j["id"]): "low battery" for j in waiting if rnd.random() < 0.1}
    stop = rnd.choice(["", "", "", "heat"])
    free = rnd.choice([math.inf, 16, 6, 1.5, 0])
    start, why = sched.plan(waiting, running, budget, now, {int(k): v for k, v in barred.items()}, stop, free)
    moved = rnd.sample([j["id"] for j in waiting], min(len(waiting), rnd.randint(1, 3)))
    after = rnd.choice([None] + [j["id"] for j in waiting if j["id"] not in moved])
    cases.append({"waiting": waiting, "running": running, "budget": budget, "now": now, "barred": barred, "stop": stop,
                  "free": None if free == math.inf else free,
                  "start": [j["id"] for j in start], "why": {str(k): v for k, v in why.items()},
                  "move_ids": moved, "move_after": after, "moved": {str(k): v for k, v in sched.move(waiting, moved, after).items()}})
Path(__file__).with_name("plan_cases.json").write_text(json.dumps(cases))
print(len(cases), "cases")
