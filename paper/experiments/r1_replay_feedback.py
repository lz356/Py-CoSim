"""Revision experiment: fixed-action replay vs. closed-loop paired comparisons.

Same office and stochastic supervisor as E3 (Section 5.5), lighting retrofit of
-30 %. Three estimators of the retrofit savings, each from five pairs:

* independent -- live base run vs. live retrofit run with fresh random draws (E3 "live pairs");
* replay      -- live base run vs. the base run's decisions replayed into the retrofitted
                 building (fixed actions; E3 "replay");
* paired      -- live base run vs. live retrofit run with the *same* random draws
                 (common random numbers), the supervisor reacting to the retrofitted building.

Two supervisors are used. The E3 stand-in ignores the building's state (its
rule uses the time of day, occupancy and price, plus noise), so for it replay
and paired runs must coincide. The feedback stand-in limits demand: it chooses
the set-point from the HVAC electric power of the past step (relax the set-point
when the power is high, tighten it when it is low), plus the same noise; for it,
replay freezes decisions that reacted to the base building, and the paired
estimator answers the closed-loop question. (A rule on the zone temperature
does not work as a test: under cooling, the zone temperature sits at the
set-point in both buildings, so the retrofit does not change what it sees.)

The replay of run 1 is also checked against run 1 on *every* numeric output
(all five zone temperatures, outdoor temperature, both power meters, the
set-point, the supervisor's outputs and the grid meter), not only on the five
series reported in E3.

Output: results/r1_replay_feedback.csv, results/r1_replay_feedback.json
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from common import OUT, make_office

import pycosim as pc
from pycosim.components import GridMeter, LLMSupervisor, StochasticStandInBackend, TimeOfUseTariff
from pycosim.components.llm import LLMBackend, OfflineStandInBackend, extract_json

START, END = "2023-07-17", "2023-07-24"
WORK = OUT / "r1_replay"
N_PAIRS = 5
INTENT = "Office building: keep people comfortable during working hours."


class FeedbackRule(LLMBackend):
    """Demand-limiting feedback in the same JSON format as an LLM (not a language model).

    Occupied hours: 23.0 C if the HVAC power of the past step is below 6 kW,
    24.0 C up to 8.5 kW, 25.0 C above; unoccupied: 29 C.
    """

    name = "feedback-rule"

    def complete(self, system, prompt):
        state = extract_json(prompt.split("STATE:", 1)[1]) if "STATE:" in prompt else {}
        if not state.get("occupied", True):
            return json.dumps({"clg_sp": 29.0, "reason": "unoccupied"})
        p = state.get("observations", {}).get("P_hvac")
        if not isinstance(p, (int, float)):
            sp = 24.0
        else:
            sp = 23.0 if p < 6000.0 else (24.0 if p < 8500.0 else 25.0)
        return json.dumps({"clg_sp": sp, "reason": f"HVAC power {p} W"})


def retrofit(model):
    for _name, obj in model.objects("Lights").items():
        obj["watts_per_zone_floor_area"] = float(obj["watts_per_zone_floor_area"]) * 0.7


def build(name, policy, seed, retrofitted=False, record=False):
    sim = pc.CoSimulation(START, END, "15min", name=name, output_dir=WORK, log_level="WARNING",
                          record=["ai"] if record else None)
    sim.add(make_office("office", preprocess=retrofit if retrofitted else None))
    sim.add(TimeOfUseTariff("tariff"))
    inner = FeedbackRule() if policy == "feedback" else OfflineStandInBackend()
    obs = {"T_zone": "core zone air temperature [C]",
           "T_out": "outdoor air temperature [C]",
           "price": "electricity price [$/kWh]"}
    if policy == "feedback":
        obs["P_hvac"] = "HVAC electric power [W]"
    sim.add(LLMSupervisor("ai", StochasticStandInBackend(inner=inner, spread=1.0, seed=seed), INTENT,
                          setpoints={"clg_sp": (22.0, 29.0, 24.0)}, observations=obs,
                          step_size="1h", occupied_hours=(7, 19)))
    sim.add(GridMeter("grid"))
    sim.connect("office.T_core_zn", "ai.T_zone")
    sim.connect("office.T_out", "ai.T_out")
    sim.connect("tariff.price", "ai.price")
    if policy == "feedback":
        sim.connect("office.P_hvac", "ai.P_hvac")
    sim.connect("ai.clg_sp", "office.clg_sp")
    sim.subscribe("grid.P_load", "office.P_facility")
    sim.connect("tariff.price", "grid.price")
    return sim


def energy(res):
    return float(res["grid.E_import"].iloc[-1])


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    rows, summary = [], {}
    for policy in ("open_loop", "feedback"):
        sav = {"independent": [], "replay": [], "paired": []}
        decisions_differ = []
        for i in range(1, N_PAIRS + 1):
            seed = 100 * i + (0 if policy == "open_loop" else 7)
            base = build(f"{policy}_base_{i}", policy, seed, record=True).run()
            indep = build(f"{policy}_indep_{i}", policy, seed + 50, retrofitted=True).run()
            sim = build(f"{policy}_replay_{i}", policy, seed, retrofitted=True)
            sim.replay("ai", WORK / f"{policy}_base_{i}")
            replay = sim.run()
            paired = build(f"{policy}_paired_{i}", policy, seed, retrofitted=True).run()
            e0 = energy(base)
            for key, res in (("independent", indep), ("replay", replay), ("paired", paired)):
                sav[key].append(100 * (1 - energy(res) / e0))
            # how many hourly decisions of the paired retrofit run differ from the replayed (base) decisions
            d = (paired["ai.clg_sp"] - base["ai.clg_sp"]).abs()
            decisions_differ.append(int((d.iloc[::4] > 1e-9).sum()))
            rows.append({"policy": policy, "pair": i, "seed": seed, "base_kWh": e0,
                         "independent_kWh": energy(indep), "replay_kWh": energy(replay),
                         "paired_kWh": energy(paired),
                         **{f"saving_{k}_pct": v[-1] for k, v in sav.items()},
                         "paired_decisions_differing_from_base": decisions_differ[-1]})
            print(rows[-1], flush=True)
        summary[policy] = {k: {"values_pct": v, "mean_pct": float(np.mean(v)), "std_pct": float(np.std(v, ddof=1)),
                               "range_pp": float(np.max(v) - np.min(v))} for k, v in sav.items()}
        summary[policy]["paired_decisions_differing_from_base"] = decisions_differ
        summary[policy]["hourly_decisions_per_run"] = int(len(base["ai.clg_sp"].iloc[::4]))

    # exact replay on every numeric output
    live = build("check_live", "open_loop", 4242, record=True).run()
    sim = build("check_replay", "open_loop", 4242)
    sim.replay("ai", WORK / "check_live")
    rep = sim.run()
    num = live.df.select_dtypes("number").columns
    diffs = {c: float(np.nanmax(np.abs(rep.df[c].to_numpy() - live.df[c].to_numpy()))) for c in num}
    summary["replay_check"] = {"series_compared": len(diffs), "series": sorted(diffs),
                               "max_abs_diff_any_series": float(max(diffs.values())),
                               "steps": int(len(live.df))}
    pd.DataFrame(rows).to_csv(OUT / "r1_replay_feedback.csv", index=False)
    (OUT / "r1_replay_feedback.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
