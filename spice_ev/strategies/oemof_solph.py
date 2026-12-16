import contextlib
from copy import copy, deepcopy
from datetime import timedelta
import io
import json
import logging
from pathlib import Path
from time import perf_counter
import warnings

import numpy as np
import oemof.solph as solph
import pandas as pd
import pyomo.environ as po

from spice_ev import costs, util
from spice_ev.events import FixedLoad, GridOperatorSignal, LocalEnergyGeneration
from spice_ev.oemof_objective import (
    get_energy_price, get_gc_rates, get_objective_rates, get_price_components, get_window_steps,
    read_objective)
from spice_ev.strategy import Strategy


class OemofSolph(Strategy):
    """ Create and solve energy system with oemof, then apply the planned power. """
    def __init__(self, components, start_time, **kwargs):
        t_start = perf_counter()
        # desired SoC at departure is a soft constraint, shortfall is penalized (per kWh):
        # at least DESIRED_SOC_PENALTY, at least FACTOR times the highest saving per kWh
        self.FORCE_DESIRED_SOC = True
        self.DESIRED_SOC_PENALTY = 10
        self.DESIRED_SOC_PENALTY_FACTOR = 2
        # fallback cost of peak power per GC (€/kW·a, not annualized), avoids arbitrary peaks
        # at GCs without other per-kW cost term
        self.PEAK_POWER_COST = 1
        # cost of auxiliary flows (avoids cycle charging): factor times cheapest energy price
        self.AUX_FLOW_COST_FACTOR = 1e-4
        self.SOLVER = "cbc"
        # log CBC iteration count at most every SOLVER_LOG_INTERVAL seconds (0: off)
        self.SOLVER_LOG_INTERVAL = 30
        # warn when applying the plan: charge capped by GC limit (kW), SoC off plan
        self.CAP_WARNING_POWER = 0.01
        self.SOC_DEVIATION_WARNING = 0.01
        super().__init__(components, start_time, **kwargs)
        self.description = "oemof"
        # opportunity charging not supported (charging at unknown stations is not modeled)
        if any(cs_id.split("_")[-1] == "opps" for cs_id in self.world_state.charging_stations):
            raise Exception("Opportunity stations are defined in electrified stations. The "
                            "oemof-solph strategy is only valid for depot stations. "
                            "Simulation aborted.")
        # objective settings per GC (see oemof_objective.json)
        # objective file: oemof_objective in SpiceEV, oemof_objective_path in SimBA
        gc_settings = read_objective(
            kwargs.get("oemof_objective") or kwargs.get("oemof_objective_path"),
            self.world_state.grid_connectors.keys())
        # price components contained in the price signals per GC (set by SimBA)
        price_components = get_price_components(
            kwargs.get("oemof_price_components"), gc_settings.keys())
        # cost calculation after the simulation, independent of electricity_costs_method
        cost_method = (kwargs.get("cost_calculation_method_deps")
                       or costs.DEFAULT_COST_CALCULATION["oemof_solph"])
        # capex rates (grid connection, storage sizing) per GC, computed by SimBA
        capex_rates = get_objective_rates(kwargs.get("oemof_objective_rates"), gc_settings)
        # cost parameter file: -cp in SpiceEV, cost_parameters_path in SimBA
        price_sheet_path = kwargs.get("cost_parameters_file") or kwargs.get(
            "cost_parameters_path")
        price_sheet = dict()
        if price_sheet_path is not None:
            with open(price_sheet_path) as f:
                price_sheet = json.load(f)
        elif any(s["energy_charges"]["weight"] > 0 for s in gc_settings.values()):
            raise Exception("oemof_solph needs a cost parameter file (cost_parameters_file)")
        # needed in step to get index of precomputed SoC
        self.start_time = start_time
        # precomputed SoC per battery and time step (end of step)
        self.batteries = {"stationary": dict(), "vehicle": dict()}
        # planned grid-side power per battery and time step (kW, positive: drawn from GC)
        self.power = {"stationary": dict(), "vehicle": dict()}
        # components / GCs already warned about plan deviation / capped charging
        self.deviation_warned = set()
        self.cap_warned = set()
        # optimized capacity per stationary battery ID (storage sizing only), read by SimBA
        self.storage_capacities = dict()

        n_intervals = kwargs["n_intervals"]
        if n_intervals == 0:
            return

        time_index = pd.date_range(
            start=start_time,
            end=kwargs["stop_time"],
            freq=kwargs["interval"],
            inclusive="both",
        )
        assert len(time_index) - 1 == n_intervals, (
            f"Length mismatch: index {len(time_index)} vs n_intervals {n_intervals}")

        def time_to_index(datetime):
            return -((start_time - datetime) // self.interval)

        # get GC info for whole simulation from events
        # (price signals only used for variable_*, otherwise prices from cost parameter file)
        gc_update = {gc_id: {
            "max_power": gc.max_power,
            "scalar": True,
            "fixed_load": dict(),
            "generation": dict(),
            # from price signals, NaN before first signal
            "price": pd.Series(np.nan, index=time_index[:-1], dtype=float),
        } for gc_id, gc in self.world_state.grid_connectors.items()}
        gc_events = kwargs["events"].grid_operator_signals
        for event in sorted(gc_events, key=lambda ev: ev.start_time):
            if type(event) is not GridOperatorSignal:
                # ignore schedule (type VehicleEvent)
                continue
            gc_id = event.grid_connector_id
            if gc_id not in gc_update:
                # GC not part of this strategy's world state
                continue
            # events before scenario start apply from the first time step
            idx = max(time_to_index(event.start_time), 0)
            method = gc_settings[gc_id]["electricity_costs_method"]["value"]
            if event.cost is not None and method.startswith("variable"):
                if event.cost["type"] != "fixed":
                    raise Exception(f"oemof_objective: GC {gc_id}: {method} needs fixed prices "
                                    f"in price signals, got {event.cost}")
                gc_update[gc_id]["price"].iloc[idx:] = event.cost["value"]
            # set max power from event, never above static GC max power (as in Strategy.step)
            event_power = event.max_power
            static_power = self.world_state.grid_connectors[gc_id].max_power
            if event_power is not None and static_power is not None:
                event_power = min(event_power, static_power)
            gc_power = gc_update[gc_id]["max_power"]
            if gc_power is not None:
                if event_power is not None:
                    if not gc_update[gc_id]["scalar"]:
                        gc_power.iloc[idx:] = event_power
                    elif gc_power != event_power:
                        # was scalar, but changed: change to list
                        gc_power = pd.Series(gc_power, index=time_index)
                        gc_power.iloc[idx:] = event_power
                        gc_update[gc_id]["max_power"] = gc_power
                        gc_update[gc_id]["scalar"] = False
                    # scalar and unchanged: nothing to do
            elif event_power is not None:
                # connector power not set before
                gc_power = pd.Series(1e9, index=time_index)
                gc_power.iloc[idx:] = event_power
                gc_update[gc_id]["max_power"] = gc_power
                gc_update[gc_id]["scalar"] = False

        # fixed loads
        for name, load_list in kwargs["events"].fixed_load_lists.items():
            gc_id = load_list.grid_connector_id
            if gc_id not in gc_update:
                continue
            series = pd.Series(0.0, index=time_index)
            for event in load_list.get_events(name, FixedLoad):
                idx = max(time_to_index(event.start_time), 0)
                series.iloc[idx:] = event.value
            gc_update[gc_id]["fixed_load"][name] = series

        # fixed generation
        for name, gen_list in kwargs["events"].local_generation_lists.items():
            gc_id = gen_list.grid_connector_id
            if gc_id not in gc_update:
                continue
            series = pd.Series(0.0, index=time_index)
            for event in gen_list.get_events(name, LocalEnergyGeneration):
                idx = max(time_to_index(event.start_time), 0)
                series.iloc[idx:] = event.value
            gc_update[gc_id]["generation"][name] = series

        # vehicle info: when driving (with which power), when connected to which CS
        vehicle_models = dict()
        # CS -> Vehicle -> connection info
        cs_models = dict()
        for v_id, vehicle in self.world_state.vehicles.items():
            vehicle_models[v_id] = {
                "spent": 0,  # SoC delta since last charge
                # ("drive", SoC delta, arrival time) / ("charge", start, end, CS ID)
                "sequence": [],
                "desired": pd.Series(0.0, index=time_index),  # desired SoC at departure
                "driving": pd.Series(0.0, index=time_index),  # energy drain while driving
                "charging": pd.Series(0, index=time_index),  # mark when connected
                "connected": vehicle.connected_charging_station,  # current CS
                "last_desired": (
                    vehicle.desired_soc
                    if vehicle.connected_charging_station and self.FORCE_DESIRED_SOC
                    else 0
                ),
                # last arrival / departure index
                "last_arrival": 0 if vehicle.connected_charging_station else None,
                "last_departure": None if vehicle.connected_charging_station else 0,
            }
            cs_id = vehicle.connected_charging_station
            if cs_id is None:
                continue
            cs_models.setdefault(cs_id, dict())[v_id] = pd.Series(0, index=time_index)

        # process driving events
        # vehicle ID -> time of first arrival with negative SoC (when starting fully charged)
        infeasible = dict()
        # GC ID -> energy charged by vehicles in simulated period (kWh, from grid)
        charged_energy = {gc_id: 0 for gc_id in gc_update}
        vehicle_events = kwargs["events"].vehicle_events
        for event in sorted(vehicle_events, key=lambda ev: ev.start_time):
            v_id = event.vehicle_id
            vehicle = self.world_state.vehicles.get(v_id)
            if vehicle is None:
                # unknown vehicle
                continue
            v_info = vehicle_models[v_id]
            if event.event_type == "arrival":
                cs_id = event.update.get("connected_charging_station")
                v_info["spent"] -= event.update.get("soc_delta", 0)
                if v_info["spent"] > 1 + self.EPS:
                    # more than a full battery used since last charge: negative SoC
                    infeasible.setdefault(v_id, event.start_time)
                if cs_id is None or cs_id not in self.world_state.charging_stations:
                    # not connected: treat as still driving
                    continue
                start_idx = time_to_index(event.start_time)
                if start_idx > 0 and start_idx == v_info["last_departure"]:
                    # arrival in same time step as last departure: no time step for driving
                    etd = event.update.get("estimated_time_of_departure")
                    if etd is not None and time_to_index(etd) <= start_idx + 1:
                        # too short to drive and charge: treat as still driving
                        # (consumption carried over to next arrival)
                        continue
                    # use first time step of standing time for driving
                    start_idx += 1
                cs_models.setdefault(cs_id, dict()).setdefault(
                    v_id, pd.Series(0, index=time_index))
                v_info["sequence"].append(("drive", v_info["spent"], event.start_time))
                if start_idx > 0:
                    # start_idx = 0: charging begins at scenario start -> no prior driving
                    last_departure = v_info["last_departure"]
                    if last_departure is None:
                        raise Exception(
                            f"{v_id}: arrival without departure {event.start_time.isoformat()}")
                    # steps > 0 guaranteed by same-time-step check above
                    steps = start_idx - last_departure
                    energy = v_info["spent"] * vehicle.battery.capacity * vehicle.battery.efficiency
                    avg_power = energy / steps * self.ts_per_hour
                    if any(v_info["driving"].iloc[last_departure:start_idx] > 0):
                        raise Exception(f"Vehicle {v_id}: multiple driving at same time")
                    v_info["driving"].iloc[last_departure:start_idx] = avg_power
                v_info["last_desired"] = (
                    event.update["desired_soc"] if self.FORCE_DESIRED_SOC else 0)
                v_info["connected"] = cs_id
                v_info["last_arrival"] = start_idx
                v_info["last_departure"] = None
                v_info["last_etd"] = event.update.get("estimated_time_of_departure")
                # energy to recharge at this GC (annual energy estimate, simulated period only)
                if start_idx < n_intervals:
                    gc_id = self.world_state.charging_stations[cs_id].parent
                    charged_energy[gc_id] += (
                        v_info["spent"] * vehicle.battery.capacity / vehicle.battery.efficiency)
                v_info["spent"] = 0
            elif event.event_type == "departure":
                cs_id = v_info["connected"]
                if cs_id is None:
                    # departure while not connected: no update (still driving)
                    continue
                start_idx = v_info["last_arrival"]
                if start_idx is None:
                    raise Exception(
                        f"{v_id}: departure without arrival {event.start_time.isoformat()}")
                end_idx = time_to_index(event.start_time)
                if end_idx < n_intervals:
                    # only set desired SoC if charging is finished before end of simulation
                    v_info["desired"].iloc[end_idx] = v_info["last_desired"]
                # mark times of charging with 1
                # add Series to notice double charges
                charging = pd.Series(0, index=time_index)
                charging.iloc[start_idx:end_idx] = 1
                v_info["charging"] += charging
                cs_models[cs_id][v_id] += charging
                v_info["sequence"].append(("charge", start_idx, end_idx, cs_id))
                v_info["last_arrival"] = None
                v_info["last_departure"] = end_idx
                v_info["connected"] = None

        if infeasible:
            # oemof storage can't go below zero: abort instead of returning a wrong plan
            details = ", ".join(f"{v_id} ({t.isoformat()})" for v_id, t in infeasible.items())
            logging.error(
                f"oemof-solph: {len(infeasible)} vehicle(s) reach negative SoC even when "
                f"starting fully charged: {details}")
            raise Exception("oemof-solph does not allow for negative SoC, scenario not feasible")

        for v_id, v_info in vehicle_models.items():
            # handle last interval
            last_arrival = v_info["last_arrival"]
            if last_arrival is not None:
                # still charging
                charging = pd.Series(0, index=time_index)
                charging.iloc[last_arrival:] = 1
                v_info["charging"] += charging
                cs_models[v_info["connected"]][v_id] += charging
                v_info["sequence"].append(
                    ("charge", last_arrival, n_intervals, v_info["connected"]))
                # desired SoC at estimated departure, at the latest at end of simulation
                etd = v_info.get("last_etd")
                end_idx = n_intervals if etd is None else min(time_to_index(etd), n_intervals)
                v_info["desired"].iloc[max(end_idx, last_arrival)] = v_info["last_desired"]
            # sanity checks
            if any(v_info["charging"] > 1):
                raise Exception(f"Vehicle {v_id}: multiple charging at same time")
            if any((v_info["charging"] > 0) & (v_info["driving"] > 0)):
                raise Exception(f"Vehicle {v_id}: charging and driving at same time")
        for cs_id, cs_v_info in cs_models.items():
            if any(sum(cs_v_info.values()) > 1):
                raise Exception(f"CS {cs_id}: multiple charging at same time")

        # each vehicle on its own must avoid negative SoC when charging with full CS power in
        # every standing time (GC limits ignored), otherwise the model is infeasible
        too_short = dict()
        for v_id, v_info in vehicle_models.items():
            vehicle = self.world_state.vehicles[v_id]
            battery = deepcopy(vehicle.battery)
            for step in v_info["sequence"]:
                if step[0] == "drive":
                    battery.soc -= step[1]
                    if battery.soc < -self.EPS:
                        too_short[v_id] = step[2]
                        break
                elif step[2] > step[1]:
                    cs_power = self.world_state.charging_stations[step[3]].max_power
                    battery.load(self.interval * (step[2] - step[1]), max_power=cs_power)
        if too_short:
            details = ", ".join(f"{v_id} ({t.isoformat()})" for v_id, t in too_short.items())
            logging.error(
                f"oemof-solph: {len(too_short)} vehicle(s) reach negative SoC even when charging "
                f"with full power whenever connected (standing time too short or initial SoC "
                f"too low): {details}")
            raise Exception("oemof-solph does not allow for negative SoC, scenario not feasible")

        # energy costs per GC: billing type from estimated annual grid import, rates from cost
        # file, annualized and weighted (objective in €/a)
        annual_factor = timedelta(days=365) / (n_intervals * self.interval)
        # peak load windows: path from strategy option, parsed only if needed
        time_windows = kwargs.get("time_windows")
        for gc_id, info in gc_update.items():
            settings = gc_settings[gc_id]
            method = settings["electricity_costs_method"]["value"]
            # grid import upper bound: generation not subtracted (simultaneity unknown before LP)
            import_pa = annual_factor * (
                charged_energy[gc_id]
                + sum(s.iloc[:-1].sum() for s in info["fixed_load"].values()) / self.ts_per_hour)
            generation_pa = annual_factor * sum(
                s.iloc[:-1].sum() for s in info["generation"].values()) / self.ts_per_hour
            gc = self.world_state.grid_connectors[gc_id]
            weights = {entry: settings[entry]["weight"] for entry in [
                "energy_charges", "capacity_charge", "grid_connection"]}
            energy_weight = weights["energy_charges"]
            # PV feed-in (only if generation can be fed in, see grid_feed_in_source)
            feed_in_source = settings["grid_feed_in_source"]["value"]
            feed_in = feed_in_source == "direct_pv_only" and bool(info["generation"])
            pv_nominal_power = sum(
                pv.nominal_power for pv in self.world_state.photovoltaics.values()
                if pv.parent == gc_id)
            if feed_in and pv_nominal_power == 0:
                warnings.warn(f"oemof: GC {gc_id}: local generation without PV nominal power, "
                              f"no feed-in remuneration")
            rates = get_gc_rates(
                price_sheet, gc_id, gc.grid_operator, gc.voltage_level,
                import_pa, weights, pv_nominal_power if feed_in else 0)
            grid_connection_rate = capex_rates[gc_id]["grid_connection"]
            price_info = f"{rates['energy_price']:.4f} €/kWh net"
            if method.startswith("variable"):
                price_series = info["price"]
                if price_series.isna().all():
                    # no price signals: constant price of GC if given, otherwise fixed rates
                    price_series = None
                    if gc.cost:
                        if gc.cost.get("type") != "fixed":
                            raise Exception(f"oemof_objective: GC {gc_id}: {method} needs fixed "
                                            f"prices in GC cost, got {gc.cost}")
                        price_series = pd.Series(gc.cost["value"], index=info["price"].index)
                elif price_series.isna().any():
                    warnings.warn(f"oemof: GC {gc_id}: no price before first price signal, "
                                  f"using first price")
                    price_series = price_series.bfill()
                # price signals and GC cost in ct/kWh -> €/kWh
                if price_series is not None:
                    price_series = price_series / 100
                price, components_info = get_energy_price(
                    rates, price_series, price_components[gc_id])
                price = np.asarray(price, dtype=float)
                price_info = (f"{price.min():.4f} to {price.max():.4f} €/kWh net "
                              f"({components_info})")
                info["cost"] = price * annual_factor * energy_weight
            else:
                info["cost"] = rates["energy_price"] * annual_factor * energy_weight
            # feed-in earns min(r, p(t)): feeding in while drawing from the grid never pays off
            info["feed_in_cost"] = -np.minimum(
                rates["feed_in_remuneration"] * annual_factor * energy_weight,
                info["cost"]) if feed_in else None
            feed_in_info = f"feed-in {feed_in_source}"
            if feed_in:
                feed_in_info += (f" (PV {pv_nominal_power:.0f} kWp, remuneration "
                                 f"{rates['feed_in_remuneration']:.4f} €/kWh net)")
            info["fee_type"] = rates["fee_type"]
            capacity_cost = rates["capacity_charge"] * weights["capacity_charge"]
            # peak load windows: capacity charge only on peak inside windows (True per step)
            info["window_steps"] = None
            window_info = ""
            if method.endswith("_w_plw") and capacity_cost > 0:
                if type(time_windows) is not dict:
                    if time_windows is None or not Path(time_windows).is_file():
                        raise Exception(
                            f"oemof_objective: GC {gc_id}: {method} with capacity_charge needs a "
                            f"time windows file (strategy option time_windows), not found: "
                            f"{time_windows}")
                    # parse once (sets self.time_windows, replaces year if not in file)
                    util.parse_time_windows(self, time_windows, start_time, check_gc=False)
                    time_windows = self.time_windows
                info["window_steps"] = get_window_steps(
                    time_windows, gc_id, rates["grid_operator"], rates["voltage_level"],
                    time_index[:-1])
                window_info = (f" on peak in peak load windows "
                               f"({sum(info['window_steps'])} of {n_intervals} time steps)")
            # cost of GC peaks (€/kW·a, annual rates: no annual factor)
            info["window_peak_cost"] = capacity_cost if info["window_steps"] else 0
            info["peak_cost"] = grid_connection_rate * weights["grid_connection"] + (
                0 if info["window_steps"] else capacity_cost)
            peak_cost_info = (
                f"capacity charge {rates['capacity_charge']:.2f} €/kW·a "
                f"(weight {weights['capacity_charge']}){window_info}, "
                f"grid connection {grid_connection_rate:.2f} €/kW·a "
                f"(weight {weights['grid_connection']})")
            if info["peak_cost"] == 0:
                # no cost term on overall peak (also with only capacity charge in windows)
                info["peak_cost"] = self.PEAK_POWER_COST
                peak_cost_info += f", fallback peak power cost {self.PEAK_POWER_COST} €/kW·a"
            # storage sizing: capacity of existing storage optimized (€/kWh·a, annual rate)
            sizing = settings["stationary_storage_sizing"]
            has_storage = any(b.parent == gc_id for b in self.world_state.batteries.values())
            info["sizing"] = sizing["weight"] > 0 and has_storage
            info["storage_cost"] = (
                capex_rates[gc_id]["stationary_storage_sizing"] * sizing["weight"]
                if info["sizing"] else 0)
            if sizing["weight"] > 0 and not has_storage:
                warnings.warn(f"oemof: GC {gc_id}: stationary_storage_sizing active, but no "
                              f"stationary storage at this GC, computed without storage")
            if info["sizing"] and not settings["stationary_storage_balanced"]["value"]:
                # sized storage always balanced: no free initial energy per invested kWh
                warnings.warn(f"oemof: GC {gc_id}: stationary_storage_sizing active, sized "
                              f"storage is always balanced (stationary_storage_balanced ignored)")
            if info["sizing"]:
                peak_cost_info += (
                    f", storage sizing {info['storage_cost']:.2f} €/kWh·a (weighted) within "
                    f"{sizing['min_capacity_kWh']} to {sizing['max_capacity_kWh']} kWh")
            import_info = f"estimated grid import {import_pa:.0f} kWh/a"
            if info["generation"]:
                import_info += f", local generation {generation_pa:.0f} kWh/a not subtracted"
            logging.info(
                f"oemof: GC {gc_id}: method {method} (cost calculation {cost_method}), "
                f"grid operator {rates['grid_operator']}, voltage level {rates['voltage_level']}, "
                f"{rates['fee_type']} ({import_info}), "
                f"energy price {price_info}, "
                f"weight {energy_weight}, annual factor {annual_factor:.2f}, {feed_in_info}, "
                f"{peak_cost_info}")

        # split into independent energy systems: GCs are coupled only by vehicles visiting
        # several of them (union-find over GC IDs)
        gc_group = {gc_id: gc_id for gc_id in self.world_state.grid_connectors}

        def find_group(gc_id):
            while gc_group[gc_id] != gc_id:
                gc_id = gc_group[gc_id]
            return gc_id

        vehicle_gcs = dict()
        for cs_id, cs_v_info in cs_models.items():
            gc_id = self.world_state.charging_stations[cs_id].parent
            for v_id in cs_v_info:
                vehicle_gcs.setdefault(v_id, set()).add(gc_id)
        for gc_ids in vehicle_gcs.values():
            gc_ids = list(gc_ids)
            for gc_id in gc_ids[1:]:
                gc_group[find_group(gc_id)] = find_group(gc_ids[0])
        groups = dict()
        for gc_id in gc_group:
            groups.setdefault(find_group(gc_id), {
                "gcs": [], "vehicles": [], "batteries": []})["gcs"].append(gc_id)
        for v_id, gc_ids in vehicle_gcs.items():
            groups[find_group(next(iter(gc_ids)))]["vehicles"].append(v_id)
        for b_id, battery in self.world_state.batteries.items():
            groups[find_group(battery.parent)]["batteries"].append(b_id)

        # get interpolation points for vehicle type charging curves
        charging_curve_info = dict()
        for vt in self.world_state.vehicle_types.values():
            charging_curve_info[vt] = get_battery_parameters(vt.charging_curve)

        t_setup = perf_counter() - t_start
        t_solve = 0
        for group in groups.values():
            if not group["vehicles"] and not group["batteries"]:
                # nothing to optimize
                continue
            t_group = perf_counter()
            # technical terms fitting the objective in €/a (per group)
            # energy costs per GC and time step (fixed: one value)
            energy_costs = np.concatenate([
                np.atleast_1d(gc_update[gc_id]["cost"]) for gc_id in group["gcs"]])
            # 1 kWh in one step = ts_per_hour kW of peak
            penalty = max(self.DESIRED_SOC_PENALTY, self.DESIRED_SOC_PENALTY_FACTOR * max(
                np.max(gc_update[gc_id]["cost"]) + self.ts_per_hour * (
                    gc_update[gc_id]["peak_cost"] + gc_update[gc_id]["window_peak_cost"])
                + gc_update[gc_id]["storage_cost"]
                for gc_id in group["gcs"]))
            # all energy free: relative to 1 €/kWh
            positive_costs = energy_costs[energy_costs > 0]
            aux_flow_cost = self.AUX_FLOW_COST_FACTOR * (
                positive_costs.min() if positive_costs.size else 1)
            logging.info(
                f"oemof: GC(s) {group['gcs']}: desired SoC penalty {penalty:.2f} €/kWh, "
                f"auxiliary flow cost {aux_flow_cost:.2e} €/kWh")
            es = solph.EnergySystem(timeindex=time_index, infer_last_interval=False)

            # setup GC
            gcs = dict()
            gc_sources = dict()
            for gc_id in group["gcs"]:
                gc_bus = solph.Bus(label=f"GC_{gc_id}")
                gc_max_power = gc_update[gc_id]["max_power"]
                # unknown max power: unlimited
                gc_nominal = 1 if gc_max_power is not None else None
                gc_sources[gc_id] = solph.components.Source(
                    label=f"GC_{gc_id}_source",
                    outputs={gc_bus: solph.Flow(
                        nominal_capacity=gc_nominal,
                        maximum=gc_max_power,
                        variable_costs=gc_update[gc_id]["cost"],
                    )}
                )
                es.add(gc_sources[gc_id])
                # GC bus without feed-in sink: grid supply, storage and V2G can't feed in
                for name, fixed_load_list in gc_update[gc_id]["fixed_load"].items():
                    es.add(solph.components.Sink(
                        label=f"GC_{gc_id}_{name}_sink",
                        inputs={gc_bus: solph.Flow(nominal_capacity=1, fix=fixed_load_list)}
                    ))
                gcs[gc_id] = gc_bus
                es.add(gc_bus)
                # PV bus (layout by grid_feed_in_source): own use, feed-in, curtailment
                if not gc_update[gc_id]["generation"]:
                    continue
                pv_bus = solph.Bus(label=f"GC_{gc_id}_PV")
                es.add(pv_bus)
                for name, generation_list in gc_update[gc_id]["generation"].items():
                    es.add(solph.components.Source(
                        label=f"GC_{gc_id}_{name}_source",
                        outputs={pv_bus: solph.Flow(nominal_capacity=1, fix=generation_list)}
                    ))
                es.add(solph.components.Converter(
                    label=f"GC_{gc_id}_PV_own_use",
                    inputs={pv_bus: solph.Flow()},
                    outputs={gc_bus: solph.Flow()},
                ))
                es.add(solph.components.Sink(
                    label=f"GC_{gc_id}_PV_curtailment",
                    inputs={pv_bus: solph.Flow(variable_costs=aux_flow_cost)},
                ))
                if gc_update[gc_id]["feed_in_cost"] is not None:
                    es.add(solph.components.Sink(
                        label=f"GC_{gc_id}_feed_in",
                        inputs={pv_bus: solph.Flow(
                            nominal_capacity=gc_nominal,
                            maximum=gc_max_power,
                            variable_costs=gc_update[gc_id]["feed_in_cost"],
                        )}
                    ))

            # battery model -> (battery type, battery ID, capacity)
            storage_info = dict()
            # (battery type, battery ID, GC bus, node exchanging power with GC bus)
            grid_flows = []
            # sized stationary batteries:
            # battery model -> (battery ID, GC bus, C-rate, charging curve parameters)
            sized_storages = dict()
            # stationary batteries
            for b_id in group["batteries"]:
                battery = self.world_state.batteries[b_id]
                battery_parameters = get_battery_parameters(battery.loading_curve)
                loss_rate = battery.loss_rate or dict()
                sized = None
                if gc_update[battery.parent]["sizing"]:
                    # capacity as investment, power scales with it (C-rate of given curve)
                    sizing = gc_settings[battery.parent]["stationary_storage_sizing"]
                    c_rate = get_battery_parameters(battery.loading_c_rate)["power"]
                    max_capacity = sizing["max_capacity_kWh"]
                    # fixed absolute loss can't be met without capacity (oemof refuses)
                    if loss_rate.get("fixed_absolute", 0) > 0 and (
                            sizing["min_capacity_kWh"] <= 0):
                        raise ValueError(
                            f"oemof: GC {battery.parent}: storage {b_id} with fixed_absolute "
                            f"loss_rate needs stationary_storage_sizing min_capacity_kWh > 0")
                    capacity = solph.Investment(
                        ep_costs=gc_update[battery.parent]["storage_cost"],
                        minimum=sizing["min_capacity_kWh"],
                        maximum=float("inf") if max_capacity is None else max_capacity)
                    flow_capacity = solph.Investment()
                    # oemof forbids charging curve with investment: own constraint below
                    power_kwargs = {"invest_relation_input_capacity": c_rate,
                                    "invest_relation_output_capacity": c_rate}
                    sized = (b_id, gcs[battery.parent], c_rate, battery_parameters)
                else:
                    capacity = battery.capacity
                    flow_capacity = battery_parameters["power"]
                    power_kwargs = {
                        "constant_soc_until": battery_parameters["until"],
                        "fraction_saturation_charging": battery_parameters["end_p"]}
                # losses: SpiceEV per time step (%, %, kWh), oemof per hour (x timeincrement)
                # relative loss: oemof before charging, SpiceEV after (accepted, see doc/source/
                # charging_strategies_incentives.rst, "Stationary storage")
                power_kwargs.update({
                    "loss_rate": 1 - (1 - loss_rate.get("relative", 0) / 100) ** self.ts_per_hour,
                    "fixed_losses_relative": (
                        loss_rate.get("fixed_relative", 0) / 100 * self.ts_per_hour),
                    "fixed_losses_absolute": loss_rate.get("fixed_absolute", 0) * self.ts_per_hour,
                })
                battery_model = solph.components.GenericStorage(
                    label=f"Stationary_{b_id}",
                    nominal_capacity=capacity,
                    initial_storage_level=battery.soc,
                    # balanced: content at end of simulation = initial content (always if sized)
                    balanced=gc_update[battery.parent]["sizing"] or gc_settings[battery.parent][
                        "stationary_storage_balanced"]["value"],
                    inflow_conversion_factor=battery.efficiency,
                    outflow_conversion_factor=battery.efficiency,
                    inputs={gcs[battery.parent]: solph.Flow(
                        nominal_capacity=flow_capacity,
                        variable_costs=aux_flow_cost,  # avoid cycle charging
                    )},
                    outputs={gcs[battery.parent]: solph.Flow(
                        nominal_capacity=flow_capacity,
                    )},
                    **power_kwargs,
                )
                es.add(battery_model)
                storage_info[battery_model] = ("stationary", b_id, battery.capacity)
                grid_flows.append(("stationary", b_id, gcs[battery.parent], battery_model))
                if sized:
                    sized_storages[battery_model] = sized

            # vehicles: bus with battery and driving sink
            street = solph.components.Sink(label="driving", inputs=dict())
            if group["vehicles"]:
                es.add(street)
            v_buses = dict()
            # (battery model, time index, desired SoC) for soft desired SoC constraints
            desired_socs = []
            for v_id in group["vehicles"]:
                v_info = vehicle_models[v_id]
                vehicle = self.world_state.vehicles[v_id]
                v_bus = solph.Bus(label=f"V_{v_id}")
                es.add(v_bus)
                v_buses[v_id] = v_bus
                street.inputs[v_bus] = solph.Flow(nominal_capacity=1, fix=v_info["driving"])
                charging_curve = charging_curve_info[vehicle.vehicle_type]
                battery_model = solph.components.GenericStorage(
                    label=f"Bat_{v_id}",
                    nominal_capacity=vehicle.battery.capacity,
                    initial_storage_level=max(vehicle.battery.soc, 0),
                    balanced=False,  # allow different initial and final SoC
                    inflow_conversion_factor=vehicle.battery.efficiency,
                    outflow_conversion_factor=vehicle.battery.efficiency,
                    # next two parameters are charging curve
                    constant_soc_until=charging_curve["until"],
                    fraction_saturation_charging=charging_curve["end_p"],
                    inputs={v_bus: solph.Flow(
                        nominal_capacity=charging_curve["power"],
                        variable_costs=aux_flow_cost,  # avoid cycle charging
                    )},
                    outputs={v_bus: solph.Flow(
                        # unlimited output for driving
                        nominal_capacity=None,
                        variable_costs=aux_flow_cost,
                    )},
                )
                es.add(battery_model)
                storage_info[battery_model] = ("vehicle", v_id, vehicle.battery.capacity)
                for t, desired_soc in v_info["desired"].items():
                    if desired_soc > 0:
                        desired_socs.append((
                            battery_model, time_index.get_loc(t),
                            desired_soc * vehicle.battery.capacity))

            # setup charging station connections between GC and vehicles
            for cs_id, cs_v_info in cs_models.items():
                cs = self.world_state.charging_stations[cs_id]
                if cs.parent not in gcs:
                    continue
                gc_bus = gcs[cs.parent]
                for v_id, cs_charging in cs_v_info.items():
                    v_bus = v_buses[v_id]
                    vehicle = self.world_state.vehicles[v_id]
                    if vehicle.vehicle_type.v2g:
                        # bidirectional connection, only while vehicle is present
                        conn = solph.components.Link(
                            label=f"Conn_{cs_id}_{v_id}",
                            inputs={
                                gc_bus: solph.Flow(variable_costs=aux_flow_cost),
                                # discharging: limited like battery.unload
                                v_bus: solph.Flow(
                                    nominal_capacity=min(
                                        cs.max_power, vehicle.battery.unloading_curve.max_power),
                                    maximum=cs_charging,
                                    variable_costs=aux_flow_cost,
                                )},
                            outputs={
                                gc_bus: solph.Flow(variable_costs=aux_flow_cost),
                                v_bus: solph.Flow(
                                    nominal_capacity=cs.max_power,
                                    maximum=cs_charging,
                                    variable_costs=aux_flow_cost,
                                )},
                            conversion_factors={(v_bus, gc_bus): 1, (gc_bus, v_bus): 1},
                        )
                    else:
                        # charging only (fewer variables than Link), only while vehicle is present
                        conn = solph.components.Converter(
                            label=f"Conn_{cs_id}_{v_id}",
                            inputs={gc_bus: solph.Flow(
                                nominal_capacity=cs.max_power,
                                maximum=cs_charging,
                                variable_costs=aux_flow_cost,
                            )},
                            outputs={v_bus: solph.Flow()},
                        )
                    es.add(conn)
                    grid_flows.append(("vehicle", v_id, gc_bus, conn))

            # solve energy system model with soft desired SoC constraints
            # oemof refuses root logger level DEBUG (slows down pyomo), raise temporarily
            root_logger = logging.getLogger()
            log_level = root_logger.level
            root_logger.setLevel(max(log_level, logging.INFO))
            try:
                model = solph.Model(es)
                model.desired_soc_shortfall = po.Var(
                    range(len(desired_socs)), within=po.NonNegativeReals)
                # vehicle batteries never sized: content in GenericStorageBlock
                model.desired_soc_constraint = po.Constraint(
                    range(len(desired_socs)),
                    rule=lambda m, i: (
                        m.GenericStorageBlock.storage_content[
                            desired_socs[i][0], desired_socs[i][1]]
                        + m.desired_soc_shortfall[i] >= desired_socs[i][2]))
                # charging curve of sized storages: oemof's SoC dependent charge limit with
                # power = C-rate * capacity (linear in capacity)
                curve_storages = [
                    battery_model for battery_model, (_, _, _, params) in sized_storages.items()
                    if params["until"] is not None]

                def sized_charge_limit_rule(m, battery_model, t):
                    _, gc_bus, c_rate, params = sized_storages[battery_model]
                    block = m.GenericInvestmentStorageBlock
                    # relative power decrease per SoC above break point
                    slope = (1 - params["end_p"]) / (1 - params["until"])
                    return (
                        m.flow[gc_bus, battery_model, t]
                        <= c_rate * (slope + params["end_p"]) * block.invest[battery_model, 0]
                        - c_rate * slope * block.storage_content[battery_model, t + 1])

                model.sized_charge_limit = po.Constraint(
                    curve_storages, model.TIMESTEPS, rule=sized_charge_limit_rule)
                # peak power drawn from each GC
                model.gc_peak = po.Var(list(gcs.keys()), within=po.NonNegativeReals)
                model.gc_peak_constraint = po.Constraint(
                    list(gcs.keys()), model.TIMESTEPS,
                    rule=lambda m, gc_id, t: (
                        m.flow[gc_sources[gc_id], gcs[gc_id], t] <= m.gc_peak[gc_id]))
                objective = (
                    model.objective.expr
                    + penalty * sum(
                        model.desired_soc_shortfall[i] for i in range(len(desired_socs)))
                    + sum(gc_update[gc_id]["peak_cost"] * model.gc_peak[gc_id] for gc_id in gcs))
                # peak power inside peak load windows (only GCs with *_w_plw capacity charge)
                window_gcs = [gc_id for gc_id in gcs if gc_update[gc_id]["window_steps"]]
                if window_gcs:
                    model.gc_window_peak = po.Var(window_gcs, within=po.NonNegativeReals)
                    model.gc_window_peak_constraint = po.Constraint(
                        window_gcs, model.TIMESTEPS,
                        rule=lambda m, gc_id, t: (
                            m.flow[gc_sources[gc_id], gcs[gc_id], t] <= m.gc_window_peak[gc_id]
                            if gc_update[gc_id]["window_steps"][t] else po.Constraint.Skip))
                    objective += sum(gc_update[gc_id]["window_peak_cost"]
                                     * model.gc_window_peak[gc_id] for gc_id in window_gcs)
                model.del_component("objective")
                model.objective = po.Objective(sense=po.minimize, expr=objective)
                t_solve_start = perf_counter()
                try:
                    # use Results returned by solve: Results(model) breaks with oemof.solph >= 0.6.7
                    if self.SOLVER == "cbc" and self.SOLVER_LOG_INTERVAL > 0:
                        # slogLevel 3: CBC flushes iteration lines while solving (not at the end)
                        with contextlib.redirect_stdout(
                                _CbcIterationLog(group["gcs"], self.SOLVER_LOG_INTERVAL)):
                            results = model.solve(
                                solver=self.SOLVER, solve_kwargs={"tee": True},
                                cmdline_options={"slogLevel": 3})
                    else:
                        results = model.solve(solver=self.SOLVER)
                except RuntimeError as e:
                    # each vehicle feasible on its own (checked above): GC power insufficient
                    logging.error(
                        f"oemof-solph: no feasible solution for GC(s) {group['gcs']}, "
                        f"grid connector power too low to charge all vehicles in time")
                    raise Exception(
                        "oemof-solph does not allow for negative SoC, scenario not feasible") from e
                t_solve += perf_counter() - t_solve_start
            finally:
                root_logger.setLevel(log_level)
            # don't keep results: oemof objects can't be pickled (SimBA pickles scenario)

            # optimized capacity: set on battery (with charging power), keep for SimBA
            for battery_model, (b_id, _, _, _) in sized_storages.items():
                capacity = po.value(model.GenericInvestmentStorageBlock.invest[battery_model, 0])
                capacity = 0 if capacity < self.EPS else capacity
                battery = self.world_state.batteries[b_id]
                battery.capacity = capacity
                self.storage_capacities[b_id] = capacity
                storage_info[battery_model] = ("stationary", b_id, capacity)
                logging.info(f"oemof: GC {battery.parent}: storage {b_id} optimized capacity "
                             f"{capacity:.1f} kWh")

            # save computed SoC
            for battery_model, values in results["storage_content"].items():
                battery_type, b_id, capacity = storage_info[battery_model]
                if capacity > 0:
                    self.batteries[battery_type][b_id] = list(values / capacity)[1:]
                else:
                    # no storage built: SoC unchanged
                    self.batteries[battery_type][b_id] = [
                        self.world_state.batteries[b_id].soc] * n_intervals

            # save planned grid-side power: sum over CS connections of vehicle, V2G net
            flows = results["flow"]
            power = dict()
            for battery_type, b_id, gc_bus, node in grid_flows:
                b_power = power.setdefault((battery_type, b_id), np.zeros(n_intervals))
                if battery_type == "stationary" and storage_info[node][2] == 0:
                    # no storage built: no power
                    continue
                if (gc_bus, node) in flows:
                    b_power += flows[(gc_bus, node)].to_numpy()
                if (node, gc_bus) in flows:
                    b_power -= flows[(node, gc_bus)].to_numpy()
            for (battery_type, b_id), b_power in power.items():
                # plain floats (numpy floats break Battery)
                self.power[battery_type][b_id] = b_power.tolist()

            # check billing assumptions with planned grid import, cost calculation may differ
            for gc_id in gcs:
                fee_type = gc_update[gc_id]["fee_type"]
                supply = [po.value(model.flow[gc_sources[gc_id], gcs[gc_id], t])
                          for t in model.TIMESTEPS]
                energy_pa = sum(supply) / self.ts_per_hour * annual_factor
                planned_fee_type = costs.get_fee_type(energy_pa)
                if planned_fee_type != fee_type:
                    warnings.warn(
                        f"oemof: GC {gc_id}: planned grid import {energy_pa:.0f} kWh/a implies "
                        f"{planned_fee_type}, optimized as {fee_type}")
                # RLM rates assume utilization time >= 2500 h/a
                method = gc_settings[gc_id]["electricity_costs_method"]["value"]
                if fee_type != "RLM" or not method.endswith("wo_plw"):
                    continue
                peak = max(supply)
                if peak > self.EPS and energy_pa / peak < costs.UTILIZATION_TIME_PER_YEAR_EC:
                    warnings.warn(
                        f"oemof: GC {gc_id}: utilization time {energy_pa / peak:.0f} h/a below "
                        f"{costs.UTILIZATION_TIME_PER_YEAR_EC} h/a, optimized with rates for "
                        f"higher utilization time")
            logging.debug(
                f"oemof: GC(s) {group['gcs']} with {len(group['vehicles'])} vehicles "
                f"solved in {perf_counter() - t_group:.1f} s")

        logging.info(
            f"oemof: setup {t_setup:.1f} s, model building and solving "
            f"{perf_counter() - t_start - t_setup:.1f} s (solver {t_solve:.1f} s)")

    def step(self):
        """ Charge or discharge batteries with the planned grid-side power of current time step.

        :return: current time and commands of the charging stations
        :rtype: dict
        """
        charging_stations = dict()
        # reset charging station power (nothing charged yet in this time step)
        for cs in self.world_state.charging_stations.values():
            cs.current_power = 0
        # index from current time, not a step counter: step may be called
        # several times or not at all per timestep (e.g. as sub-strategy of distributed)
        idx = (self.current_time - self.start_time) // self.interval
        # components with plan in this step: (type, ID, battery, planned power, CS ID, GC ID)
        # vehicles before stationary storage: storage charge is capped first
        planned = []
        for v_id, vehicle in self.world_state.vehicles.items():
            cs_id = vehicle.connected_charging_station
            power = self.power["vehicle"].get(v_id)
            if cs_id is None or power is None or idx >= len(power):
                # not connected or vehicle never charges in model
                continue
            gc_id = self.world_state.charging_stations[cs_id].parent
            planned.append(("vehicle", v_id, vehicle.battery, power[idx], cs_id, gc_id))
        for b_id, battery in self.world_state.batteries.items():
            power = self.power["stationary"].get(b_id)
            if power is None or idx >= len(power):
                continue
            planned.append(("stationary", b_id, battery, power[idx], None, battery.parent))

        # apply plan as power, not SoC (see doc/source/charging_strategies_incentives.rst,
        # "Applying the plan")
        # discharges first (lower GC load), then charges capped to remaining GC power
        for discharge in [True, False]:
            for b_type, b_id, battery, p, cs_id, gc_id in planned:
                if (p < -self.EPS) != discharge or abs(p) <= self.EPS:
                    continue
                gc = self.world_state.grid_connectors[gc_id]
                cs = self.world_state.charging_stations.get(cs_id)
                limit = abs(p) if cs is None else min(abs(p), cs.max_power)
                if discharge:
                    avg_power = -battery.unload(self.interval, max_power=limit)["avg_power"]
                else:
                    if gc.cur_max_power is not None:
                        headroom = gc.cur_max_power - gc.get_current_load()
                        cut = limit - max(min(limit, headroom), 0)
                        if cut > self.CAP_WARNING_POWER and gc_id not in self.cap_warned:
                            self.cap_warned.add(gc_id)
                            warnings.warn(
                                f"oemof: GC {gc_id}: {self.current_time}: charging of {b_id} "
                                f"capped by {cut:.3f} kW to GC limit (plan deviation), "
                                f"further caps at this GC not reported")
                        limit = min(limit, headroom)
                    if limit <= self.EPS:
                        continue
                    avg_power = battery.load(self.interval, max_power=limit)["avg_power"]
                if cs is None:
                    gc.add_load(b_id, avg_power)
                else:
                    charging_stations[cs_id] = gc.add_load(cs_id, avg_power)
                    cs.current_power += avg_power

        # warn once per component if SoC deviates from plan (no catch-up)
        for b_type, b_id, battery, _, _, _ in planned:
            planned_soc = self.batteries[b_type][b_id][idx]
            # plan: SoC at end of step, after losses (applied by scenario after step)
            end_battery = copy(battery)
            end_battery.apply_losses()
            deviation = abs(end_battery.soc - planned_soc)
            if (deviation > self.SOC_DEVIATION_WARNING
                    and (b_type, b_id) not in self.deviation_warned):
                self.deviation_warned.add((b_type, b_id))
                warnings.warn(
                    f"oemof: {b_type} {b_id}: {self.current_time}: SoC {end_battery.soc:.3f} "
                    f"deviates from plan {planned_soc:.3f}, further deviations not reported")

        return {'current_time': self.current_time, 'commands': charging_stations}


class _CbcIterationLog(io.TextIOBase):
    """ Log the current CBC iteration count, at most every interval seconds. """
    def __init__(self, gcs, interval):
        self.gcs = gcs
        self.interval = interval
        self.last = perf_counter()

    def write(self, text):
        for line in text.splitlines():
            # iteration lines look like "2380  Obj 1.54 Primal inf 773.3 (604)"
            if (line[:1].isdigit() and "Obj" in line
                    and perf_counter() - self.last >= self.interval):
                self.last = perf_counter()
                logging.info(f"oemof: GC(s) {self.gcs}: solver iteration {line.split()[0]}")
        return len(text)


def get_battery_parameters(charging_curve) -> dict:
    """ Get characteristics of a charging curve as needed by oemof GenericStorage.

    The curve must be constant up to one break point and may decrease linearly afterwards.

    :param charging_curve: charging curve of battery or vehicle type
    :type charging_curve: spice_ev.loading_curve.LoadingCurve
    :raises Exception: if charging curve has an unsupported shape
    :return: constant charging power ("power"), SoC of break point ("until", None if constant)
        and fraction of charging power at full battery ("end_p", None if constant)
    :rtype: dict
    """
    constant_power = None
    constant_soc_until = None
    end_power = None
    for soc, power in charging_curve.points:
        if soc == 0:
            # begin of charging curve: init power
            constant_power = power
            constant_soc_until = 0
        elif soc < 1:
            # intermediate points: look for break in charging curve
            if power == constant_power:
                # power constant until here
                constant_soc_until = soc
            else:
                # power was already decreased, oemof allows only one break
                raise Exception("Power must remain constant until break in charging curve")
        elif soc == 1:
            # end of charging curve
            if power == constant_power:
                # constant charging curve
                constant_soc_until = None
                end_power = None
            elif power > constant_power:
                raise Exception("Power must decrease after break in charging curve")
            else:
                # linear reduction: fraction of charging power at 100%
                end_power = power / constant_power
    return {
        "power": constant_power,
        "until": constant_soc_until,
        "end_p": end_power,
    }
