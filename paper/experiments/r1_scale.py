"""Revision experiment: scalability to larger and more complex systems.

S1  A large, complex building: the ASHRAE 90.1-2019 large office prototype
    shipped with EnergyPlus 22.2 (12 floors plus basement, central chiller and
    boiler plant, VAV reheat; Denver weather), one July week at its own 15-min
    step, every zone temperature and the facility electricity exchanged at
    every step. Checks: SQL outputs identical to the EnergyPlus command line,
    published values equal to the EnergyPlus reports, and wall time against
    the command line (REPEATS interleaved runs).
S2  A larger district: N small offices in one co-simulation (one EnergyPlus
    worker process each, a Python controller actuating every building every
    step), N up to 32, with the peak memory of the master and all worker
    processes.
S3  Many components: N Python producers (15-min averages) and one hourly meter
    subscribed to all of them with one pattern, N = 10 ... 1000; wall time per
    component and step and peak memory.

Output: results/r1_scale.csv, results/r1_scale.json
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from functools import partial

import numpy as np
import pandas as pd
import psutil

from common import OUT, machine_info, make_office, read_sql_series

import pycosim as pc
from pycosim.energyplus import EnergyPlusModel
from pycosim.energyplus.discovery import find_energyplus

START, END, YEAR = "2023-07-17", "2023-07-24", 2023
WORK = OUT / "r1_scale"
LARGE = "C:/EnergyPlusV22-2-0/ExampleFiles/ASHRAE901_OfficeLarge_STD2019_Denver.idf"
DENVER = "C:/EnergyPlusV22-2-0/WeatherData/USA_CO_Golden-NREL.724666_TMY3.epw"
REPEATS = 3


class PeakMemory:
    """Samples the resident memory of this process and all its children."""

    def __init__(self, every=0.2):
        self.every, self.peak, self._stop = every, 0.0, threading.Event()
        self.peak_children = 0

    def _sample(self):
        me = psutil.Process()
        while not self._stop.is_set():
            try:
                kids = me.children(recursive=True)
                rss = me.memory_info().rss
                for c in kids:
                    try:
                        rss += c.memory_info().rss
                    except psutil.Error:
                        pass
                self.peak = max(self.peak, rss / 1e9)
                self.peak_children = max(self.peak_children, len(kids))
            except psutil.Error:
                pass
            self._stop.wait(self.every)

    def __enter__(self):
        self._t = threading.Thread(target=self._sample, daemon=True)
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join()


# ------------------------------------------------------------------ S1
def large_model() -> EnergyPlusModel:
    m = EnergyPlusModel.load(LARGE)
    m.remove_daylight_saving()
    end = (pd.Timestamp(END) - pd.Timedelta(days=1)).date()
    m.set_run_period(pd.Timestamp(START).date(), end)
    m.add_output_variable("Zone Mean Air Temperature", "*", "Timestep")
    m.add_output_meter("Electricity:Facility", "Timestep")
    m.enable_sqlite()
    return m


def cli(epjson, out_dir) -> float:
    inst = find_energyplus()
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    p = subprocess.run([str(inst.executable), "-w", DENVER, "-d", str(out_dir), str(epjson)],
                       capture_output=True, text=True)
    wall = time.perf_counter() - t0
    if p.returncode != 0:
        raise RuntimeError(p.stdout[-2000:] + p.stderr[-2000:])
    return wall


def large_sim(name, model, zones):
    sim = pc.CoSimulation(START, END, "15min", name=name, output_dir=WORK, log_level="WARNING")
    sensors = {f"T_{i:02d}": ("Zone Mean Air Temperature", z) for i, z in enumerate(zones)}
    sim.add(pc.EnergyPlusComponent("office", model, DENVER, sensors=sensors,
                                   meters={"E_elec": ("Electricity:Facility", "J")}))
    return sim


def s1() -> dict:
    m = large_model()
    zones = m.zone_names
    rows, res = [], None
    for rep in range(1, REPEATS + 1):
        p = m.save(WORK / f"cli_{rep}" / "in.epJSON")
        w_cli = cli(p, WORK / f"cli_{rep}")
        sim = large_sim(f"pycosim_{rep}", m, zones)
        t0 = time.perf_counter()
        res = sim.run()
        w_py = time.perf_counter() - t0
        rows.append({"rep": rep, "cli_s": w_cli, "pycosim_s": w_py})
        print(rows[-1], flush=True)
    ref = read_sql_series(WORK / "cli_1" / "eplusout.sql", YEAR)
    wrapped = read_sql_series(WORK / f"pycosim_{REPEATS}" / "office" / "eplus" / "eplusout.sql", YEAR)
    cols = sorted(set(ref.columns) & set(wrapped.columns))
    idx = ref.index.intersection(wrapped.index)
    sql_diff = float(max((ref.loc[idx, c] - wrapped.loc[idx, c]).abs().max() for c in cols))
    obs = res.df.iloc[1:]
    pub = []
    for i, z in enumerate(zones):
        theirs = ref[f"Zone Mean Air Temperature:{z.upper()}"].reindex(obs.index)
        pub.append(float((obs[f"office.T_{i:02d}"] - theirs).abs().max()))
    t = pd.DataFrame(rows)
    return {"model": "ASHRAE901_OfficeLarge_STD2019_Denver (EnergyPlus 22.2 example file)",
            "zones": len(zones), "zone_names": zones, "values_exchanged_per_step": len(zones) + 1,
            "steps": int(res.meta["n_steps"]), "sql_series_compared": len(cols),
            "sql_max_abs_diff": sql_diff, "published_vs_report_max_abs_diff": max(pub),
            "cli_s": t["cli_s"].tolist(), "pycosim_s": t["pycosim_s"].tolist(),
            "cli_s_median": float(t["cli_s"].median()), "pycosim_s_median": float(t["pycosim_s"].median()),
            "overhead_pct": float(100 * (t["pycosim_s"].median() / t["cli_s"].median() - 1))}


# ------------------------------------------------------------------ S2
def _scale(f, m):
    m.scale_floor_area(f)


def district(n):
    sim = pc.CoSimulation(START, END, "15min", name=f"district_{n}", output_dir=WORK, log_level="WARNING",
                          save=False)

    @pc.component(outputs="clg_sp")
    def ctrl(t):
        return 22.0 if 13 <= t.hour < 16 else (26.5 if 16 <= t.hour < 21 else 24.0)

    sim.add(ctrl)
    for i, f in enumerate(np.random.default_rng(n).uniform(0.9, 1.1, n)):
        sim.add(make_office(f"b{i:02d}", preprocess=partial(_scale, float(f))))
        sim.connect("ctrl.clg_sp", f"b{i:02d}.clg_sp")
    return sim


def s2(ns=(16, 24, 32), worker_gb=0.3, reserve_gb=1.5) -> list:
    """Larger districts only if they fit in the free memory (no paging, which would distort the timing)."""
    rows = []
    for n in ns:
        free = psutil.virtual_memory().available / 1e9
        if rows and n * worker_gb + reserve_gb > free:
            rows.append({"n_buildings": n, "skipped": True,
                         "reason": f"needs about {n * worker_gb + reserve_gb:.1f} GB, {free:.1f} GB free"})
            print(rows[-1], flush=True)
            continue
        sim = district(n)
        with PeakMemory() as mem:
            t0 = time.perf_counter()
            res = sim.run()
            wall = time.perf_counter() - t0
        rows.append({"n_buildings": n, "wall_s": wall, "peak_memory_gb": mem.peak,
                     "worker_processes": mem.peak_children, "steps": int(res.meta["n_steps"]),
                     "s_per_building_week": wall / n})
        print(rows[-1], flush=True)
    return rows


# ------------------------------------------------------------------ S3
def hub(n, days=7):
    sim = pc.CoSimulation(START, pd.Timestamp(START) + pd.Timedelta(days=days), "15min", save=False,
                          log_level="WARNING")
    for i in range(n):
        sim.add(pc.FunctionComponent(lambda t, i=i: float(i % 50 + t.hour), name=f"p{i:04d}",
                                     outputs={"P": {"default": 0.0, "kind": "average", "interval": "past"}}))
    sim.add(pc.FunctionComponent(lambda t, total=0.0: total, name="meter", outputs="E", step_size="1h"))
    sim.subscribe("meter.total", "p*.P", reduce="sum", read="past")
    return sim


def s3(ns=(10, 100, 1000)) -> list:
    rows = []
    for n in ns:
        walls = []
        for _ in range(REPEATS):  # timing runs without the memory sampler, whose thread competes for the GIL
            sim = hub(n)
            t0 = time.perf_counter()
            res = sim.run()
            walls.append(time.perf_counter() - t0)
            del sim, res
        sim = hub(n)  # one more run for the memory
        base = psutil.Process().memory_info().rss / 1e9
        with PeakMemory(every=0.05) as mem:
            res = sim.run()
        peak = mem.peak - base
        del sim, res
        steps = 672
        rows.append({"n_components": n + 1, "wall_s_median": float(np.median(walls)), "wall_s_min": min(walls),
                     "wall_s_max": max(walls),
                     "us_per_component_step": 1e6 * float(np.median(walls)) / (steps * n + steps // 4),
                     "memory_increase_gb": peak})
        print(rows[-1], flush=True)
    return rows


def main() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    parts = sys.argv[1:] or ["s1", "s2", "s3"]
    path = OUT / "r1_scale.json"
    summary = json.loads(path.read_text()) if path.exists() else {}
    if "s3" in parts:
        summary["S3_hub"] = s3()
    if "s1" in parts:
        summary["S1_large_office"] = s1()
    if "s2" in parts:
        summary["S2_district"] = s2()
    summary["machine"] = machine_info()
    path.write_text(json.dumps(summary, indent=2))
    rows = []
    for key in ("S2_district", "S3_hub"):
        for r in summary.get(key, []):
            rows.append({"test": key, **r})
    pd.DataFrame(rows).to_csv(OUT / "r1_scale.csv", index=False)
    print(json.dumps({k: v for k, v in summary.items() if k != "machine"}, indent=2, default=str))


if __name__ == "__main__":
    main()
