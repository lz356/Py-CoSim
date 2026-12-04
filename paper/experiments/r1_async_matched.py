"""Revision experiment: asynchronous delivery against a blocking run with the *same* decision delay.

Same set-up as E4 (N EnergyPlus offices, each supervised hourly by a slow
stand-in for an LLM service whose calls take a log-normal time with a median of
0.5 s). Three configurations, each repeated three times in interleaved order:

* ``blocking``          -- the master waits for every call; a decision applies at once (as in E4);
* ``blocking_delayed``  -- the master waits for every call; a decision applies 15 min later
                           (``make_async(delay="15min", blocking=True)``): the matched reference;
* ``async``             -- the call runs in the background; a decision applies 15 min later.

Within one repeat all configurations draw the same latency sequence (seeded per
supervisor), so their run times differ only by how the calls are scheduled;
every repeat uses a different sequence.

``blocking_delayed`` and ``async`` simulate the same system, so their outputs
must be identical and their wall-clock times differ only by the overlap of
calls. Finally, eight offices are run twice with a 1-s wall-clock deadline, so
that some calls miss it: the missed decisions are kept from the previous call
and flagged late, and the two runs are no longer identical.

Output: results/r1_async_matched.csv, results/r1_async_matched.json, figures/fig08_async.png
"""
from __future__ import annotations

import json
import time

import numpy as np
import pandas as pd

from common import COLORS, OUT, machine_info, make_office, paper_style, save_paper_figure

import pycosim as pc
from pycosim.components import GridMeter, LLMSupervisor, StochasticStandInBackend, TimeOfUseTariff

START, END = "2023-07-18", "2023-07-20"
WORK = OUT / "r1_async"
NS = [1, 2, 4, 8]
REPEATS = 3
LATENCY = 0.5
DEADLINE_S = 1.0
MODES = ["blocking", "blocking_delayed", "async"]
INTENT = "Office building: keep people comfortable during working hours."


def build(n: int, mode: str, name: str, deadline=None, rep: int = 1) -> pc.CoSimulation:
    sim = pc.CoSimulation(START, END, "15min", name=name, output_dir=WORK, log_level="WARNING")
    sim.add(TimeOfUseTariff("tariff"))
    sim.add(GridMeter("grid"))
    for i in range(n):
        b = f"b{i}"
        sim.add(make_office(b))
        # the same latency sequence for every configuration of one repeat (matched comparison),
        # a different one in every repeat
        backend = StochasticStandInBackend(spread=0.0, latency_s=LATENCY, seed=1000 * rep + i)
        ai = LLMSupervisor(f"ai{i}", backend, INTENT,
                           setpoints={"clg_sp": (22.0, 29.0, 24.0)},
                           observations={"T_zone": "core zone air temperature [C]", "price": "price [$/kWh]"},
                           step_size="1h", occupied_hours=(7, 19), timeout=60.0)
        if mode == "async":
            ai.make_async(delay="15min", deadline=deadline)
        elif mode == "blocking_delayed":
            ai.make_async(delay="15min", deadline=deadline, blocking=True)
        sim.add(ai)
        sim.connect(f"{b}.T_core_zn", f"ai{i}.T_zone")
        sim.connect("tariff.price", f"ai{i}.price")
        sim.connect(f"ai{i}.clg_sp", f"{b}.clg_sp")
    sim.subscribe("grid.P_load", "b*.P_facility", reduce="sum")
    sim.connect("tariff.price", "grid.price")
    return sim


def physical(res: pc.Results) -> pd.DataFrame:
    cols = [c for c in res.df.columns if not c.endswith((".latency", ".reason"))]
    return res.df[cols]


def max_abs_diff(a: pd.DataFrame, b: pd.DataFrame) -> float:
    x, y = a.select_dtypes("number"), b.select_dtypes("number")
    return float(np.nanmax(np.abs((x - y).to_numpy())))


def one_run(n, mode, rep, deadline=None, tag=""):
    name = f"{mode}{tag}_n{n}_r{rep}"
    t0 = time.perf_counter()
    res = build(n, mode, name, deadline, rep).run()
    wall = time.perf_counter() - t0
    timing = res.timing.set_index("component")
    late = sum(int(res.meta.get("asynchronous", {}).get(f"ai{i}", {}).get("late", 0)) for i in range(n))
    row = {"n_buildings": n, "mode": mode + tag, "repeat": rep, "wall_s": wall,
           "ai_calls": int(sum(timing.loc[f"ai{i}", "calls"] for i in range(n))),
           "ai_call_s_sum": float(sum(timing.loc[f"ai{i}", "total_s"] for i in range(n))),
           "late_answers": late,
           "energy_kWh": float(res["grid.E_import"].iloc[-1]), "cost_usd": float(res["grid.cost"].iloc[-1])}
    return row, physical(res)


