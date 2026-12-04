"""Revision experiment: how TIDE handles missing, delayed and inconsistent data.

A metering service publishes the 15-min mean of a known building load (time
meaning *average/past*, like EnergyPlus) to an hourly grid meter that reads it
over its own step (``read="past"``) and prices it with a time-of-use tariff.
The service is unreliable, with seeded random defects in its 288 messages over
three days:

* missing   -- 10 % of the messages are never published;
* delayed   -- 10 % arrive one step (15 min) late, published with their original
               validity interval next to the current message;
* corrected -- 5 % are first published 20 % too high and re-published with the
               right value one step later (same interval);
* out of range -- 2 % are spikes ten times too large;
* not a number -- 1 % are NaN.

Variants: the clean service; the faulty service read by TIDE with port bounds
(out-of-range or non-finite values replaced by the last valid value, flagged
``fallback``); the same without bounds; and the faulty service read the
conventional way (latest value times latest price), also with the clean
service for reference. Results: errors of the
hourly energy and cost against the exact integrals (net and per interval), the
alignment report (reads that had to hold a value for part of the window) and
the quality counts.

Output: results/r1_missing_data.csv, results/r1_missing_data.json
"""
from __future__ import annotations

import json
import math
from datetime import timedelta

import numpy as np
import pandas as pd

from common import OUT

import pycosim as pc
from pycosim.components import GridMeter

START, END = "2023-07-17", "2023-07-20"
T0 = pd.Timestamp(START)
H = 900.0
P = {"missing": 0.10, "delayed": 0.10, "corrected": 0.05, "spike": 0.02, "nan": 0.01}


def load_mean(a, b):
    w1, w2 = 2 * math.pi / 86400.0, 2 * math.pi / 10800.0
    integral = 50 * (b - a)
    integral += 30 * (-math.cos(w1 * b - 2 * math.pi * 0.3) + math.cos(w1 * a - 2 * math.pi * 0.3)) / w1
    integral += 12 * (-math.cos(w2 * b) + math.cos(w2 * a)) / w2
    return 1000.0 * integral / (b - a)


def tou(t):
    return 0.30 if (t.weekday() < 5 and 16 <= t.hour < 21) else 0.10


def defect_plan(n, seed=11):
    """One defect (or none) per message, drawn once so that every variant sees the same faults."""
    rng = np.random.default_rng(seed)
    names, probs = list(P), list(P.values())
    draws = rng.random(n)
    plan, edges = [], np.cumsum(probs)
    for x in draws:
        idx = int(np.searchsorted(edges, x, side="right"))
        plan.append(names[idx] if idx < len(names) else "ok")
    return plan


class MeteringService(pc.Component):
    """Publishes the mean load of the 15 min that just ended, with the planned defects."""

    direct_feedthrough = False

    def __init__(self, name, plan=None, bounds=None):
        super().__init__(name, step_size="15min")
        self.plan = plan
        self.add_output("P", unit="W", kind="average", interval="past", bounds=bounds,
                        on_invalid="last" if bounds else "clip")
        self.pending = {}

    def output(self, t):
        s = (t - self.ctx.start).total_seconds()
        k = int(round(s / H))
        out = []
        if k in self.pending:  # late or corrected message about the previous interval
            out.append(self.pending.pop(k))
        if k >= 1:
            a, b = t - timedelta(seconds=H), t
            true = load_mean(s - H, s)
            what = self.plan[k - 1] if self.plan else "ok"
            if what == "ok":
                out.append(pc.Message(true, start=a, end=b))
            elif what == "delayed":
                self.pending[k + 1] = pc.Message(true, start=a, end=b)
            elif what == "corrected":
                out.append(pc.Message(1.2 * true, start=a, end=b))
                self.pending[k + 1] = pc.Message(true, start=a, end=b)
            elif what == "spike":
                out.append(pc.Message(10.0 * true, start=a, end=b))
            elif what == "nan":
                out.append(pc.Message(float("nan"), start=a, end=b))
            # "missing": nothing is published
        return {"P": out} if out else None


def run(variant, plan):
    sim = pc.CoSimulation(START, END, "15min", name=f"r1_missing_{variant}", save=False, log_level="ERROR")
    faulty = variant not in ("clean", "latest_clean")
    sim.add(MeteringService("svc", plan if faulty else None,
                            bounds=(0.0, 200e3) if variant in ("clean", "tide_bounds", "latest", "latest_clean") else None))
    sim.add(pc.FunctionComponent(lambda t: tou(pd.Timestamp(t)), name="tariff",
                                 outputs={"price": {"default": 0.10, "kind": "hold"}}))
    naive = variant.startswith("latest")
    meter = sim.add(GridMeter("meter", aligned=not naive, demand_window="1h"))
    meter.step_size = "1h"
    sim.connect("svc.P", "meter.P_net" if naive else "meter.P_load")
    sim.connect("tariff.price", "meter.price")
    res = sim.run()
    m = res.df[["meter.E_import", "meter.cost"]].iloc[::4]
    e = m["meter.E_import"].diff().iloc[1:].to_numpy()
    c = m["meter.cost"].diff().iloc[1:].to_numpy()
    ends = [(t - T0).total_seconds() for t in m.index[1:]]
    e_true = np.array([load_mean(x - 3600, x) * 3600 / 3.6e6 for x in ends])
    c_true = np.array([et * tou(T0 + pd.Timedelta(seconds=x - 3600)) for et, x in zip(e_true, ends)])
    align = res.alignment.set_index("input") if len(res.alignment) else None
    q = res.quality if res.quality is not None else pd.DataFrame()
    counts = {}
    if len(q):
        sub = q[q["ref"].astype(str).str.startswith("svc.")]
        for name, g in sub.groupby("quality"):
            counts[str(name)] = int(g["messages"].sum())
    return {
        "variant": variant, "hours": len(e),
        "net_energy_err_pct": float(100 * (e.sum() / e_true.sum() - 1)),
        "net_cost_err_pct": float(100 * (c.sum() / c_true.sum() - 1)),
        "interval_energy_err_max_pct": float(100 * np.max(np.abs(e / e_true - 1))),
        "interval_energy_err_mean_pct": float(100 * np.mean(np.abs(e / e_true - 1))),
        "interval_cost_err_max_pct": float(100 * np.max(np.abs(c / c_true - 1))),
        "reads_with_partial_coverage": int(align.loc["meter.P_load", "extrapolated_reads"])
        if align is not None and "meter.P_load" in align.index else None,
        "min_coverage": float(align.loc["meter.P_load", "min_coverage"])
        if align is not None and "meter.P_load" in align.index else None,
        "quality_counts": counts,
        "messages_published": int(len(res.messages)) if getattr(res, "messages", None) is not None else None,
    }


def main():
    plan = defect_plan(int((pd.Timestamp(END) - T0).total_seconds() / H))
    defects = {k: plan.count(k) for k in ["ok", *P]}
    rows = [run(v, plan) for v in ("clean", "tide_bounds", "tide_no_bounds", "latest_clean", "latest")]
    for r in rows:
        print(r, flush=True)
    pd.DataFrame(rows).to_csv(OUT / "r1_missing_data.csv", index=False)
    summary = {"messages": len(plan), "defects": defects, "variants": rows}
    (OUT / "r1_missing_data.json").write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()
