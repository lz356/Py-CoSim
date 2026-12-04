"""Revision experiment: cost of alignment, quality tracking and provenance, feature by feature.

Extends E6 (Section 5.7) with the quality checks, which E6 did not time, and
with an EnergyPlus building-week run with every feature switched off and on.

(1) Hub stress test, as in E6: 50 Python producers publish 15-min averages and
    an hourly meter subscribes to all of them with one pattern (30 days, 2880
    steps). Features are added one at a time:
      latest            -- latest-value reads, no checks, nothing recorded
      aligned           -- reads over the meter's step (TIDE alignment)
      aligned+quality   -- plus range and finiteness checks on every published value
      +record           -- plus every message recorded with its validity and quality
      +trace            -- plus the provenance trace (which messages each output used)
    Each configuration is run REPEATS times in interleaved order; the median
    and range are reported per component and step.
(2) One EnergyPlus building-week (DOE small office, 15-min steps, 672 steps)
    with a supervisory controller and a grid meter, with all features off
    (latest reads, no checks, nothing recorded) and all on (aligned reads,
    range checks on all sensors, all messages recorded, trace), interleaved,
    REPEATS_EP times each.

Output: results/r1_overhead_features.csv, results/r1_overhead_features.json
"""
from __future__ import annotations

import json
import time

import numpy as np
import pandas as pd

from common import OUT, machine_info, make_office

import pycosim as pc
from pycosim.components import GridMeter, TimeOfUseTariff

REPEATS = 5
REPEATS_EP = 5
MODES = ["latest", "aligned", "aligned+quality", "aligned+quality+record", "aligned+quality+record+trace"]
WORK = OUT / "r1_overhead"


def hub(mode: str, n_prod: int = 50, days: int = 30) -> pc.CoSimulation:
    record = "record" in mode
    sim = pc.CoSimulation("2023-01-01", pd.Timestamp("2023-01-01") + pd.Timedelta(days=days), "15min", save=False,
                          log_level="WARNING", record=record or None, trace="trace" in mode)
    spec = {"default": 0.0, "kind": "average", "interval": "past"}
    if "quality" in mode:
        spec = dict(spec, bounds=(0.0, 1e6), on_invalid="last")
    for i in range(n_prod):
        sim.add(pc.FunctionComponent(lambda t, i=i: float(i + t.hour), name=f"p{i:02d}", outputs={"P": dict(spec)}))
    sim.add(pc.FunctionComponent(lambda t, total=0.0: total, name="meter", outputs="E", step_size="1h"))
    sim.subscribe("meter.total", "p*.P", reduce="sum", read=None if mode == "latest" else "past")
    return sim


def run_hub() -> list:
    rows = []
    for rep in range(1, REPEATS + 1):
        for mode in MODES:
            sim = hub(mode)
            t0 = time.perf_counter()
            res = sim.run()
            wall = time.perf_counter() - t0
            steps = res.meta["n_steps"]
            comp_steps = steps * 50 + steps // 4
            rows.append({"test": "hub", "mode": mode, "repeat": rep, "wall_s": wall,
                         "us_per_component_step": 1e6 * wall / comp_steps,
                         "messages_recorded": 0 if res.messages is None else len(res.messages)})
            print(rows[-1], flush=True)
    return rows


def building(mode: str, name: str) -> pc.CoSimulation:
    on = mode == "all_on"
    sim = pc.CoSimulation("2023-07-17", "2023-07-24", "15min", name=name, output_dir=WORK, log_level="WARNING",
                          save=False, record=True if on else None, trace=on)
    office = sim.add(make_office("office"))
    if on:
        for port in office.output_ports:
            if port.startswith("T_"):
                office.set_port(port, bounds=(-40.0, 70.0), on_invalid="last")
            elif port.startswith("P_"):
                office.set_port(port, bounds=(0.0, 1e7), on_invalid="last")
    sim.add(TimeOfUseTariff("tariff"))

    @pc.component(outputs="clg_sp", step_size="1h")
    def ctrl(t, price=0.1):
        return 26.0 if price >= 0.2 else 24.0

    sim.add(ctrl)
    sim.add(GridMeter("grid", aligned=on))
    sim.connect("tariff.price", "ctrl.price")
    sim.connect("ctrl.clg_sp", "office.clg_sp")
    sim.connect("office.P_facility", "grid.P_load" if on else "grid.P_net")
    sim.connect("tariff.price", "grid.price")
    return sim


def run_building() -> list:
    rows = []
    for rep in range(1, REPEATS_EP + 1):
        for mode in ("all_off", "all_on"):
            sim = building(mode, f"{mode}_{rep}")
            t0 = time.perf_counter()
            res = sim.run()
            wall = time.perf_counter() - t0
            rows.append({"test": "energyplus_week", "mode": mode, "repeat": rep, "wall_s": wall,
                         "steps": int(res.meta["n_steps"]),
                         "messages_recorded": 0 if res.messages is None else len(res.messages)})
            print(rows[-1], flush=True)
    return rows


def main() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    rows = run_hub() + run_building()
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "r1_overhead_features.csv", index=False)
    h = df[df["test"] == "hub"].groupby("mode")["us_per_component_step"]
    b = df[df["test"] == "energyplus_week"].groupby("mode")["wall_s"]
    summary = {
        "hub_us_per_component_step": {m: {"median": float(h.median()[m]), "min": float(h.min()[m]),
                                          "max": float(h.max()[m])} for m in MODES},
        "hub_increment_us": {m: float(h.median()[m] - h.median()[MODES[i - 1]]) for i, m in enumerate(MODES) if i},
        "energyplus_week_s": {m: {"median": float(b.median()[m]), "min": float(b.min()[m]), "max": float(b.max()[m]),
                                  "mean": float(b.mean()[m]), "std": float(b.std()[m])} for m in ("all_off", "all_on")},
        "energyplus_week_increase_pct": float(100 * (b.median()["all_on"] / b.median()["all_off"] - 1)),
        "repeats_hub": REPEATS, "repeats_energyplus": REPEATS_EP,
        "machine": machine_info(),
    }
    (OUT / "r1_overhead_features.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