def main() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    rows, frames = [], {}
    for rep in range(1, REPEATS + 1):
        for n in NS:
            for mode in MODES:
                row, df = one_run(n, mode, rep)
                rows.append(row)
                frames[(n, mode, rep)] = df
                print(row, flush=True)
    # missed deadlines: eight offices, a 1-s deadline, two runs
    miss = {}
    for rep in (1, 2):
        row, df = one_run(max(NS), "async", 10 + rep, deadline=DEADLINE_S, tag="_deadline1s")
        rows.append(row)
        miss[rep] = df
        print(row, flush=True)
    table = pd.DataFrame(rows)
    table.to_csv(OUT / "r1_async_matched.csv", index=False)

    main_runs = table[table["mode"].isin(MODES)]
    med = main_runs.groupby(["n_buildings", "mode"])["wall_s"].median().unstack()
    lo = main_runs.groupby(["n_buildings", "mode"])["wall_s"].min().unstack()
    hi = main_runs.groupby(["n_buildings", "mode"])["wall_s"].max().unstack()
    same_delay = {n: max(max_abs_diff(frames[(n, "async", r)], frames[(n, "blocking_delayed", r)])
                         for r in range(1, REPEATS + 1)) for n in NS}
    async_reps = {n: max(max_abs_diff(frames[(n, "async", 1)], frames[(n, "async", r)])
                         for r in range(2, REPEATS + 1)) for n in NS}
    e = main_runs[main_runs["repeat"] == 1].set_index(["n_buildings", "mode"])["energy_kWh"]
    summary = {
        "latency_median_s": LATENCY,
        "repeats": REPEATS,
        "wall_s_median": {m: {int(n): float(med.loc[n, m]) for n in NS} for m in MODES},
        "wall_s_min": {m: {int(n): float(lo.loc[n, m]) for n in NS} for m in MODES},
        "wall_s_max": {m: {int(n): float(hi.loc[n, m]) for n in NS} for m in MODES},
        "speedup_async_vs_blocking_delayed": {int(n): float(med.loc[n, "blocking_delayed"] / med.loc[n, "async"])
                                              for n in NS},
        "speedup_async_vs_blocking": {int(n): float(med.loc[n, "blocking"] / med.loc[n, "async"]) for n in NS},
        "max_abs_diff_async_vs_blocking_delayed": same_delay,
        "max_abs_diff_between_async_repeats": async_reps,
        "energy_change_delay_vs_immediate_pct": {
            int(n): float(100 * (e.loc[(n, "async")] / e.loc[(n, "blocking")] - 1)) for n in NS},
        "deadline_runs": {
            "deadline_s": DEADLINE_S,
            "late_answers": [int(r) for r in table.loc[table["mode"] == "async_deadline1s", "late_answers"]],
            "calls": [int(r) for r in table.loc[table["mode"] == "async_deadline1s", "ai_calls"]],
            "max_abs_diff_between_the_two_runs": max_abs_diff(miss[1], miss[2]),
            "energy_kWh": [float(r) for r in table.loc[table["mode"] == "async_deadline1s", "energy_kWh"]],
            "energy_change_vs_no_deadline_pct": [
                float(100 * (r / e.loc[(max(NS), "async")] - 1))
                for r in table.loc[table["mode"] == "async_deadline1s", "energy_kWh"]],
            "wall_s": [float(r) for r in table.loc[table["mode"] == "async_deadline1s", "wall_s"]],
        },
        "machine": machine_info(),
    }
    (OUT / "r1_async_matched.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    plot(table)


def plot(table: pd.DataFrame) -> None:
    import matplotlib.pyplot as plt

    paper_style()
    fig, ax = plt.subplots(figsize=(3.5, 2.7), layout="constrained")
    styles = (("blocking", COLORS[3], "s--", "Blocking, decision applies at once"),
              ("blocking_delayed", COLORS[1], "o-", "Blocking, 15-min decision delay"),
              ("async", COLORS[0], "^-", "Asynchronous, 15-min decision delay"))
    for mode, c, fmt, lab in styles:
        g = table[table["mode"] == mode].groupby("n_buildings")["wall_s"]
        med, lo, hi = g.median(), g.min(), g.max()
        ax.errorbar(med.index, med.values, yerr=[med - lo, hi - med], fmt=fmt, color=c, label=lab,
                    capsize=2, ms=4, lw=1.2)
    ax.set_xlabel("Offices $N$, each with one slow supervisor")
    ax.set_ylabel("Wall-clock time [s]")
    ax.set_xticks(NS)
    ax.legend(loc="upper left", frameon=False)
    save_paper_figure(fig, "fig08_async.png")
    plt.close(fig)


if __name__ == "__main__":
    import sys

    if "--quick" in sys.argv:  # smoke test of the whole script on a short window (results not kept)
        END, NS, REPEATS, WORK = "2023-07-18 10:00", [1, 2], 2, OUT / "r1_async_quick"
        OUT = OUT / "r1_async_quick"
        OUT.mkdir(parents=True, exist_ok=True)
        import common
        common.FIG = OUT
        globals()["save_paper_figure"] = lambda fig, name: fig.savefig(OUT / name)
    if "--plot" in sys.argv:
        plot(pd.read_csv(OUT / "r1_async_matched.csv"))
    else:
        main()
