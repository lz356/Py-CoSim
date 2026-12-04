"""Revision experiment: a case study with a real language model in the loop.

The E3 office (DOE small office, Tucson, 15-min steps) is supervised hourly by
LLMSupervisor with a real LLM instead of the stand-in: Mistral-7B-Instruct
v0.1 (Q5_0 GGUF, 5-bit quantisation) served on the same laptop by LM
Studio through its OpenAI-compatible endpoint (http://localhost:1234/v1). No
data leaves the machine and no API key is used. Sampling temperature 0.7.

Two weekdays (48 hourly decisions) are simulated:

1. live run 1, blocking, all messages of the supervisor recorded;
2. live run 2, blocking, same settings (shows the run-to-run variation of a sampled LLM);
3. replay of run 1 (no model calls; must reproduce run 1 exactly);
4. asynchronous run with a 15-min decision delay and a wall-clock deadline
   equal to the median call time of run 1, so that some answers miss it.

Reported: call-time distribution, answers that could not be used (no JSON,
missing or invalid set-point), answers outside the allowed range (clipped),
decisions that differ between the two live runs, energy and mean occupied
set-point of each run, replay exactness and wall times.

Start LM Studio's local server with the model loaded before running this script.
Output: results/r1_llm_case.csv, results/r1_llm_case.json
"""
from __future__ import annotations

import json
import time
import urllib.request

import numpy as np
import pandas as pd

from common import OUT, machine_info, make_office

import pycosim as pc
from pycosim.components import GridMeter, LLMSupervisor, OpenAIBackend, TimeOfUseTariff

START, END = "2023-07-18", "2023-07-20"
WORK = OUT / "r1_llm"
URL = "http://localhost:1234/v1"
INTENT = ("Office building in a hot climate: keep people comfortable during working hours and avoid "
          "expensive electricity when the price is high.")


def model_id() -> str:
    with urllib.request.urlopen(URL + "/models", timeout=10) as r:
        data = json.loads(r.read().decode())
    return data["data"][0]["id"]


def build(name, mid, record=False, async_deadline=None):
    sim = pc.CoSimulation(START, END, "15min", name=name, output_dir=WORK, log_level="WARNING",
                          record=["ai"] if record else None)
    sim.add(make_office("office"))
    sim.add(TimeOfUseTariff("tariff"))
    backend = OpenAIBackend(model=mid, base_url=URL, api_key="lm-studio", timeout=300.0,
                            extra={"temperature": 0.7, "max_tokens": 150})
    ai = LLMSupervisor("ai", backend, INTENT, setpoints={"clg_sp": (22.0, 29.0, 24.0)},
                       observations={"T_zone": "core zone air temperature [C]",
                                     "T_out": "outdoor air temperature [C]",
                                     "price": "electricity price [$/kWh]"},
                       step_size="1h", occupied_hours=(7, 19), timeout=300.0)
    if async_deadline is not None:
        ai.make_async(delay="15min", deadline=async_deadline)
    sim.add(ai)
    sim.add(GridMeter("grid"))
    sim.connect("office.T_core_zn", "ai.T_zone")
    sim.connect("office.T_out", "ai.T_out")
    sim.connect("tariff.price", "ai.price")
    sim.connect("ai.clg_sp", "office.clg_sp")
    sim.subscribe("grid.P_load", "office.P_facility")
    sim.connect("tariff.price", "grid.price")
    return sim, ai


def kpis(res):
    df = res.df
    occ = df.index.to_series().apply(lambda t: t.weekday() < 5 and 7 <= t.hour < 19)
    return {"energy_kWh": float(df["grid.E_import"].iloc[-1]), "cost_usd": float(df["grid.cost"].iloc[-1]),
            "mean_clg_sp_occupied": float(df.loc[occ, "ai.clg_sp"].mean()),
            "max_T_core_occupied": float(df.loc[occ, "office.T_core_zn"].max())}


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    mid = model_id()
    print("model:", mid.replace("\\", "/").split("/")[-1], flush=True)
    rows, runs = [], {}

    for tag in ("live_1", "live_2"):
        sim, ai = build(tag, mid, record=(tag == "live_1"))
        t0 = time.perf_counter()
        res = sim.run()
        wall = time.perf_counter() - t0
        runs[tag] = res
        lat = res.df["ai.latency"].iloc[::4].to_numpy()
        rows.append({"run": tag, "wall_s": wall, **kpis(res), **ai.stats,
                     "latency_median_s": float(np.median(lat)), "latency_p90_s": float(np.percentile(lat, 90)),
                     "latency_min_s": float(lat.min()), "latency_max_s": float(lat.max())})
        print(rows[-1], flush=True)

    sim, ai = build("replay_1", mid)
    sim.replay("ai", WORK / "live_1")
    t0 = time.perf_counter()
    rep = sim.run()
    wall = time.perf_counter() - t0
    live = runs["live_1"].df
    num = [c for c in live.select_dtypes("number").columns if c != "ai.latency"]
    replay_diff = float(np.nanmax(np.abs(rep.df[num].to_numpy() - live[num].to_numpy())))
    rows.append({"run": "replay_1", "wall_s": wall, **kpis(rep), "max_abs_diff_vs_live_1": replay_diff})
    print(rows[-1], flush=True)

    deadline = rows[0]["latency_median_s"]
    sim, ai = build("async_deadline", mid, async_deadline=deadline)
    t0 = time.perf_counter()
    res = sim.run()
    wall = time.perf_counter() - t0
    late = int(res.meta.get("asynchronous", {}).get("ai", {}).get("late", 0))
    rows.append({"run": "async_deadline", "wall_s": wall, **kpis(res), **ai.stats, "deadline_s": deadline,
                 "late_answers": late})
    print(rows[-1], flush=True)

    d = (runs["live_1"].df["ai.clg_sp"] - runs["live_2"].df["ai.clg_sp"]).abs().iloc[::4]
    reasons = runs["live_1"].df["ai.reason"].iloc[::4].tolist()
    # the server reports the model as a local file path; keep only the file name (no user paths in results)
    summary = {"model": mid.replace("\\", "/").split("/")[-1], "server": "LM Studio 0.2.12 (local, CPU)", "temperature": 0.7,
               "decisions_per_run": int(len(d)), "runs": rows,
               "decisions_differing_live_1_vs_live_2": int((d > 1e-9).sum()),
               "max_setpoint_difference_live_1_vs_live_2": float(d.max()),
               "example_reasons_live_1": reasons[8:14], "machine": machine_info()}
    pd.DataFrame(rows).to_csv(OUT / "r1_llm_case.csv", index=False)
    (OUT / "r1_llm_case.json").write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()
