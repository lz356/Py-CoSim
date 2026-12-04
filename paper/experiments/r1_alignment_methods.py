"""Revision experiment: time meaning vs. conventional interpolation and resampling.

A grid meter integrates the net load of a building and the cost of it at its own
step. The net load combines four signals, each published at its own step by a
different component and each with a different time meaning, as in Section 5.4:

* building load ``P_load`` -- mean over the step that has just ended (EnergyPlus convention, *average/past*);
* PV power ``P_pv``         -- instantaneous sample (*instant*);
* battery power ``P_bat``   -- command for the step that starts (*average/ahead*);
* price ``c``               -- valid from its time stamp until replaced (*hold*), published every 5 min.

All signals are analytic or piecewise constant, so the exact energy and cost of
every meter interval are known (integrated at 1-s resolution). The meter only
sees the time-stamped values a co-simulation would deliver, and only those
already published (a causal, run-time meter). Five ways of turning them into an
interval value are compared; a tool that exchanges bare time-stamped numbers
must apply one rule to every signal, whereas TIDE applies to each signal the rule
its declared time meaning implies:

1. latest value, held (what HELICS and mosaik deliver by default),
2. linear interpolation between time-stamped values (values treated as instants),
3. resampling, mean of the values stamped in [t-h, t) (pandas default bins),
4. resampling, mean of the values stamped in (t-h, t] (right-closed bins),
5. TIDE (``pycosim.core.messages.Signal``, the implementation used at run time).

Costs are formed as the product of the interval means of net load and price, as
the meters in the paper do; the error that remains for TIDE when the price
changes inside a meter step is the covariance of load and price within the step.
Per-interval errors are reported along with the net error over three days, and a
tariff whose peak starts at 16:30 (inside an hourly meter step) is included.

Output: results/r1_alignment_methods.csv, results/r1_alignment_methods.json
"""
from __future__ import annotations

import json
import math
from bisect import bisect_right

import numpy as np
import pandas as pd

from common import OUT

from pycosim.core.messages import MISSING, Signal

