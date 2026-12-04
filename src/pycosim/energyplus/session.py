"""Turn EnergyPlus' callback-driven run into a lock-step, steppable process.

EnergyPlus owns its time loop and calls Python back at fixed points. To let an
external master decide *when* EnergyPlus may advance, the session blocks
inside the callback at the beginning of every zone time step:

.. code-block:: text

    EnergyPlus (worker)                         master (CoSimulation)
    -------------------                         ---------------------
    end of step k-1  -> snapshot outputs
    begin of step k  -> send ("obs", t_k, y)  ->  output(t_k) returns y
                       ... blocked ...            other components step
                    <- recv ("act", u)        <-  update(t_k, u)
    set actuators u, simulate [t_k, t_k+dt)

Outputs are read in ``callback_end_zone_timestep_after_zone_reporting`` so
that the value observed at master time ``t_k`` is exactly the value
EnergyPlus reports with time stamp ``t_k`` in its own output files.
Timestamps are built from (month, day, hour, zone time-step number) because
``current_time``/``minutes`` follow adaptive HVAC sub-steps.

This module must only depend on the standard library (it runs inside the
light-weight worker process).
"""
from __future__ import annotations

import glob
import math
import os
import re
import traceback
from typing import Any, Dict, List, Optional, Tuple

RUN_PERIOD_WEATHER = 3  # EnergyPlus KindOfSim for weather-file run periods
_METER_FACTORS = {"J": None, "W": "rate", "kW": "rate_k", "kWh": 1.0 / 3.6e6, "Wh": 1.0 / 3600.0, "MJ": 1e-6}

# eplusout.rdd lines: "Zone,Average,Zone Mean Air Temperature [C]" (regular format) or
# "Output:Variable,*,Zone Mean Air Temperature,hourly; !- Zone Average [C]" (IDF format)
_RDD_REGULAR = re.compile(r"^\s*(Zone|HVAC)\s*,\s*(Average|Sum)\s*,\s*(.+?)\s*\[(.*)\]\s*$", re.IGNORECASE)
_RDD_IDF = re.compile(r"^\s*Output:Variable\s*,\s*\*\s*,\s*(.+?)\s*,.*!-\s*(Zone|HVAC)\s+(Average|Sum)\s*\[(.*)\]",
                      re.IGNORECASE)


def parse_variable_dictionary(text: str) -> Dict[str, Tuple[str, str, str]]:
    """``{variable name (lower case): ("Average" | "Sum", unit, "Zone" | "HVAC")}`` from an ``.rdd`` file.

    EnergyPlus declares for every output variable whether it reports the
    average or the sum over a reporting interval, and whether it is updated
    at the zone time step or at every (shorter) HVAC system time step; this is
    the authoritative source of a variable's time meaning.
    """
    out: Dict[str, Tuple[str, str, str]] = {}
    for line in text.splitlines():
        m = _RDD_REGULAR.match(line)
        if m:
            out[m.group(3).strip().lower()] = (m.group(2).capitalize(), m.group(4).strip(),
                                               "HVAC" if m.group(1).upper() == "HVAC" else "Zone")
            continue
        m = _RDD_IDF.match(line)
        if m:
            out[m.group(1).strip().lower()] = (m.group(3).capitalize(), m.group(4).strip(),
                                               "HVAC" if m.group(2).upper() == "HVAC" else "Zone")
    return out


class _Detach(Exception):
    pass


