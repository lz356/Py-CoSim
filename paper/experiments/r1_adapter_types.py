"""Revision experiment: EnergyPlus outputs typed from EnergyPlus' own metadata.

The EnergyPlus adapter now reads whether a variable reports an average or a sum
from EnergyPlus' variable dictionary (eplusout.rdd) instead of guessing it from
the variable's name. This script checks the result against EnergyPlus' native
hourly output written by the *same* EnergyPlus run:

* path A: EnergyPlus runs 4 steps per hour and exchanges every hour; the adapter
  aggregates the four sub-steps (sum for ``Sum`` variables, mean for ``Average``);
* path B: EnergyPlus exchanges every 15 min and an hourly consumer reads the
  outputs with ``read="past"``, so TIDE aggregates them by their time meaning.

The variables are a summed duration (Zone Cooling/Heating Setpoint Not Met Time,
in hours), a summed energy, and two averages (zone air temperature, lighting
power). For comparison, the old name-based rule is imitated by declaring the
not-met times as ``average``.

Output: results/r1_adapter_types.csv, results/r1_adapter_types.json
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd

from common import OUT, SMALL_OFFICE, TUCSON_EPW, fix_sizing_window, read_sql_series

import pycosim as pc

WORK = OUT / "r1_adapter_types"
WEEKS = {"July": ("2023-07-17", "2023-07-24"), "January": ("2023-01-16", "2023-01-23")}
ZONE = "Perimeter_ZN_1"
VARS = {  # port: (EnergyPlus variable, key)
    "clg_notmet": ("Zone Cooling Setpoint Not Met Time", ZONE),
    "htg_notmet": ("Zone Heating Setpoint Not Met Time", ZONE),
    "q_sens_clg": ("Zone Air System Sensible Cooling Energy", ZONE),
    "T_zone": ("Zone Mean Air Temperature", ZONE),
    "P_lights": ("Zone Lights Electricity Rate", ZONE),
}
OLD_RULE = {"clg_notmet_old": ("Zone Cooling Setpoint Not Met Time", ZONE, "average"),
            "htg_notmet_old": ("Zone Heating Setpoint Not Met Time", ZONE, "average")}


def preprocess(model):
    fix_sizing_window(model, 4)
    for var, key in VARS.values():
        model.add_output_variable(var, key, "Hourly")
    model.enable_sqlite()


class HourlyConsumer(pc.Component):
    """Reads every EnergyPlus output over its own hourly step (read="past")."""

    def __init__(self, name, ports):
        super().__init__(name, step_size="1h")
        for p in ports:
            self.add_input(p, default=None, read="past")
            self.add_output(p)

    def step(self, t, inputs):
        return {p: inputs[p] for p in self.output_ports}


def office(name, step, sensors):
    return pc.EnergyPlusComponent(name, SMALL_OFFICE, TUCSON_EPW, daylight_saving=False, timestep=4,
                                  step_size=step, sensors=sensors, preprocess=preprocess,
                                  actuators={"clg_sp": ("Schedule:Compact", "Schedule Value", "CLGSETP_SCH"),
                                             "htg_sp": ("Schedule:Compact", "Schedule Value", "HTGSETP_SCH")})


def setpoints(t):
    """Step changes the HVAC cannot follow at once, so the not-met times are not zero:
    a 21.5 C cooling pull-down in summer and a 23.5 C heating warm-up in winter, 06:00-09:00 on weekdays."""
    early = t.weekday() < 5 and 6 <= t.hour < 9
    if not early:
        return {"clg_sp": None, "htg_sp": None}
    return {"clg_sp": 21.5, "htg_sp": None} if t.month in (6, 7, 8) else {"clg_sp": 26.0, "htg_sp": 23.5}


def controller():
    return pc.FunctionComponent(setpoints, name="ctrl", outputs={"clg_sp": {"kind": "hold"}, "htg_sp": {"kind": "hold"}})


def run_week(label, start, end):
    sensors = {**VARS, **OLD_RULE}
    # path A: hourly exchange, EnergyPlus aggregates four 15-min sub-steps
    sim_a = pc.CoSimulation(start, end, "1h", name=f"A_{label}", output_dir=WORK, log_level="WARNING")
    ep_a = sim_a.add(office("bldg", "1h", sensors))
    sim_a.add(controller())
    sim_a.connect("ctrl.clg_sp", "bldg.clg_sp")
    sim_a.connect("ctrl.htg_sp", "bldg.htg_sp")
    res_a = sim_a.run()
    # path B: 15-min exchange, an hourly consumer reads with read="past"
    sim_b = pc.CoSimulation(start, end, "15min", name=f"B_{label}", output_dir=WORK, log_level="WARNING")
    ep_b = sim_b.add(office("bldg", "15min", sensors))
    sim_b.add(HourlyConsumer("hourly", list(sensors)))
    sim_b.add(controller())
    sim_b.connect("ctrl.clg_sp", "bldg.clg_sp")
    sim_b.connect("ctrl.htg_sp", "bldg.htg_sp")
    for p in sensors:
        sim_b.connect(f"bldg.{p}", f"hourly.{p}")
    res_b = sim_b.run()
    native = read_sql_series(WORK / f"A_{label}" / "bldg" / "eplus" / "eplusout.sql", 2023, "Hourly")
    native_b = read_sql_series(WORK / f"B_{label}" / "bldg" / "eplus" / "eplusout.sql", 2023, "Hourly")
    rows = []
    for port in sensors:
        var, key = sensors[port][:2]
        col = f"{var}:{key.upper()}"
        if col not in native.columns:
            col = next(c for c in native.columns if c.lower() == f"{var}:{key}".lower())
        ref = native[col]
        ref_b = native_b[col].reindex(ref.index)
        a = res_a.df[f"bldg.{port}"].reindex(ref.index)
        b = res_b.df[f"hourly.{port}"].reindex(ref.index)
        ok = a.notna() & b.notna() & ref_b.notna()
        rows.append({
            "week": label, "port": port, "variable": var, "rule": "old name rule" if port.endswith("_old") else "metadata",
            "kind_A": ep_a.output_ports[port].kind, "kind_B": ep_b.output_ports[port].kind,
            "unit": ep_a.output_ports[port].unit, "hours": int(ok.sum()),
            "native_total_or_mean": float(ref[ok].sum() if var.endswith(("Time", "Energy")) else ref[ok].mean()),
            "max_abs_diff_A": float(np.max(np.abs(a[ok] - ref[ok]))),
            "max_abs_diff_B": float(np.max(np.abs(b[ok] - ref_b[ok]))),
            "native_A_vs_B_max_abs_diff": float(np.max(np.abs(ref_b[ok] - ref[ok]))),
            "sum_A": float(a[ok].sum()), "sum_B": float(b[ok].sum()), "sum_native": float(ref[ok].sum()),
            "max_native": float(ref[ok].max()),
        })
        print(rows[-1], flush=True)
    return rows, ep_a.info.get("variable_types")


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    rows, types = [], None
    for label, (start, end) in WEEKS.items():
        r, types = run_week(label, start, end)
        rows += r
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "r1_adapter_types.csv", index=False)
    new = df[df["rule"] == "metadata"]
    old = df[df["rule"] == "old name rule"]
    summary = {
        "energyplus_report_types": types,
        "metadata_max_abs_diff_vs_native_hourly": float(new[["max_abs_diff_A", "max_abs_diff_B"]].max().max()),
        "old_rule_rows": old.to_dict("records"),
        "notmet_hours_native": {f"{r.week}/{r.port}": r.sum_native for r in new.itertuples() if "notmet" in r.port},
    }
    (OUT / "r1_adapter_types.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