T0 = pd.Timestamp("2023-07-17")  # Monday
DAYS = 3
T_END = DAYS * 86400
DT = 1.0  # truth resolution [s]
TAU = np.arange(0.0, T_END, DT)
HOUR = (TAU % 86400) / 3600.0
WEEKDAY = (TAU // 86400).astype(int) < 5  # Mon-Wed


# --------------------------------------------------------------- the truth
def load_w(tau):
    return 1000.0 * (50 + 30 * np.sin(2 * np.pi * (tau / 86400.0 - 0.3)) + 12 * np.sin(2 * np.pi * tau / 10800.0))


def load_mean(a, b):
    w1, w2 = 2 * math.pi / 86400.0, 2 * math.pi / 10800.0
    integral = 50 * (b - a)
    integral += 30 * (-math.cos(w1 * b - 2 * math.pi * 0.3) + math.cos(w1 * a - 2 * math.pi * 0.3)) / w1
    integral += 12 * (-math.cos(w2 * b) + math.cos(w2 * a)) / w2
    return 1000.0 * integral / (b - a)


def pv_w(tau):
    h = (np.asarray(tau) % 86400) / 3600.0
    return 30000.0 * np.clip(np.sin(np.pi * (h - 6.0) / 13.0), 0.0, None) * ((h >= 6) & (h <= 19))


def battery_w(tau):
    """+ charging (adds to the load), - discharging; schedule changes on full hours, weekdays only."""
    tau = np.asarray(tau, dtype=float)
    h = (tau % 86400) / 3600.0
    wd = (tau // 86400).astype(int) < 5
    return np.where(wd & (h >= 10) & (h < 14), 20000.0, 0.0) + np.where(wd & (h >= 16) & (h < 20), -25000.0, 0.0)


_RTP = 0.12 + 0.06 * np.sin(np.arange(2000) * 2 * np.pi / 288) + np.random.default_rng(7).normal(0, 0.02, 2000)


def price(tau, name):
    tau = np.asarray(tau, dtype=float)
    h = (tau % 86400) / 3600.0
    wd = (tau // 86400).astype(int) < 5
    if name == "TOU":
        return np.where(wd & (h >= 16) & (h < 21), 0.30, 0.10)
    if name == "TOU 16:30":  # the peak starts and ends inside an hourly meter step
        return np.where(wd & (h >= 16.5) & (h < 21.5), 0.30, 0.10)
    block = (tau // 300).astype(int)
    return np.maximum(_RTP[block % len(_RTP)], 0.01)


PRICES = ["TOU", "TOU 16:30", "RTP 5 min"]
NET_TRUE = load_w(TAU) - pv_w(TAU) + battery_w(TAU)


# ------------------------------------------------------------ the messages
class Stream:
    """Time-stamped values of one signal as a conventional tool would deliver them, plus its TIDE signal."""

    def __init__(self, kind, interval, step):
        self.stamps, self.values = [], []
        self.sig = Signal("x", kind, interval, float(step), None)

    def add(self, s, v, a=None, b=None):
        self.stamps.append(float(s))
        self.values.append(float(v))
        self.sig.append(len(self.stamps) - 1, float(v), a if a is not None else float(s), b)

    def upto(self, t):
        """Index of the last message published at or before t (-1: none)."""
        return bisect_right(self.stamps, t) - 1


def make_streams(h_p, price_name):
    hp = h_p * 60.0
    load, pv, bat, c = Stream("average", "past", hp), Stream("instant", None, hp), \
        Stream("average", "ahead", hp), Stream("hold", None, 300.0)
    for k in range(0, int(T_END / hp) + 1):
        s = k * hp
        if k >= 1:
            load.add(s, load_mean(s - hp, s), s - hp, s)
        pv.add(s, float(pv_w(s)))
        bat.add(s, float(battery_w(s)), s, s + hp)
    for k in range(0, int(T_END / 300.0) + 1):
        c.add(k * 300.0, float(price(k * 300.0, price_name)))
    return {"load": (load, +1), "pv": (pv, -1), "bat": (bat, +1)}, c


# ------------------------------------------------------------------ methods
def interval_value(stream, method, t0, t1):
    """Mean of a signal over [t0, t1) as reconstructed by one method, from messages published by t1."""
    j = stream.upto(t1)
    if j < 0:
        return 0.0
    st, vs = stream.stamps[: j + 1], stream.values[: j + 1]
    if method == "latest":
        return vs[-1]
    if method == "linear":
        grid = np.arange(t0, t1, 10.0) + 5.0
        return float(np.interp(grid, st, vs).mean())
    if method in ("resample_left", "resample_right"):
        if method == "resample_left":
            sel = [v for s, v in zip(st, vs) if t0 <= s < t1]
        else:
            sel = [v for s, v in zip(st, vs) if t0 < s <= t1]
        return float(np.mean(sel)) if sel else vs[-1]
    if method == "tide":
        v, _cov, _ids = stream.sig.window(t0, t1, upto=j)
        return 0.0 if v is MISSING else float(v)
    raise ValueError(method)


def interval_cost_linear(streams, cstream, t0, t1):
    """Linear interpolation keeps the time profile, so its cost is the integral of the product."""
    grid = np.arange(t0, t1, 10.0) + 5.0
    net = np.zeros_like(grid)
    for stream, sign in streams.values():
        j = stream.upto(t1)
        if j >= 0:  # no message yet: contributes 0, as in interval_value
            net += sign * np.interp(grid, stream.stamps[: j + 1], stream.values[: j + 1])
    j = cstream.upto(t1)
    cc = np.interp(grid, cstream.stamps[: j + 1], cstream.values[: j + 1])
    return float((net * cc).mean() * (t1 - t0) / 3.6e6)


METHODS = {"latest": "Latest value, held", "linear": "Linear interpolation",
           "resample_left": "Resampling, [t-h, t) bins", "resample_right": "Resampling, (t-h, t] bins",
           "tide": "TIDE (declared time meanings)"}


def evaluate(h_p, h_c, price_name):
    streams, cstream = make_streams(h_p, price_name)
    hc = h_c * 60.0
    c_true = price(TAU, price_name)
    rows = []
    ends = np.arange(hc, T_END + 1e-9, hc)
    e_true = np.array([NET_TRUE[int(t - hc):int(t)].sum() * DT / 3.6e6 for t in ends])
    k_true = np.array([(NET_TRUE[int(t - hc):int(t)] * c_true[int(t - hc):int(t)]).sum() * DT / 3.6e6 for t in ends])
    for method in METHODS:
        e_est, k_est = [], []
        for t in ends:
            t0 = t - hc
            net = sum(sign * interval_value(s, method, t0, t) for s, sign in streams.values())
            cmean = interval_value(cstream, method, t0, t)
            e_est.append(net * hc / 3.6e6)
            if method == "linear":
                k_est.append(interval_cost_linear(streams, cstream, t0, t))
            else:
                k_est.append(net * cmean * hc / 3.6e6)
        e_est, k_est = np.array(e_est), np.array(k_est)
        scale_e, scale_k = np.abs(e_true).mean(), np.abs(k_true).mean()
        rows.append({
            "price": price_name, "h_producer_min": h_p, "h_meter_min": h_c, "method": method,
            "method_label": METHODS[method], "intervals": len(ends),
            "energy_true_kWh": float(e_true.sum()), "cost_true_usd": float(k_true.sum()),
            "net_energy_err_pct": float(100 * (e_est.sum() / e_true.sum() - 1)),
            "net_cost_err_pct": float(100 * (k_est.sum() / k_true.sum() - 1)),
            # per-interval errors, as % of the mean absolute interval value (robust when an interval is near zero)
            "interval_energy_err_max_pct": float(100 * np.abs(e_est - e_true).max() / scale_e),
            "interval_energy_err_mean_pct": float(100 * np.abs(e_est - e_true).mean() / scale_e),
            "interval_cost_err_max_pct": float(100 * np.abs(k_est - k_true).max() / scale_k),
            "interval_cost_err_mean_pct": float(100 * np.abs(k_est - k_true).mean() / scale_k),
            "interval_cost_err_max_usd": float(np.abs(k_est - k_true).max()),
        })
    return rows


def product_of_means_example():
    """Worked example: 0 and 100 kW over two 30-min halves at 0.10 and 0.30 $/kWh."""
    exact = 0.0 * 0.5 * 0.10 + 100.0 * 0.5 * 0.30
    means = (0.0 + 100.0) / 2 * (0.10 + 0.30) / 2 * 1.0
    return {"exact_usd": exact, "product_of_hourly_means_usd": means, "error_pct": 100 * (means / exact - 1)}


def main():
    combos = [(15, 15), (15, 60), (5, 60), (60, 15)]
    rows = []
    for price_name in PRICES:
        for h_p, h_c in combos:
            r = evaluate(h_p, h_c, price_name)
            rows += r
            for x in r:
                print({k: (round(v, 4) if isinstance(v, float) else v) for k, v in x.items()
                       if k in ("price", "h_producer_min", "h_meter_min", "method", "net_energy_err_pct",
                                "net_cost_err_pct", "interval_cost_err_max_pct")}, flush=True)
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "r1_alignment_methods.csv", index=False)
    ok = df[df["h_meter_min"] >= df["h_producer_min"]]
    summary = {
        "worst_abs_errors_meter_not_faster": {
            m: {
                "net_energy_pct": float(g["net_energy_err_pct"].abs().max()),
                "net_cost_pct": float(g["net_cost_err_pct"].abs().max()),
                "interval_energy_max_pct": float(g["interval_energy_err_max_pct"].max()),
                "interval_cost_max_pct": float(g["interval_cost_err_max_pct"].max()),
            } for m, g in ok.groupby("method")},
        "tide_by_price_meter_not_faster": {
            p: {"net_cost_pct": float(g["net_cost_err_pct"].abs().max()),
                "interval_cost_max_pct": float(g["interval_cost_err_max_pct"].max()),
                "interval_cost_mean_pct": float(g["interval_cost_err_mean_pct"].max())}
            for p, g in ok[ok["method"] == "tide"].groupby("price")},
        "worked_example": product_of_means_example(),
    }
    (OUT / "r1_alignment_methods.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