class EPlusSession:
    """Runs one EnergyPlus simulation and exchanges data over ``channel``.

    ``channel`` needs ``send(obj)`` and ``recv()`` (a multiprocessing
    connection or a pair of queues).
    """

    def __init__(self, api, cfg: Dict[str, Any], channel):
        self.api = api
        self.cfg = cfg
        self.channel = channel
        self.sensors: Dict[str, Tuple[str, str]] = {k: tuple(v) for k, v in cfg.get("sensors", {}).items()}
        self.meters: Dict[str, Tuple[str, str]] = {k: tuple(v) for k, v in cfg.get("meters", {}).items()}
        self.internals: Dict[str, Tuple[str, str]] = {k: tuple(v) for k, v in cfg.get("internal_variables", {}).items()}
        self.actuators: Dict[str, Tuple[str, str, str]] = {k: tuple(v) for k, v in cfg.get("actuators", {}).items()}
        self.mode = cfg.get("mode", "cosim")
        # exchange with the master every `every` zone time steps; outputs are aggregated in between
        self.every = max(int(cfg.get("exchange_every", 1) or 1), 1)
        self.aggregate: Dict[str, str] = dict(cfg.get("aggregate", {}))
        # sensors whose time meaning the user declared; all others are typed from EnergyPlus' variable dictionary
        self.declared_kinds = set(cfg.get("declared_kinds", []))
        # HVAC-level variables change at every system sub-step: {sensor: "Sum" | "Average"}, accumulated over them
        self.hvac_sensors: Dict[str, str] = {}
        self._sys_acc: Dict[str, float] = {}
        self._sys_hours = 0.0
        self._acc: Dict[str, float] = {}
        self._n_acc = 0
        self._since = 0
        self._last_act: Dict[str, Any] = {}
        self.skip_until: Optional[Tuple[int, int, int, int]] = tuple(cfg["skip_until"]) if cfg.get("skip_until") else None
        self.resolved = False
        self.failed = False
        self.detached = False
        self.snapshot: Optional[Dict[str, float]] = None
        self.n_obs = 0
        self.n_per_hour = 0
        self.dt_s = 0.0
        self.h_sens: Dict[str, int] = {}
        self.h_met: Dict[str, int] = {}
        self.h_int: Dict[str, int] = {}
        self.h_act: Dict[str, int] = {}
        self.internal_values: Dict[str, float] = {}

    # --------------------------------------------------------------- running
    def run(self) -> int:
        api = self.api
        state = api.state_manager.new_state()
        self.state = state
        try:
            api.runtime.set_console_output_status(state, bool(self.cfg.get("verbose", False)))
        except Exception:  # very old API versions
            pass
        for var, key in self.sensors.values():
            api.exchange.request_variable(state, var, key)
        api.runtime.callback_begin_zone_timestep_after_init_heat_balance(state, self._on_begin)
        api.runtime.callback_end_zone_timestep_after_zone_reporting(state, self._on_end)
        if self.sensors and hasattr(api.runtime, "callback_end_system_timestep_after_hvac_reporting"):
            api.runtime.callback_end_system_timestep_after_hvac_reporting(state, self._on_system_end)
        rc = api.runtime.run_energyplus(state, list(self.cfg["args"]))
        if not self.failed:
            self.channel.send(("done", int(rc), self.snapshot, self.n_obs))
        try:
            api.state_manager.delete_state(state)
        except Exception:
            pass
        return int(rc)

    # ------------------------------------------------------------- callbacks
    def _on_begin(self, state) -> None:
        if self.failed or self.detached:
            return
        try:
            ex = self.api.exchange
            if not ex.api_data_fully_ready(state):
                return
            if ex.kind_of_sim(state) != RUN_PERIOD_WEATHER:
                return
            if not self.resolved:
                self._resolve(state)
                if self.failed or self.detached:
                    return
            if ex.warmup_flag(state):
                return
            stamp = self._stamp(state)
            if self.skip_until is not None:
                if stamp < self.skip_until:
                    return
                self.skip_until = None
            if self.every > 1:
                exchange = self._since % self.every == 0
                self._since += 1
                if not exchange:  # free-running sub-step: keep the last commands
                    if self._last_act:
                        self._apply(state, self._last_act)
                    return
                obs = self._aggregated() if self._n_acc else (
                    self.snapshot if self.snapshot is not None else self._read(state))
            else:
                obs = self.snapshot if self.snapshot is not None else self._read(state)
            self.channel.send(("obs", stamp, obs))
            self.n_obs += 1
            msg = self.channel.recv()
            kind = msg[0]
            if kind == "act":
                self._apply(state, msg[1])
                if self.every > 1:
                    self._last_act = dict(msg[1])
            elif kind == "detach":
                self._detach(state)
            else:
                raise RuntimeError(f"unexpected message {kind!r}")
        except _Detach:
            pass
        except (EOFError, BrokenPipeError, ConnectionResetError, OSError):
            # master went away -> nothing left to do
            self._fail_silently(state)
        except Exception:
            self._report("exception", traceback.format_exc())
            self._fail_silently(state)

    def _on_end(self, state) -> None:
        if not self.resolved or self.failed or self.detached:
            return
        try:
            if self.api.exchange.kind_of_sim(state) != RUN_PERIOD_WEATHER:
                return
            self.snapshot = self._read(state)
            if self.every > 1 and self.skip_until is None and self._since > 0:
                self._accumulate(self.snapshot)
        except Exception:
            self._report("exception", traceback.format_exc())
            self._fail_silently(state)

    def _on_system_end(self, state) -> None:
        """Accumulate HVAC-level variables over the system sub-steps of a zone time step.

        EnergyPlus may split a zone time step into shorter HVAC steps. A value
        read at the end of the zone step then describes only the last of them;
        EnergyPlus' own reports sum (``Sum``) or time-average (``Average``)
        them, and so does this accumulator.
        """
        if not self.hvac_sensors or not self.resolved or self.failed or self.detached:
            return
        try:
            ex = self.api.exchange
            if ex.kind_of_sim(state) != RUN_PERIOD_WEATHER:
                return
            dt = float(ex.system_time_step(state))
            acc = self._sys_acc
            for name, report in self.hvac_sensors.items():
                v = float(ex.get_variable_value(state, self.h_sens[name]))
                acc[name] = acc.get(name, 0.0) + (v if report == "Sum" else v * dt)
            self._sys_hours += dt
        except Exception:
            self._report("exception", traceback.format_exc())
            self._fail_silently(state)

    # ---------------------------------------------------------- aggregation
    def _accumulate(self, values: Dict[str, float]) -> None:
        acc = self._acc
        for name, v in values.items():
            how = self.aggregate.get(name, "last")
            if how in ("average", "amount"):
                acc[name] = acc.get(name, 0.0) + float(v)
            else:
                acc[name] = v
        self._n_acc += 1

    def _aggregated(self) -> Dict[str, float]:
        out = {}
        n = self._n_acc
        for name, v in self._acc.items():
            out[name] = v / n if self.aggregate.get(name) == "average" else v
        self._acc = {}
        self._n_acc = 0
        return out

    # --------------------------------------------------------------- helpers
    def _stamp(self, state) -> Tuple[int, int, int, int]:
        ex = self.api.exchange
        step = ex.zone_time_step_number(state)
        minute = int(round((step - 1) * 60.0 / self.n_per_hour))
        return (ex.month(state), ex.day_of_month(state), ex.hour(state), minute)

    def _resolve(self, state) -> None:
        ex = self.api.exchange
        self.n_per_hour = int(ex.num_time_steps_in_hour(state))
        self.dt_s = 3600.0 / self.n_per_hour
        missing: List[Tuple[str, Tuple[str, ...]]] = []
        for name, (var, key) in self.sensors.items():
            h = ex.get_variable_handle(state, var, key)
            (missing.append(("sensor", name, (var, key))) if h < 0 else self.h_sens.__setitem__(name, h))
        for name, (meter, _unit) in self.meters.items():
            h = ex.get_meter_handle(state, meter)
            (missing.append(("meter", name, (meter,))) if h < 0 else self.h_met.__setitem__(name, h))
        for name, (var, key) in self.internals.items():
            h = ex.get_internal_variable_handle(state, var, key)
            (missing.append(("internal_variable", name, (var, key))) if h < 0 else self.h_int.__setitem__(name, h))
        for name, (ctype, control, key) in self.actuators.items():
            h = ex.get_actuator_handle(state, ctype, control, key)
            (missing.append(("actuator", name, (ctype, control, key))) if h < 0 else self.h_act.__setitem__(name, h))
        self.resolved = True
        if self.mode == "list_handles" or missing:
            try:
                available = ex.list_available_api_data_csv(state)
                if isinstance(available, bytes):
                    available = available.decode("utf-8", errors="replace")
            except Exception:
                available = ""
            if self.mode == "list_handles":
                self.channel.send(("handles", available))
                self._detach(state, raise_=False)
                self.failed = True  # suppress further messages; "done" not needed
                return
            self.channel.send(("error", "handles", missing, available))
            self.failed = True
            self._try_stop(state)
            return
        for name, h in self.h_int.items():
            self.internal_values[name] = ex.get_internal_variable_value(state, h)
        variable_types = self._variable_types()
        info = {
            "timesteps_per_hour": self.n_per_hour,
            "internal_variables": dict(self.internal_values),
            "variable_types": variable_types,
        }
        self.channel.send(("ready", info))

    # ------------------------------------------------------- time meanings
    def _output_files(self, suffix: str) -> List[str]:
        """Candidate paths of an EnergyPlus output file (e.g. ``"rdd"``) in the run's output folder."""
        args = [str(a) for a in self.cfg.get("args", [])]
        out_dir, prefix = ".", "eplus"
        for i, a in enumerate(args[:-1]):
            if a in ("-d", "--output-directory"):
                out_dir = args[i + 1]
            elif a in ("-p", "--output-prefix"):
                prefix = args[i + 1]
        names = [os.path.join(out_dir, f"{prefix}out.{suffix}"), os.path.join(out_dir, f"{prefix}.{suffix}")]
        return names + sorted(glob.glob(os.path.join(out_dir, f"*.{suffix}")))

    def _variable_types(self) -> Dict[str, Dict[str, Optional[str]]]:
        """Report type (``Average``/``Sum``) and unit of every sensor, from EnergyPlus' ``.rdd`` file.

        Sensors whose kind was not declared by the user are aggregated over
        sub-steps by this type: ``Sum`` variables are totals over the step
        (time meaning ``amount``), ``Average`` variables are means
        (``average``). A sensor missing from the dictionary gets ``None``;
        the master then asks for an explicit declaration.
        """
        table: Dict[str, Tuple[str, str, str]] = {}
        for path in self._output_files("rdd"):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    table = parse_variable_dictionary(fh.read())
            except OSError:
                continue
            if table:
                break
        types: Dict[str, Dict[str, Optional[str]]] = {}
        for name, (var, _key) in self.sensors.items():
            report, unit, level = table.get(var.strip().lower(), (None, None, None))
            types[name] = {"report": report, "unit": unit, "level": level}
            if report is not None and name not in self.declared_kinds:
                self.aggregate[name] = "amount" if report == "Sum" else "average"
            if level == "HVAC" and report is not None:
                self.hvac_sensors[name] = report
        return types

    def _read(self, state) -> Dict[str, float]:
        ex = self.api.exchange
        out: Dict[str, float] = {}
        for name, h in self.h_sens.items():
            out[name] = ex.get_variable_value(state, h)
        if self.hvac_sensors and self._sys_hours > 0.0:
            for name, report in self.hvac_sensors.items():
                total = self._sys_acc.get(name, 0.0)
                out[name] = total if report == "Sum" else total / self._sys_hours
            self._sys_acc = {}
            self._sys_hours = 0.0
        for name, h in self.h_met.items():
            value = ex.get_meter_value(state, h)
            unit = self.meters[name][1]
            factor = _METER_FACTORS.get(unit)
            if factor == "rate":
                value = value / self.dt_s
            elif factor == "rate_k":
                value = value / self.dt_s / 1000.0
            elif factor is not None:
                value = value * factor
            out[name] = value
        out.update(self.internal_values)
        return out

    def _apply(self, state, values: Dict[str, Any]) -> None:
        ex = self.api.exchange
        for name, value in values.items():
            h = self.h_act[name]
            if value is None or (isinstance(value, float) and math.isnan(value)):
                ex.reset_actuator(state, h)
            else:
                ex.set_actuator_value(state, h, float(value))

    def _detach(self, state, raise_: bool = True) -> None:
        self.detached = True
        self._try_stop(state)
        if raise_:
            raise _Detach()

    def _try_stop(self, state) -> None:
        stop = getattr(self.api.runtime, "stop_simulation", None)
        if stop is not None:
            try:
                stop(state)
            except Exception:
                pass

    def _report(self, kind: str, text: str) -> None:
        try:
            self.channel.send(("error", kind, text))
        except Exception:
            pass

    def _fail_silently(self, state) -> None:
        self.failed = True
        self._try_stop(state)
