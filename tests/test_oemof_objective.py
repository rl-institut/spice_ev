from copy import deepcopy
import json
from pathlib import Path
import pytest
import re
import warnings

from spice_ev import costs, oemof_objective, report, scenario

TEST_REPO_PATH = Path(__file__).parent
PRICE_SHEET_PATH = TEST_REPO_PATH / "test_data/input_test_cost_calculation/price_sheet.json"

TEMPLATE = {
    "electricity_costs_method": {"value": "fixed_wo_plw", "info": "description"},
    "energy_charges": {"weight": 1, "info": "description"},
    "capacity_charge": {"weight": 1},
    "grid_connection": {"weight": 0},
    "grid_feed_in_source": {"value": "direct_pv_only"},
    "stationary_storage_sizing": {"weight": 0, "min_capacity_kWh": 0, "max_capacity_kWh": None},
    "stationary_storage_balanced": {"value": True},
}


def write_objective(tmp_path, objective):
    path = tmp_path / "oemof_objective.json"
    with open(path, "w") as f:
        json.dump(objective, f)
    return path


def load_price_sheet():
    with open(PRICE_SHEET_PATH) as f:
        return json.load(f)


def get_two_gc_scenario(n_days=1, soc=0.9, desired_soc=0.5):
    # one vehicle standing at GC_A (MV), then GC_B (LV), then GC_A again
    # signal prices favor GC_B, cost file favors GC_A (MV commodity charge is lower)
    def t(hour):
        return f"2020-01-01T{hour:02d}:00:00+01:00"
    gcs = {"GC_A": ("MV", 1.0), "GC_B": ("LV", 0.01)}
    return {
        "scenario": {"start_time": t(0), "interval": 15, "n_intervals": 96 * n_days},
        "components": {
            "grid_connectors": {gc_id: {
                "max_power": 200, "voltage_level": vl, "cost": {"type": "fixed", "value": cost}}
                for gc_id, (vl, cost) in gcs.items()},
            "charging_stations": {
                "CS_A": {"max_power": 50, "min_power": 0, "parent": "GC_A"},
                "CS_B": {"max_power": 50, "min_power": 0, "parent": "GC_B"}},
            "vehicle_types": {"bus": {
                "name": "bus", "capacity": 100, "mileage": 100,
                "charging_curve": [[0, 50], [1, 50]], "min_charging_power": 0, "v2g": False}},
            "vehicles": {"bus_0": {
                "vehicle_type": "bus", "soc": soc, "desired_soc": desired_soc,
                "connected_charging_station": "CS_A", "estimated_time_of_departure": t(6)}},
        },
        "events": {
            # fixed loads: annual energy above SLP limit -> RLM
            "fixed_load": {f"load_{gc_id}": {
                "start_time": t(0), "step_duration_s": 3600, "grid_connector_id": gc_id,
                "values": [20] * 24 * n_days} for gc_id in gcs},
            "grid_operator_signals": [],
            "vehicle_events": [
                {"signal_time": t(6), "start_time": t(6), "vehicle_id": "bus_0",
                 "event_type": "departure", "update": {}},
                {"signal_time": t(8), "start_time": t(8), "vehicle_id": "bus_0",
                 "event_type": "arrival", "update": {
                     "connected_charging_station": "CS_B", "soc_delta": -0.3,
                     "estimated_time_of_departure": t(12), "desired_soc": desired_soc}},
                {"signal_time": t(12), "start_time": t(12), "vehicle_id": "bus_0",
                 "event_type": "departure", "update": {}},
                {"signal_time": t(14), "start_time": t(14), "vehicle_id": "bus_0",
                 "event_type": "arrival", "update": {
                     "connected_charging_station": "CS_A", "soc_delta": -0.3,
                     "estimated_time_of_departure": t(23), "desired_soc": desired_soc}},
            ],
        },
    }


def get_battery_scenario(base_load=20, peak_load=60, soc=0):
    # one GC (MV) with a load peak 12:00-13:00 and an empty stationary battery:
    # shaving the peak costs battery losses (about 230 €/a for 40 kW with default prices)
    def t(hour):
        return f"2020-01-01T{hour:02d}:00:00+01:00"
    return {
        "scenario": {"start_time": t(0), "interval": 15, "n_intervals": 96},
        "components": {
            "grid_connectors": {"GC1": {
                "max_power": 200, "voltage_level": "MV", "cost": {"type": "fixed", "value": 0.3}}},
            "batteries": {"BAT1": {
                "parent": "GC1", "capacity": 100, "soc": soc, "efficiency": 0.95,
                "charging_curve": [[0, 50], [1, 50]]}},
        },
        "events": {
            "fixed_load": {"load_GC1": {
                "start_time": t(0), "step_duration_s": 3600, "grid_connector_id": "GC1",
                "values": [base_load] * 12 + [peak_load] + [base_load] * 11}},
            "grid_operator_signals": [],
            "vehicle_events": [],
        },
    }


class TestOemofSolphPeakPower:
    def run(self, tmp_path, weights, options=None, method="fixed_wo_plw", **scenario_args):
        # returns peak of grid supply
        pytest.importorskip("oemof.solph")
        objective = deepcopy(TEMPLATE)
        objective["electricity_costs_method"]["value"] = method
        for entry, weight in weights.items():
            objective[entry]["weight"] = weight
        s = scenario.Scenario(get_battery_scenario(**scenario_args), tmp_path)
        s.run("oemof_solph", dict({
            "oemof_objective": write_objective(tmp_path, objective),
            "cost_parameters_file": PRICE_SHEET_PATH,
        }, **(options or dict())))
        assert s.step_i == s.n_intervals
        return max(s.totalLoad["GC1"])

    def test_higher_per_kw_rate_lowers_peak(self, tmp_path):
        # fallback peak cost only: shaving does not pay off
        peak = self.run(tmp_path, {"capacity_charge": 0, "grid_connection": 0})
        assert peak == pytest.approx(60, abs=0.1)
        # capacity charge: battery shaves the peak
        peak = self.run(tmp_path, {"capacity_charge": 1, "grid_connection": 0})
        assert peak < 25

    def test_grid_connection_rate_from_option_lowers_peak(self, tmp_path):
        weights = {"capacity_charge": 0, "grid_connection": 1}
        # low rate: shaving does not pay off
        peak = self.run(tmp_path, weights, {"oemof_objective_rates": {
            "GC1": {"grid_connection": 3.166}}})
        assert peak == pytest.approx(60, abs=0.1)
        # high rate: battery shaves the peak
        peak = self.run(tmp_path, weights, {"oemof_objective_rates": {
            "GC1": {"grid_connection": 100}}})
        assert peak < 25

    def test_fallback_only_without_per_kw_terms(self, tmp_path):
        options = {"PEAK_POWER_COST": 1000, "oemof_objective_rates": {
            "GC1": {"grid_connection": 3.166}}}
        # grid connection (3.17 €/kW·a) is active: fallback ignored, shaving does not pay off
        peak = self.run(tmp_path, {"capacity_charge": 0, "grid_connection": 1}, options)
        assert peak == pytest.approx(60, abs=0.1)
        # no per-kW term: high fallback peak cost applies
        peak = self.run(tmp_path, {"capacity_charge": 0, "grid_connection": 0}, options)
        assert peak < 25

    def test_low_utilization_time_warning(self, tmp_path):
        # no peak shaving (fallback only): 122640 kWh/a / 60 kW = 2044 h/a
        weights = {"capacity_charge": 0, "grid_connection": 0}
        with pytest.warns(UserWarning, match="GC1.*utilization time 2044 h/a"):
            self.run(tmp_path, weights, base_load=12)
        # no warning with peak load windows or high utilization time (3163 h/a)
        for method, base_load in [("fixed_w_plw", 12), ("fixed_wo_plw", 20)]:
            with warnings.catch_warnings(record=True) as record:
                warnings.simplefilter("always")
                self.run(tmp_path, weights, method=method, base_load=base_load)
            assert not any("utilization time" in str(w.message) for w in record)


def get_vehicle_scenario():
    # one GC (MV) with constant load and a vehicle that may charge 80 kWh any time of the day
    def t(hour):
        return f"2020-01-01T{hour:02d}:00:00+01:00"
    return {
        "scenario": {"start_time": t(0), "interval": 15, "n_intervals": 96},
        "components": {
            "grid_connectors": {"GC1": {
                "max_power": 200, "voltage_level": "MV", "cost": {"type": "fixed", "value": 0.3}}},
            "charging_stations": {"CS1": {"max_power": 50, "min_power": 0, "parent": "GC1"}},
            "vehicle_types": {"bus": {
                "name": "bus", "capacity": 100, "mileage": 100,
                "charging_curve": [[0, 50], [1, 50]], "min_charging_power": 0, "v2g": False}},
            "vehicles": {"bus_0": {
                "vehicle_type": "bus", "soc": 0.1, "desired_soc": 0.9,
                "connected_charging_station": "CS1", "estimated_time_of_departure": t(23)}},
        },
        "events": {
            "fixed_load": {"load_GC1": {
                "start_time": t(0), "step_duration_s": 3600, "grid_connector_id": "GC1",
                "values": [20] * 24}},
            "grid_operator_signals": [],
            "vehicle_events": [
                {"signal_time": t(23), "start_time": t(23), "vehicle_id": "bus_0",
                 "event_type": "departure", "update": {}}],
        },
    }


# peak load windows 08:00-12:00 and 16:00-20:00 (time steps 32-47 and 64-79)
TIME_WINDOWS = {"default_grid_operator": {
    "winter": {"start": "2020-01-01", "end": "2020-02-28",
               "windows": {"MV": [["08:00", "12:00"], ["16:00", "20:00"]]}},
    "summer": {"start": "2020-03-01", "end": "2020-12-31", "windows": dict()}}}
IN_WINDOWS = [32 <= i < 48 or 64 <= i < 80 for i in range(96)]


class TestOemofSolphPeakLoadWindows:
    def run(self, tmp_path, method="fixed_w_plw", time_windows=TIME_WINDOWS, capacity_weight=1):
        # returns peak of grid supply inside and outside of windows
        pytest.importorskip("oemof.solph")
        objective = deepcopy(TEMPLATE)
        objective["electricity_costs_method"]["value"] = method
        objective["capacity_charge"]["weight"] = capacity_weight
        options = {
            "oemof_objective": write_objective(tmp_path, objective),
            "cost_parameters_file": PRICE_SHEET_PATH,
        }
        if time_windows is not None:
            path = tmp_path / "time_windows.json"
            with open(path, "w") as f:
                json.dump(time_windows, f)
            options["time_windows"] = path
        s = scenario.Scenario(get_vehicle_scenario(), tmp_path)
        s.run("oemof_solph", options)
        assert s.step_i == s.n_intervals
        assert s.strat.world_state.vehicles["bus_0"].battery.soc == pytest.approx(0.9, abs=1e-3)
        load = s.totalLoad["GC1"]
        return (max(p for p, w in zip(load, IN_WINDOWS) if w),
                max(p for p, w in zip(load, IN_WINDOWS) if not w))

    def test_charging_shifts_out_of_windows(self, tmp_path):
        # with windows: no charging inside windows, peak inside lower than outside
        peak_in, peak_out = self.run(tmp_path)
        assert peak_in == pytest.approx(20, abs=0.1)
        assert peak_out > peak_in + 1
        # without windows: charging spread over the whole standing time
        peak_in, peak_out = self.run(tmp_path, method="fixed_wo_plw")
        assert peak_in > 21
        assert peak_in == pytest.approx(peak_out, abs=0.1)

    def test_missing_time_windows_file_aborts(self, tmp_path):
        with pytest.raises(Exception, match="GC1.*time windows file"):
            self.run(tmp_path, time_windows=None)
        # capacity charge inactive: no time windows needed
        self.run(tmp_path, time_windows=None, capacity_weight=0)

    @pytest.mark.parametrize("time_windows, missing", [
        ({"other_operator": TIME_WINDOWS["default_grid_operator"]}, "grid operator"),
        ({"default_grid_operator": {"winter": {
            "start": "2020-01-01", "end": "2020-12-31", "windows": {"LV": []}}}},
         "voltage level MV")])
    def test_missing_entry_in_time_windows_aborts(self, tmp_path, time_windows, missing):
        with pytest.raises(Exception, match=f"GC1.*{missing}.*time windows file"):
            self.run(tmp_path, time_windows=time_windows)


class TestOemofSolphVariablePrices:
    # cheap 12:00-16:00 (time steps 48-63)
    CHEAP = [48 <= i < 64 for i in range(96)]

    def run(self, tmp_path, method, options=None, signals=True, cheap_price=0, first_hour=0,
            gc_cost=30, polynomial=False):
        # returns energy charged in cheap time steps and in other time steps (fixed load removed)
        # prices of GC and signals in ct/kWh
        # polynomial: prices of GC and signals as polynomial with linear coefficient only
        def cost(value):
            if polynomial:
                return {"type": "polynomial", "value": [0, value, 0]}
            return {"type": "fixed", "value": value}
        pytest.importorskip("oemof.solph")
        objective = deepcopy(TEMPLATE)
        objective["electricity_costs_method"]["value"] = method
        # fallback peak cost only: charging not spread by capacity charge
        objective["capacity_charge"]["weight"] = 0
        scenario_json = get_vehicle_scenario()
        scenario_json["components"]["grid_connectors"]["GC1"]["cost"] = cost(gc_cost)
        if signals:
            scenario_json["events"]["grid_operator_signals"] = [{
                "signal_time": "2020-01-01T00:00:00+01:00", "grid_connector_id": "GC1",
                "start_time": f"2020-01-01T{hour:02d}:00:00+01:00",
                "cost": cost(value)}
                for hour, value in [(first_hour, 30), (12, cheap_price), (16, 30)]]
        s = scenario.Scenario(scenario_json, tmp_path)
        s.run("oemof_solph", dict({
            "oemof_objective": write_objective(tmp_path, objective),
            "cost_parameters_file": PRICE_SHEET_PATH,
        }, **(options or dict())))
        assert s.step_i == s.n_intervals
        # desired SoC is a lower bound (negative prices: charge more)
        assert s.strat.world_state.vehicles["bus_0"].battery.soc > 0.9 - 1e-3
        load = [p - 20 for p in s.totalLoad["GC1"]]
        return (sum(p for p, c in zip(load, self.CHEAP) if c) / 4,
                sum(p for p, c in zip(load, self.CHEAP) if not c) / 4)

    def test_charging_moves_to_cheap_time_steps(self, tmp_path):
        cheap, other = self.run(tmp_path, "variable_wo_plw")
        assert cheap > 80
        assert other == pytest.approx(0, abs=0.1)
        # fixed rates: price signals ignored, charging spread over the standing time
        cheap, other = self.run(tmp_path, "fixed_wo_plw")
        assert other > 40

    def test_no_price_series_uses_fixed_rates(self, tmp_path):
        # from SimBA: GC without price CSV (random prices)
        cheap, other = self.run(
            tmp_path, "variable_wo_plw", {"oemof_price_components": {"GC1": None}})
        assert other > 40
        # direct SpiceEV call without price signals: constant GC price
        cheap, other = self.run(tmp_path, "variable_wo_plw", signals=False)
        assert other > 40

    def test_gc_cost_only_without_price_signals(self, tmp_path):
        # GC cost (placeholder in SimBA) far below signal prices: ignored if signals exist,
        # time steps before first signal get the first price
        with pytest.warns(UserWarning, match="GC1.*before first price signal"):
            cheap, other = self.run(tmp_path, "variable_wo_plw", first_hour=6, gc_cost=-100)
        assert cheap > 80
        assert other == pytest.approx(0, abs=0.1)

    def test_non_fixed_prices_abort(self, tmp_path):
        # in price signals or, without signals, in GC cost
        for signals in [True, False]:
            with pytest.raises(Exception, match="GC1.*needs fixed prices"):
                self.run(tmp_path, "variable_wo_plw", signals=signals, polynomial=True)
            # fixed rates: prices of GC and signals not used
            self.run(tmp_path, "fixed_wo_plw", signals=signals, polynomial=True)

    def test_negative_prices(self, tmp_path):
        cheap, other = self.run(tmp_path, "variable_wo_plw", cheap_price=-50)
        assert cheap > 80
        assert other == pytest.approx(0, abs=0.1)

    def test_price_signals_converted_from_ct(self, tmp_path, caplog):
        # signals of 0 and 30 ct/kWh: spread of 0.30 €/kWh, same fixed rest added to both
        caplog.set_level("INFO")
        self.run(tmp_path, "variable_wo_plw")
        message = next(r.getMessage() for r in caplog.records
                       if r.getMessage().startswith("oemof: GC GC1:"))
        low, high = map(float, re.search(
            r"energy price (-?[\d.]+) to (-?[\d.]+) €/kWh", message).groups())
        assert high - low == pytest.approx(0.3, abs=1e-4)
        assert 0 < low < 0.3

    def test_methods_logged(self, tmp_path, caplog):
        caplog.set_level("INFO")
        self.run(tmp_path, "variable_wo_plw", {
            "oemof_price_components": {"GC1": ["commodity"]},
            "cost_calculation_method_deps": "fixed_w_plw"})
        messages = [r.getMessage() for r in caplog.records if "GC1" in r.getMessage()]
        assert any("variable_wo_plw" in m and "cost calculation fixed_w_plw" in m
                   and "price series with commodity, fixed procurement" in m for m in messages)


def get_pv_scenario(capacity_charge_peak=False):
    # one GC (MV) with constant load of 20 kW, 100 kW PV 10:00-14:00 (30 kWp tier) and a small
    # empty stationary battery (something to optimize)
    # capacity_charge_peak: load peak of 60 kW at 18:00 (after PV)
    def t(hour):
        return f"2020-01-01T{hour:02d}:00:00+01:00"
    load = [20] * 24
    if capacity_charge_peak:
        load[18] = 60
    return {
        "scenario": {"start_time": t(0), "interval": 15, "n_intervals": 96},
        "components": {
            "grid_connectors": {"GC1": {
                "max_power": 200, "voltage_level": "MV", "cost": {"type": "fixed", "value": 30}}},
            "batteries": {"BAT1": {
                "parent": "GC1", "capacity": 10, "soc": 0, "efficiency": 0.95,
                "charging_curve": [[0, 40], [1, 40]]}},
            "photovoltaics": {"PV1": {"parent": "GC1", "nominal_power": 30}},
        },
        "events": {
            "fixed_load": {"load_GC1": {
                "start_time": t(0), "step_duration_s": 3600, "grid_connector_id": "GC1",
                "values": load}},
            "local_generation": {"pv_GC1": {
                "start_time": t(0), "step_duration_s": 3600, "grid_connector_id": "GC1",
                "values": [0] * 10 + [100] * 4 + [0] * 10}},
            "grid_operator_signals": [],
            "vehicle_events": [],
        },
    }


class TestOemofSolphFeedIn:
    # PV generation 10:00-14:00 (time steps 40-55)
    PV_STEPS = [40 <= i < 56 for i in range(96)]

    def run(self, tmp_path, monkeypatch, feed_in_source="direct_pv_only", signals=None,
            method="fixed_wo_plw", capacity_charge_weight=0, **scenario_args):
        # returns planned flows of the LP: (input label, output label) -> kW per time step
        pytest.importorskip("oemof.solph")
        import pyomo.environ as po
        from spice_ev.strategies import oemof_solph
        flows = dict()
        solve = oemof_solph.solph.Model.solve

        def record_flows(model, *args, **kwargs):
            results = solve(model, *args, **kwargs)
            for i, o in model.FLOWS:
                flows[(str(i.label), str(o.label))] = [
                    po.value(model.flow[i, o, t]) for t in model.TIMESTEPS]
            return results
        monkeypatch.setattr(oemof_solph.solph.Model, "solve", record_flows)

        objective = deepcopy(TEMPLATE)
        objective["electricity_costs_method"]["value"] = method
        objective["grid_feed_in_source"]["value"] = feed_in_source
        objective["capacity_charge"]["weight"] = capacity_charge_weight
        scenario_json = get_pv_scenario(**scenario_args)
        # prices of signals in ct/kWh
        scenario_json["events"]["grid_operator_signals"] = [{
            "signal_time": "2020-01-01T00:00:00+01:00", "grid_connector_id": "GC1",
            "start_time": f"2020-01-01T{hour:02d}:00:00+01:00",
            "cost": {"type": "fixed", "value": value}} for hour, value in signals or []]
        s = scenario.Scenario(scenario_json, tmp_path)
        s.run("oemof_solph", {
            "oemof_objective": write_objective(tmp_path, objective),
            "cost_parameters_file": PRICE_SHEET_PATH,
        })
        assert s.step_i == s.n_intervals
        return flows

    def test_pv_surplus_fed_in(self, tmp_path, monkeypatch, caplog):
        caplog.set_level("INFO")
        flows = self.run(tmp_path, monkeypatch)
        # 80 kW surplus for 4 h, small part stored (storing pays more than r)
        feed_in = flows[("GC_GC1_PV", "GC_GC1_feed_in")]
        assert 300 < sum(feed_in) / 4 <= 320
        assert sum(flows[("GC_GC1_PV", "GC_GC1_PV_curtailment")]) == pytest.approx(0, abs=1e-3)
        assert any("feed-in direct_pv_only (PV 30 kWp, remuneration 0.0606 €/kWh net)"
                   in r.getMessage() for r in caplog.records)

    def test_no_feed_in_with_none(self, tmp_path, monkeypatch):
        # LP stays feasible: surplus curtailed
        flows = self.run(tmp_path, monkeypatch, feed_in_source="none")
        assert not any("feed_in" in o for _, o in flows)
        assert sum(flows[("GC_GC1_PV", "GC_GC1_PV_curtailment")]) / 4 > 300

    def test_no_feed_in_at_negative_prices(self, tmp_path, monkeypatch):
        # signal price far below zero 10:00-12:00 (time steps 40-47): p(t) < 0 there
        flows = self.run(tmp_path, monkeypatch, method="variable_wo_plw",
                         signals=[(0, 30), (10, -200), (12, 30)])
        feed_in = flows[("GC_GC1_PV", "GC_GC1_feed_in")]
        assert max(feed_in[40:48]) == pytest.approx(0, abs=1e-3)
        assert min(feed_in[48:56]) > 70

    def test_only_pv_feeds_in(self, tmp_path, monkeypatch):
        # no path from grid supply or storage to the feed-in sink, feed-in limited by PV
        flows = self.run(tmp_path, monkeypatch)
        assert [i for i, o in flows if o == "GC_GC1_feed_in"] == ["GC_GC1_PV"]
        generation = [100 if pv else 0 for pv in self.PV_STEPS]
        feed_in = flows[("GC_GC1_PV", "GC_GC1_feed_in")]
        assert all(f <= g + 1e-6 for f, g in zip(feed_in, generation))

    def test_storage_covers_own_load(self, tmp_path, monkeypatch):
        # battery charged from PV discharges into the load peak at 18:00 (time steps 72-75)
        flows = self.run(tmp_path, monkeypatch, capacity_charge_weight=1,
                         capacity_charge_peak=True)
        discharge = flows[("Stationary_BAT1", "GC_GC1")]
        assert sum(discharge[72:76]) > 20
        assert max(flows[("GC_GC1_source", "GC_GC1")]) < 60 - 5


class TestOemofSolphBillingType:
    def run(self, tmp_path, scenario_json):
        pytest.importorskip("oemof.solph")
        objective = deepcopy(TEMPLATE)
        objective["capacity_charge"]["weight"] = 1
        s = scenario.Scenario(scenario_json, tmp_path)
        with warnings.catch_warnings(record=True) as record:
            warnings.simplefilter("always")
            s.run("oemof_solph", {
                "oemof_objective": write_objective(tmp_path, objective),
                "cost_parameters_file": PRICE_SHEET_PATH,
            })
        assert s.step_i == s.n_intervals
        return [str(w.message) for w in record]

    def test_generation_not_subtracted(self, tmp_path, caplog):
        # load 175200 kWh/a, PV 146000 kWh/a: net balance below SLP limit, grid import above
        caplog.set_level("INFO")
        messages = self.run(tmp_path, get_pv_scenario())
        assert not any("Fee type is SLP" in m for m in messages)
        assert any("RLM (estimated grid import 175200 kWh/a, local generation 146000 kWh/a "
                   "not subtracted)" in r.getMessage() and "capacity charge 70.14" in r.getMessage()
                   for r in caplog.records)

    def test_small_load_stays_slp(self, tmp_path, caplog):
        # 5 kW constant: 43800 kWh/a
        caplog.set_level("INFO")
        messages = self.run(tmp_path, get_battery_scenario(base_load=5, peak_load=5))
        assert not any("planned grid import" in m for m in messages)
        assert any("SLP (estimated grid import 43800 kWh/a)" in r.getMessage()
                   and "capacity charge 0.00" in r.getMessage() for r in caplog.records)

    def test_planned_import_below_limit_warns(self, tmp_path):
        # PV covers the load all day: estimated RLM, but (almost) no grid import planned
        scenario_json = get_pv_scenario()
        scenario_json["events"]["local_generation"]["pv_GC1"]["values"] = [30] * 24
        messages = self.run(tmp_path, scenario_json)
        assert any(re.search("GC GC1: planned grid import [0-9]+ kWh/a implies SLP, optimized "
                             "as RLM", m) for m in messages)


class TestOemofSolphBalancedStorage:
    def run(self, tmp_path, balanced, scenario_json, gc_overrides=None):
        # returns strategy after simulation
        pytest.importorskip("oemof.solph")
        objective = deepcopy(TEMPLATE)
        objective["stationary_storage_balanced"]["value"] = balanced
        if gc_overrides is not None:
            objective["gc_overrides"] = gc_overrides
        s = scenario.Scenario(scenario_json, tmp_path)
        s.run("oemof_solph", {
            "oemof_objective": write_objective(tmp_path, objective),
            "cost_parameters_file": PRICE_SHEET_PATH,
        })
        assert s.step_i == s.n_intervals
        return s.strat

    def test_balanced_storage_ends_with_initial_content(self, tmp_path):
        # stored energy is free: without balanced, the LP discharges it into the load
        strat = self.run(tmp_path, True, get_battery_scenario(soc=0.5))
        assert strat.world_state.batteries["BAT1"].soc == pytest.approx(0.5, abs=1e-3)

    def test_unbalanced_storage_is_emptied(self, tmp_path):
        strat = self.run(tmp_path, False, get_battery_scenario(soc=0.5))
        assert strat.world_state.batteries["BAT1"].soc < 0.1

    def test_balanced_per_gc(self, tmp_path):
        overrides = [{"gcs": ["GC1"], "stationary_storage_balanced": {"value": True}}]
        strat = self.run(tmp_path, False, get_battery_scenario(soc=0.5), overrides)
        assert strat.world_state.batteries["BAT1"].soc == pytest.approx(0.5, abs=1e-3)

    def test_vehicle_batteries_not_balanced(self, tmp_path):
        # vehicle starts at 0.9, only desired SoC 0.5 required at departure
        strat = self.run(tmp_path, True, get_two_gc_scenario(soc=0.9, desired_soc=0.5))
        assert strat.world_state.vehicles["bus_0"].battery.soc < 0.9 - 0.1


class TestOemofSolphStorageSizing:
    def run(self, tmp_path, rate, sizing=None, scenario_json=None, strategy="oemof_solph",
            balanced=True):
        # returns scenario after simulation (storage sizing with weight 1 and given rate)
        pytest.importorskip("oemof.solph")
        objective = deepcopy(TEMPLATE)
        objective["stationary_storage_sizing"].update(dict({"weight": 1}, **(sizing or dict())))
        objective["stationary_storage_balanced"]["value"] = balanced
        s = scenario.Scenario(scenario_json or get_battery_scenario(), tmp_path)
        s.run(strategy, {
            "oemof_objective": write_objective(tmp_path, objective),
            "cost_parameters_file": PRICE_SHEET_PATH,
            "oemof_objective_rates": {"GC1": {"stationary_storage_sizing": rate}},
            "strategy_deps": "oemof_solph",
        })
        assert s.step_i == s.n_intervals
        return s

    def test_higher_storage_price_gives_smaller_storage(self, tmp_path):
        # cheap storage shaves the peak (40 kW at C-rate 0.5 needs 80 kWh), expensive none
        cheap = self.run(tmp_path, 1)
        expensive = self.run(tmp_path, 1e4)
        cheap_capacity = cheap.strat.storage_capacities["BAT1"]
        assert cheap_capacity > 40
        assert expensive.strat.storage_capacities["BAT1"] == pytest.approx(0, abs=1e-3)
        # set on battery, simulation follows the plan
        assert cheap.strat.world_state.batteries["BAT1"].capacity == pytest.approx(cheap_capacity)
        assert max(cheap.totalLoad["GC1"]) < 25
        assert max(expensive.totalLoad["GC1"]) == pytest.approx(60, abs=0.1)

    def test_bounds_respected(self, tmp_path):
        s = self.run(tmp_path, 1e4, {"min_capacity_kWh": 150})
        assert s.strat.storage_capacities["BAT1"] == pytest.approx(150)
        # upper bound: power scales with capacity (C-rate 0.5 -> 15 kW)
        s = self.run(tmp_path, 1, {"max_capacity_kWh": 30})
        battery = s.strat.world_state.batteries["BAT1"]
        assert battery.capacity == pytest.approx(30)
        assert battery.loading_curve.max_power == pytest.approx(15)
        assert max(s.totalLoad["GC1"]) == pytest.approx(60 - 15, abs=0.1)

    def test_report_uses_sized_capacity(self, tmp_path):
        # report: storage sized to 0 kWh has no battery columns, cycles use sized capacity
        def battery_report(s):
            header = report.aggregate_timeseries(s, "GC1")["header"]
            for var in ["avg_drawn", "total_vehicle_cap", "avg_stand_time",
                        "total_vehicle_energy", "avg_needed_energy", "perc_stand_window",
                        "avg_flex_per_window", "sum_energy_per_window",
                        "avg_total_standing_time"]:
                setattr(s, var, {})
            s.flex_bands = {"GC1": None}
            cycles = report.aggregate_local_results(s, "GC1").get("stationary battery cycles")
            return [h for h in header if "bat" in h], cycles

        columns, cycles = battery_report(self.run(tmp_path, 1e4))
        assert columns == [] and cycles is None
        s = self.run(tmp_path, 1, {"max_capacity_kWh": 30})
        columns, cycles = battery_report(s)
        assert "bat. stored energy [kWh]" in columns
        charged = sum(max(loads.get("BAT1", 0), 0) for loads in s.fixedLoads["GC1"])
        charged /= s.stepsPerHour
        assert cycles["value"] == pytest.approx(charged / 30)

    def test_curve_shape_kept(self, tmp_path):
        # constant 0.5 C up to SoC 0.2, then down to 0.1 C at full; 20 kWh max (10 kW)
        # shaving 10 kW for 1 h needs SoC above 0.5: charging power falls above SoC 0.2
        scenario_json = get_battery_scenario()
        scenario_json["components"]["batteries"]["BAT1"]["charging_curve"] = [
            [0, 50], [0.2, 50], [1, 10]]
        s = self.run(tmp_path, 1, {"max_capacity_kWh": 20}, scenario_json)
        battery = s.strat.world_state.batteries["BAT1"]
        assert battery.loading_curve.points == [(0, 10), (0.2, 10), (1, 2)]
        # charging power in plan limited by scaled curve at SoC after time step
        plan = s.strat.batteries["stationary"]["BAT1"]
        assert max(plan) > 0.5
        for previous, soc in zip(plan, plan[1:]):
            power = (soc - previous) * 20 * 4 / 0.95
            limit = 10 if soc <= 0.2 else 10 - (soc - 0.2) / 0.8 * 8
            assert power <= limit + 1e-3

    def test_c_rate_input_same_result(self, tmp_path):
        # absolute curve [[0, 50], [0.2, 50], [1, 10]] at 100 kWh in C
        absolute = get_battery_scenario()
        absolute["components"]["batteries"]["BAT1"]["charging_curve"] = [
            [0, 50], [0.2, 50], [1, 10]]
        c_rate = get_battery_scenario()
        battery_info = c_rate["components"]["batteries"]["BAT1"]
        del battery_info["charging_curve"]
        battery_info["charging_curve_c_rate"] = [[0, 0.5], [0.2, 0.5], [1, 0.1]]
        s_absolute = self.run(tmp_path, 1, {"max_capacity_kWh": 20}, absolute)
        s_c_rate = self.run(tmp_path, 1, {"max_capacity_kWh": 20}, c_rate)
        assert s_c_rate.strat.storage_capacities["BAT1"] == pytest.approx(
            s_absolute.strat.storage_capacities["BAT1"])
        assert s_c_rate.strat.world_state.batteries["BAT1"].loading_curve.points == [
            (0, 10), (0.2, 10), (1, 2)]
        assert s_c_rate.totalLoad["GC1"] == pytest.approx(s_absolute.totalLoad["GC1"])

    def test_gc_without_storage_warns(self, tmp_path):
        scenario_json = get_battery_scenario()
        del scenario_json["components"]["batteries"]
        with pytest.warns(UserWarning, match="GC1.*no stationary storage"):
            s = self.run(tmp_path, 1, scenario_json=scenario_json)
        assert s.strat.storage_capacities == dict()

    def test_zero_capacity_battery_skipped(self, tmp_path):
        # 0 kWh in the scenario JSON means no storage: sizing finds no storage at the GC
        scenario_json = get_battery_scenario()
        scenario_json["components"]["batteries"]["BAT1"]["capacity"] = 0
        with pytest.warns(UserWarning) as record:
            s = self.run(tmp_path, 1, scenario_json=scenario_json)
        msg = " ".join(str(w.message) for w in record)
        assert re.search("BAT1.*capacity 0", msg)
        assert re.search("GC1.*no stationary storage", msg)
        assert s.strat.world_state.batteries == dict()
        assert max(s.totalLoad["GC1"]) == pytest.approx(60, abs=0.1)

    def test_sized_storage_always_balanced(self, tmp_path):
        # no load peak: unbalanced, every kWh built would bring 0.5 kWh free energy
        scenario_json = get_battery_scenario(peak_load=20, soc=0.5)
        with pytest.warns(UserWarning, match="GC1.*stationary_storage_balanced"):
            s = self.run(tmp_path, 1, scenario_json=scenario_json, balanced=False)
        assert s.strat.storage_capacities["BAT1"] == pytest.approx(0, abs=1e-3)
        # with load peak: storage built, ends with initial SoC
        with pytest.warns(UserWarning, match="GC1.*stationary_storage_balanced"):
            s = self.run(tmp_path, 1, scenario_json=get_battery_scenario(soc=0.5), balanced=False)
        assert s.strat.storage_capacities["BAT1"] > 40
        assert s.strat.batteries["stationary"]["BAT1"][-1] == pytest.approx(0.5, abs=1e-3)

    def test_min_above_max_aborts(self, tmp_path):
        with pytest.raises(ValueError, match="min_capacity_kWh"):
            self.run(tmp_path, 1, {"min_capacity_kWh": 50, "max_capacity_kWh": 30})

    def test_distributed_simulates_optimized_capacity(self, tmp_path):
        # distributed simulates its own battery copies: capacity must reach them
        scenario_json = get_battery_scenario()
        scenario_json["components"]["charging_stations"] = {
            "GC1_deps": {"max_power": 50, "min_power": 0, "parent": "GC1"}}
        s = self.run(tmp_path, 1, {"max_capacity_kWh": 30}, scenario_json, "distributed")
        battery = s.strat.world_state.batteries["BAT1"]
        assert battery.capacity == pytest.approx(30)
        assert max(s.batteryLevels["BAT1"]) <= 30 + 1e-3
        assert max(s.totalLoad["GC1"]) == pytest.approx(60 - 15, abs=0.1)


class TestObjectiveRates:
    def run(self, tmp_path, weights, rates=None):
        pytest.importorskip("oemof.solph")
        objective = deepcopy(TEMPLATE)
        for entry, weight in weights.items():
            objective[entry]["weight"] = weight
        options = {
            "oemof_objective": write_objective(tmp_path, objective),
            "cost_parameters_file": PRICE_SHEET_PATH,
        }
        if rates is not None:
            options["oemof_objective_rates"] = rates
        s = scenario.Scenario(get_battery_scenario(), tmp_path)
        s.run("oemof_solph", options)
        assert s.step_i == s.n_intervals
        return max(s.totalLoad["GC1"])

    @pytest.mark.parametrize("entry", ["grid_connection", "stationary_storage_sizing"])
    def test_missing_rate_aborts_only_if_weighted(self, tmp_path, entry):
        for rates in [None, {"GC1": dict()}]:
            with pytest.raises(Exception) as e:
                self.run(tmp_path, {entry: 1}, rates)
            msg = str(e.value)
            # GC, component and both possible causes
            for part in ["GC1", entry, "cost_params.json", "oemof_objective_rates"]:
                assert part in msg
        # weight 0: no rate needed
        self.run(tmp_path, {entry: 0})

    def test_rates_of_inactive_components_ignored(self, tmp_path):
        rates = {"GC1": {"grid_connection": 1e4, "stationary_storage_sizing": 1e4}}
        peak = self.run(tmp_path, {"capacity_charge": 0, "grid_connection": 0}, rates)
        assert peak == pytest.approx(60, abs=0.1)

    @pytest.mark.parametrize("rates", [
        {"GC1": {"grid_connection": -1}},
        {"GC1": {"stationary_storage_sizing": "25"}},
        {"GC1": {"grid_connection": None}},
        {"GC1": 3.166},
        [3.166],
    ])
    def test_invalid_rates_abort(self, tmp_path, rates):
        with pytest.raises(ValueError, match="oemof_objective_rates"):
            self.run(tmp_path, {"grid_connection": 1}, rates)

    def test_unknown_entries_warn(self, tmp_path):
        rates = {"GC1": {"grid_connection": 3.166, "grid_conection": 1}, "GC_X": dict()}
        with pytest.warns(UserWarning) as record:
            self.run(tmp_path, {"grid_connection": 1}, rates)
        msg = " ".join(str(w.message) for w in record)
        assert "GC_X" in msg
        assert "grid_conection" in msg

    def test_rates_logged_per_gc(self, tmp_path, caplog):
        caplog.set_level("INFO")
        self.run(tmp_path, {"grid_connection": 1, "stationary_storage_sizing": 0},
                 {"GC1": {"grid_connection": 3.166, "stationary_storage_sizing": 0.07}})
        messages = [r.getMessage() for r in caplog.records if "oemof_objective_rates" in r.message]
        assert any("GC1" in m and "3.17" in m and "0.07" in m for m in messages)


class TestOemofSolphObjective:
    def run(self, tmp_path, objective, options=None, **scenario_args):
        pytest.importorskip("oemof.solph")
        s = scenario.Scenario(get_two_gc_scenario(**scenario_args), tmp_path)
        s.run("oemof_solph", dict({
            "oemof_objective": write_objective(tmp_path, objective),
            "cost_parameters_file": PRICE_SHEET_PATH,
        }, **(options or dict())))
        assert s.step_i == s.n_intervals
        self.scenario = s
        # energy for vehicle per GC (fixed load subtracted)
        return {gc_id: sum(loads) / 4 - 20 * 24 for gc_id, loads in s.totalLoad.items()}

    def test_lp_uses_rates_from_cost_file(self, tmp_path):
        energy = self.run(tmp_path, TEMPLATE)
        # charging at GC_A (cheaper in cost file), not GC_B (cheaper signal price)
        assert energy["GC_A"] > 15
        assert energy["GC_B"] == pytest.approx(0, abs=0.1)

    def test_weight_zero_removes_energy_charges(self, tmp_path):
        objective = deepcopy(TEMPLATE)
        objective["gc_overrides"] = [{"gcs": ["GC_B"], "energy_charges": {"weight": 0}}]
        energy = self.run(tmp_path, objective)
        # energy at GC_B is free now
        assert energy["GC_A"] == pytest.approx(0, abs=0.1)
        assert energy["GC_B"] > 15

    def test_desired_soc_reached_despite_high_costs(self, tmp_path):
        # long simulation, high per-kW costs: penalty must still dominate
        n_days = 7
        objective = deepcopy(TEMPLATE)
        objective["capacity_charge"]["weight"] = 20
        self.run(tmp_path, objective, n_days=n_days, soc=0.5, desired_soc=0.8)
        socs = self.scenario.socs
        # SoC at departures from GC_A (6:00), GC_B (12:00) and GC_A (estimated, 23:00)
        for step in [24, 48, 92]:
            assert socs[step][0] > 0.8 - 1e-3

    def test_objective_path_option_from_simba(self, tmp_path):
        # SimBA passes the objective file as oemof_objective_path
        pytest.importorskip("oemof.solph")
        s = scenario.Scenario(get_two_gc_scenario(), tmp_path)
        s.run("oemof_solph", {
            "oemof_objective_path": write_objective(tmp_path, TEMPLATE),
            "cost_parameters_file": PRICE_SHEET_PATH,
        })
        assert s.step_i == s.n_intervals

    def test_missing_objective_aborts(self, tmp_path):
        pytest.importorskip("oemof.solph")
        s = scenario.Scenario(get_two_gc_scenario(), tmp_path)
        with pytest.raises(Exception, match="oemof_objective"):
            s.run("oemof_solph", {"cost_parameters_file": PRICE_SHEET_PATH})


class TestOemofSolphV2G:
    def test_discharge_limited_by_charging_curve(self, tmp_path, monkeypatch):
        # V2G vehicle (10 kW charging curve) at 50 kW station covers a 60 kW load peak
        pytest.importorskip("oemof.solph")
        from spice_ev.strategies import oemof_solph

        def t(hour):
            return f"2020-01-01T{hour:02d}:00:00+01:00"
        scenario_json = {
            "scenario": {"start_time": t(0), "interval": 15, "n_intervals": 96},
            "components": {
                "grid_connectors": {"GC1": {
                    "max_power": 200, "voltage_level": "MV",
                    "cost": {"type": "fixed", "value": 0.3}}},
                "charging_stations": {"CS1": {"max_power": 50, "min_power": 0, "parent": "GC1"}},
                "vehicle_types": {"bus": {
                    "name": "bus", "capacity": 100, "mileage": 100,
                    "charging_curve": [[0, 10], [1, 10]], "min_charging_power": 0,
                    "v2g": True}},
                "vehicles": {"bus_0": {
                    "vehicle_type": "bus", "soc": 0.9, "desired_soc": 0.1,
                    "connected_charging_station": "CS1", "estimated_time_of_departure": t(23)}},
            },
            "events": {
                "fixed_load": {"load_GC1": {
                    "start_time": t(0), "step_duration_s": 3600, "grid_connector_id": "GC1",
                    "values": [0] * 12 + [60] + [0] * 11}},
                "grid_operator_signals": [],
                "vehicle_events": [],
            },
        }
        # keep strategy instance to read planned SoC
        strategies = []

        class RecordingOemofSolph(oemof_solph.OemofSolph):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                strategies.append(self)
        monkeypatch.setattr(
            scenario.strategy, "class_from_str", lambda name: RecordingOemofSolph)

        s = scenario.Scenario(scenario_json, tmp_path)
        s.run("oemof_solph", {
            "oemof_objective": write_objective(tmp_path, TEMPLATE),
            "cost_parameters_file": PRICE_SHEET_PATH,
        })
        planned_soc = strategies[0].batteries["vehicle"]["bus_0"]
        max_soc_drop = max(a - b for a, b in zip(planned_soc, planned_soc[1:]))
        # 10 kW at GC for 15 min, battery losses included
        efficiency = s.components.vehicles["bus_0"].battery.efficiency
        limit = 10 / efficiency / 4 / 100
        assert max_soc_drop > 0.5 * limit
        assert max_soc_drop <= limit + 1e-6


def get_plan_scenario(gc_power=100, cs_power=200, storage_soc=0.5, n_vehicles=1, v_soc=0.1,
                      desired_soc=None):
    # one GC with stationary storage and vehicles connected all day (4 steps of 15 min)
    def t(hour):
        return f"2020-01-01T{hour:02d}:00:00+01:00"
    return {
        "scenario": {"start_time": t(0), "interval": 15, "n_intervals": 4},
        "components": {
            "grid_connectors": {"GC1": {
                "max_power": gc_power, "voltage_level": "MV",
                "cost": {"type": "fixed", "value": 0.3}}},
            "charging_stations": {f"CS{i}": {"max_power": cs_power, "min_power": 0,
                                             "parent": "GC1"} for i in range(n_vehicles)},
            "vehicle_types": {"bus": {
                "name": "bus", "capacity": 1000, "mileage": 100,
                "charging_curve": [[0, 300], [1, 300]], "min_charging_power": 0, "v2g": False}},
            "vehicles": {f"bus_{i}": {
                "vehicle_type": "bus", "soc": v_soc,
                "desired_soc": v_soc if desired_soc is None else desired_soc,
                "connected_charging_station": f"CS{i}", "estimated_time_of_departure": t(23)}
                for i in range(n_vehicles)},
            "batteries": {"BAT1": {
                "parent": "GC1", "capacity": 100, "soc": storage_soc, "efficiency": 0.95,
                "charging_curve_c_rate": [[0, 1], [1, 1]]}},
        },
        "events": {"grid_operator_signals": [], "vehicle_events": []},
    }


class TestOemofSolphPlanAsPower:
    def run(self, tmp_path, monkeypatch, scenario_json, power, socs=None):
        # run with given plan (constant grid-side power, optionally SoC per step) instead of
        # the optimized one
        pytest.importorskip("oemof.solph")
        from spice_ev.strategies import oemof_solph

        class PlannedOemofSolph(oemof_solph.OemofSolph):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.power = {kind: {c_id: [p] * 4 for c_id, p in plan.items()}
                              for kind, plan in power.items()}
                for kind, plan in (socs or dict()).items():
                    self.batteries[kind].update(plan)
        monkeypatch.setattr(
            scenario.strategy, "class_from_str", lambda name: PlannedOemofSolph)
        s = scenario.Scenario(scenario_json, tmp_path)
        s.run("oemof_solph", {
            "oemof_objective": write_objective(tmp_path, TEMPLATE),
            "cost_parameters_file": PRICE_SHEET_PATH,
        })
        assert s.step_i == s.n_intervals
        return s

    def test_storage_discharge_before_vehicle_charge(self, tmp_path, monkeypatch):
        # vehicle needs more than the GC limit, storage discharge covers the difference
        s = self.run(tmp_path, monkeypatch, get_plan_scenario(),
                     {"vehicle": {"bus_0": 150}, "stationary": {"BAT1": -50}})
        assert s.results[0]["commands"]["CS0"] == pytest.approx(150)
        assert s.totalLoad["GC1"][0] == pytest.approx(100)

    def test_optimized_plan_at_gc_limit(self, tmp_path):
        # desired SoC out of reach: LP charges with full GC power in every step
        pytest.importorskip("oemof.solph")
        s = scenario.Scenario(get_plan_scenario(desired_soc=0.3), tmp_path)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            s.run("oemof_solph", {
                "oemof_objective": write_objective(tmp_path, TEMPLATE),
                "cost_parameters_file": PRICE_SHEET_PATH,
            })
        assert s.step_i == s.n_intervals
        assert s.totalLoad["GC1"] == pytest.approx([100] * 4)
        assert max(s.totalLoad["GC1"]) <= 100
        assert not [w for w in caught if "capped" in str(w.message)]
        # planned power gives planned SoC: no deviation, 4 * 25 kWh * 0.95 charged
        assert not [w for w in caught if "deviates from plan" in str(w.message)]
        battery = s.strat.world_state.vehicles["bus_0"].battery
        assert battery.soc == pytest.approx(0.1 + 0.095, abs=1e-6)
        assert battery.soc == pytest.approx(s.strat.batteries["vehicle"]["bus_0"][-1], abs=1e-6)

    def test_gc_load_is_sum_of_planned_power(self, tmp_path, monkeypatch):
        s = self.run(tmp_path, monkeypatch, get_plan_scenario(),
                     {"vehicle": {"bus_0": 60}, "stationary": {"BAT1": 30}})
        assert s.results[0]["commands"]["CS0"] == pytest.approx(60)
        assert s.totalLoad["GC1"][0] == pytest.approx(90)

    def test_empty_storage_caps_vehicle_charge(self, tmp_path, monkeypatch):
        # planned storage discharge impossible: vehicle charge capped to GC limit, with warning
        with pytest.warns(UserWarning, match="GC GC1.*capped by 50.000 kW"):
            s = self.run(tmp_path, monkeypatch, get_plan_scenario(storage_soc=0),
                         {"vehicle": {"bus_0": 150}, "stationary": {"BAT1": -50}})
        assert s.results[0]["commands"]["CS0"] == pytest.approx(100)
        assert s.totalLoad["GC1"][0] == pytest.approx(100)

    def test_storage_charge_capped_before_vehicle(self, tmp_path, monkeypatch):
        with pytest.warns(UserWarning, match="charging of BAT1 capped by 20.000 kW"):
            s = self.run(tmp_path, monkeypatch, get_plan_scenario(),
                         {"vehicle": {"bus_0": 80}, "stationary": {"BAT1": 40}})
        assert s.results[0]["commands"]["CS0"] == pytest.approx(80)
        assert s.totalLoad["GC1"][0] == pytest.approx(100)

    def test_vehicle_charge_limited_by_cs_power(self, tmp_path, monkeypatch):
        s = self.run(tmp_path, monkeypatch, get_plan_scenario(gc_power=500, cs_power=100),
                     {"vehicle": {"bus_0": 150}, "stationary": {"BAT1": 0}})
        assert s.results[0]["commands"]["CS0"] == pytest.approx(100)

    def test_vehicle_behind_plan_does_not_catch_up(self, tmp_path, monkeypatch):
        # both vehicles planned with 150 kW at the GC limit, bus_1 far behind its planned SoC
        with pytest.warns(UserWarning, match="bus_1.*deviates from plan"):
            s = self.run(tmp_path, monkeypatch, get_plan_scenario(gc_power=300, n_vehicles=2),
                         {"vehicle": {"bus_0": 150, "bus_1": 150}, "stationary": {"BAT1": 0}},
                         {"vehicle": {"bus_1": [0.9] * 4}})
        for step in range(4):
            assert s.results[step]["commands"]["CS0"] == pytest.approx(150)
            assert s.results[step]["commands"]["CS1"] == pytest.approx(150)
            assert s.totalLoad["GC1"][step] == pytest.approx(300)


class TestOemofSolphStorageLosses:
    def run(self, tmp_path, loss_rate, scenario_json=None, sizing=None, rate=1, balanced=True):
        # battery scenario with lossy storage, returns scenario after simulation
        pytest.importorskip("oemof.solph")
        objective = deepcopy(TEMPLATE)
        objective["stationary_storage_balanced"]["value"] = balanced
        if sizing is not None:
            objective["stationary_storage_sizing"].update(dict({"weight": 1}, **sizing))
        scenario_json = scenario_json or get_battery_scenario(soc=0.5)
        scenario_json["components"]["batteries"]["BAT1"]["loss_rate"] = loss_rate
        s = scenario.Scenario(scenario_json, tmp_path)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            s.run("oemof_solph", {
                "oemof_objective": write_objective(tmp_path, objective),
                "cost_parameters_file": PRICE_SHEET_PATH,
                "oemof_objective_rates": {"GC1": {"stationary_storage_sizing": rate}},
            })
        assert s.step_i == s.n_intervals
        assert not [w for w in caught if "deviates from plan" in str(w.message)]
        return s

    def soc_deviation(self, s):
        # SpiceEV SoC at end of each step (after losses) vs planned SoC
        battery = s.strat.world_state.batteries["BAT1"]
        socs = [level / battery.capacity for level in s.batteryLevels["BAT1"][1:]]
        socs.append(battery.soc)
        plan = s.strat.batteries["stationary"]["BAT1"]
        return max(abs(soc - planned) for soc, planned in zip(socs, plan))

    @pytest.mark.parametrize("loss_rate", [
        {"relative": 1}, {"fixed_relative": 0.1}, {"fixed_absolute": 0.1}])
    def test_simulation_follows_lossy_plan(self, tmp_path, loss_rate):
        # unmodeled losses would drift about 0.1 SoC over the day
        s = self.run(tmp_path, loss_rate)
        assert self.soc_deviation(s) < 0.01
        # balanced: losses recharged
        assert s.strat.world_state.batteries["BAT1"].soc == pytest.approx(0.5, abs=0.01)

    def test_idle_storage_loses_per_time_step(self, tmp_path):
        # no load, unbalanced: full storage only decays, 1 % of content per 15 min step
        s = self.run(tmp_path, {"relative": 1},
                     get_battery_scenario(base_load=0, peak_load=0, soc=1), balanced=False)
        plan = s.strat.batteries["stationary"]["BAT1"]
        assert plan[0] == pytest.approx(0.99, abs=1e-6)
        assert plan[-1] == pytest.approx(0.99 ** 96, abs=1e-6)
        assert s.strat.world_state.batteries["BAT1"].soc == pytest.approx(0.99 ** 96, abs=1e-6)

    @pytest.mark.parametrize("loss_rate", [
        {"relative": 0.5}, {"fixed_relative": 0.05}, {"fixed_absolute": 0.05}])
    def test_sized_storage_follows_lossy_plan(self, tmp_path, loss_rate):
        s = self.run(tmp_path, loss_rate, get_battery_scenario(), {"min_capacity_kWh": 10})
        assert s.strat.storage_capacities["BAT1"] > 40
        assert self.soc_deviation(s) < 0.01

    def test_sizing_accounts_for_losses(self, tmp_path):
        # losses make peak shaving more expensive: smaller storage, none if it loses
        # most of its capacity per day (1 % per step)
        def capacity(loss_rate):
            s = self.run(tmp_path, loss_rate, get_battery_scenario(), {})
            return s.strat.storage_capacities["BAT1"]
        lossless = capacity(dict())
        assert lossless > 40
        assert capacity({"relative": 1}) < lossless - 5
        assert capacity({"fixed_relative": 1}) == pytest.approx(0, abs=1e-3)

    def test_sized_fixed_absolute_needs_min_capacity(self, tmp_path):
        with pytest.raises(ValueError, match="GC1.*fixed_absolute.*min_capacity_kWh"):
            self.run(tmp_path, {"fixed_absolute": 0.05}, get_battery_scenario(), {})


class TestGetGcRates:
    WEIGHTS = {"energy_charges": 1, "capacity_charge": 1}

    def get_rates(self, price_sheet, operator, voltage_level, energy, weights=None):
        return oemof_objective.get_gc_rates(
            price_sheet, "GC1", operator, voltage_level, energy,
            self.WEIGHTS if weights is None else weights)

    # expected net energy prices from test price sheet in ct/kWh: commodity + procurement 7.7
    # + levies 1.237 + concession fee 1.32 + electricity tax 2.05 (no VAT)
    def test_rlm_by_voltage_level(self):
        price_sheet = load_price_sheet()
        for voltage_level, price, capacity_charge in [
                ("MV", 14.627, 70.14),
                ("LV", 16.337, 64.33),
                ("HV/MV", 13.067, 101.52)]:
            rates = self.get_rates(price_sheet, "default_grid_operator", voltage_level, 2e5)
            assert rates["fee_type"] == "RLM"
            assert rates["energy_price"] == pytest.approx(price / 100)
            assert rates["capacity_charge"] == pytest.approx(capacity_charge)

    def test_slp_below_annual_energy_limit(self):
        rates = self.get_rates(load_price_sheet(), "default_grid_operator", "LV", 1e5)
        assert rates["fee_type"] == "SLP"
        assert rates["energy_price"] == pytest.approx(0.19787)
        # no capacity charge for SLP
        assert rates["capacity_charge"] == 0

    def test_fee_type_as_in_cost_calculation(self):
        # same 100,000 kWh rule as find_prices (automatic fee type), without its warning
        price_sheet = load_price_sheet()
        for energy in [2e5, -2e5, 1e5, 1e5 + 1, -1e5, 0, 5e4]:
            _, _, expected = costs.find_prices(
                price_sheet["default_grid_operator"], None, "MV",
                costs.UTILIZATION_TIME_PER_YEAR_EC, energy)
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                rates = self.get_rates(price_sheet, "default_grid_operator", "MV", energy)
            assert rates["fee_type"] == expected
            # capacity charge only for RLM
            assert (rates["capacity_charge"] > 0) == (expected == "RLM")

    def test_weight_zero_rates_not_needed(self):
        rates = self.get_rates(
            load_price_sheet(), "default_grid_operator", "MV", 2e5, {"energy_charges": 1})
        assert rates["capacity_charge"] == 0

    def test_pv_feed_in_remuneration_from_tier(self):
        # test price sheet: up to 10 / 40 / 100 kWp: 6.24 / 6.06 / 4.74 ct/kWh
        price_sheet = load_price_sheet()
        for pv_power, remuneration in [(0, 0), (5, 0.0624), (30, 0.0606), (100, 0.0474)]:
            rates = oemof_objective.get_gc_rates(
                price_sheet, "GC1", None, "MV", 2e5, self.WEIGHTS, pv_power)
            assert rates["feed_in_remuneration"] == pytest.approx(remuneration)
        # above highest tier: no remuneration
        with pytest.warns(UserWarning, match="200"):
            rates = oemof_objective.get_gc_rates(
                price_sheet, "GC1", None, "MV", 2e5, self.WEIGHTS, 200)
        assert rates["feed_in_remuneration"] == 0
        # part of energy charges: not needed with weight 0
        rates = oemof_objective.get_gc_rates(
            price_sheet, "GC1", None, "MV", 2e5, {"energy_charges": 0}, 30)
        assert rates["feed_in_remuneration"] == 0

    def test_fallbacks(self):
        with pytest.warns(UserWarning, match="MV"):
            rates = self.get_rates(load_price_sheet(), None, None, 2e5)
        assert rates["grid_operator"] == "default_grid_operator"
        assert rates["voltage_level"] == "MV"
        assert rates["energy_price"] == pytest.approx(0.14627)

    def test_missing_cost_entries_abort_if_weighted(self):
        price_sheet = load_price_sheet()
        for operator, voltage_level, missing in [
                ("unknown_operator", "MV", "unknown_operator"),
                ("default_grid_operator", "XV", "XV")]:
            for entry in self.WEIGHTS:
                with pytest.raises(Exception, match=f"GC1.*{missing}"):
                    self.get_rates(price_sheet, operator, voltage_level, 2e5, {entry: 1})
            # weight 0: rate not needed
            rates = self.get_rates(price_sheet, operator, voltage_level, 2e5, dict())
            assert rates["energy_price"] == 0
            # SLP: capacity charge not needed
            rates = self.get_rates(
                price_sheet, operator, voltage_level, 1e3, {"capacity_charge": 1})
            assert rates["capacity_charge"] == 0
        # other missing entries: clear message
        del price_sheet["default_grid_operator"]["concession_fee"]
        with pytest.raises(Exception, match="GC1.*default_grid_operator.*concession_fee"):
            self.get_rates(price_sheet, "default_grid_operator", "MV", 2e5)
        # SLP energy price and capacity charge do not depend on voltage level
        price_sheet = load_price_sheet()
        self.get_rates(price_sheet, "default_grid_operator", "XV", 1e3,
                       {"energy_charges": 1, "capacity_charge": 1})


class TestEnergyPrice:
    # test price sheet, RLM MV in €/kWh: procurement 0.077, commodity 0.0232, rest 0.04607
    RATES = oemof_objective.get_gc_rates(
        load_price_sheet(), "GC1", "default_grid_operator", "MV", 2e5,
        {"energy_charges": 1, "capacity_charge": 1})

    def test_rates_contain_components(self):
        assert self.RATES["procurement_price"] == pytest.approx(0.077)
        assert self.RATES["commodity_price"] == pytest.approx(0.0232)
        assert self.RATES["energy_price"] == pytest.approx(0.14627)

    @pytest.mark.parametrize("components, added", [
        (["procurement", "commodity"], 0.04607),
        (["procurement"], 0.04607 + 0.0232),
        (["commodity"], 0.04607 + 0.077),
        # only virtual costs in the series
        ([], 0.14627),
    ])
    def test_missing_components_filled_from_cost_file(self, components, added):
        series = [0.1, -0.05, 0.3]
        price, _ = oemof_objective.get_energy_price(self.RATES, series, components)
        assert list(price) == pytest.approx([p + added for p in series])

    def test_no_price_series_uses_fixed_rates(self):
        for series, components in [(None, ["procurement"]), ([0.1, 0.2], None)]:
            price, info = oemof_objective.get_energy_price(self.RATES, series, components)
            assert price == pytest.approx(0.14627)
            assert "no price series" in info

    def test_price_components_option(self):
        gc_ids = ["GC1", "GC2"]
        # direct SpiceEV call: series is procurement only
        assert oemof_objective.get_price_components(None, gc_ids) == {
            "GC1": ["procurement"], "GC2": ["procurement"]}
        # from SimBA: per GC, None = no price series (random prices)
        option = {"GC1": ["commodity", "procurement"], "GC2": None}
        assert oemof_objective.get_price_components(option, gc_ids) == option
        for invalid in [["procurement"], {"GC1": ["virtual"]}, {"GC1": "procurement"}]:
            with pytest.raises(ValueError, match="oemof_price_components"):
                oemof_objective.get_price_components(invalid, gc_ids)


class TestReadObjective:
    def test_missing_file_aborts(self, tmp_path):
        for path in [None, tmp_path / "missing.json"]:
            with pytest.raises(Exception, match="oemof_objective"):
                oemof_objective.read_objective(path, ["GC1"])

    def test_template_is_valid(self, tmp_path):
        settings = oemof_objective.read_objective(write_objective(tmp_path, TEMPLATE), ["GC1"])
        assert settings["GC1"]["electricity_costs_method"]["value"] == "fixed_wo_plw"
        assert settings["GC1"]["energy_charges"]["weight"] == 1

    def test_missing_entries_abort_and_are_listed(self, tmp_path):
        objective = deepcopy(TEMPLATE)
        del objective["capacity_charge"]
        del objective["stationary_storage_balanced"]["value"]
        del objective["electricity_costs_method"]["value"]
        path = write_objective(tmp_path, objective)
        with pytest.raises(Exception) as e:
            oemof_objective.read_objective(path, ["GC1"])
        msg = str(e.value)
        assert "capacity_charge" in msg
        assert "stationary_storage_balanced.value" in msg
        assert "electricity_costs_method.value" in msg
        # gc_overrides is optional, info is optional
        assert "gc_overrides" not in msg
        assert "info" not in msg

    def test_capex_entries_optional(self, tmp_path):
        objective = deepcopy(TEMPLATE)
        del objective["grid_connection"]
        del objective["stationary_storage_sizing"]
        objective["gc_overrides"] = [{"gcs": ["GC2"], "grid_connection": {"weight": 2},
                                      "stationary_storage_sizing": {"weight": 1}}]
        settings = oemof_objective.read_objective(
            write_objective(tmp_path, objective), ["GC1", "GC2"])
        # missing entry: off, no capacity limits
        assert settings["GC1"]["grid_connection"] == {"weight": 0}
        assert settings["GC1"]["stationary_storage_sizing"] == {
            "weight": 0, "min_capacity_kWh": 0, "max_capacity_kWh": None}
        # can be switched on per GC
        assert settings["GC2"]["grid_connection"] == {"weight": 2}
        assert settings["GC2"]["stationary_storage_sizing"] == {
            "weight": 1, "min_capacity_kWh": 0, "max_capacity_kWh": None}
        # missing field: default
        objective = deepcopy(TEMPLATE)
        objective["stationary_storage_sizing"] = {"weight": 1}
        settings = oemof_objective.read_objective(write_objective(tmp_path, objective), ["GC1"])
        assert settings["GC1"]["stationary_storage_sizing"] == {
            "weight": 1, "min_capacity_kWh": 0, "max_capacity_kWh": None}

    def test_grid_feed_in_source(self, tmp_path):
        # optional, default direct_pv_only, can be overridden per GC
        objective = deepcopy(TEMPLATE)
        del objective["grid_feed_in_source"]
        objective["gc_overrides"] = [{"gcs": ["GC2"], "grid_feed_in_source": {"value": "none"}}]
        settings = oemof_objective.read_objective(
            write_objective(tmp_path, objective), ["GC1", "GC2"])
        assert settings["GC1"]["grid_feed_in_source"] == {"value": "direct_pv_only"}
        assert settings["GC2"]["grid_feed_in_source"] == {"value": "none"}

    def test_unknown_entries_warn(self, tmp_path):
        objective = deepcopy(TEMPLATE)
        objective["grid_conection"] = {"weight": 1}
        # entry of former format
        objective["feed_in_remuneration"] = {"weight": 1}
        objective["energy_charges"]["wieght"] = 2
        # storage sizing is switched by its weight
        objective["stationary_storage_sizing"]["optimize_capacity"] = True
        objective["gc_overrides"] = [
            {"gcs": ["GC1"], "capacity_chrge": {"weight": 0}},
            {"gcs": ["GC1"], "capacity_charge": {"weigth": 0}},
        ]
        path = write_objective(tmp_path, objective)
        with pytest.warns(UserWarning) as record:
            oemof_objective.read_objective(path, ["GC1"])
        msg = " ".join(str(w.message) for w in record)
        for unknown in ["grid_conection", "feed_in_remuneration", "energy_charges.wieght",
                        "capacity_chrge",
                        "capacity_charge.weigth", "stationary_storage_sizing.optimize_capacity"]:
            assert unknown in msg

    def test_gc_overrides(self, tmp_path, caplog):
        objective = deepcopy(TEMPLATE)
        objective["gc_overrides"] = [
            {"gcs": ["A", "C"], "stationary_storage_sizing": {
                "weight": 1, "max_capacity_kWh": 5000}},
            {"gcs": ["C", "X"], "electricity_costs_method": {"value": "fixed_w_plw"},
             "stationary_storage_sizing": {"max_capacity_kWh": 100}},
        ]
        path = write_objective(tmp_path, objective)
        caplog.set_level("INFO")
        with pytest.warns(UserWarning, match="X"):
            settings = oemof_objective.read_objective(path, ["A", "B", "C"])
        assert set(settings) == {"A", "B", "C"}
        # B: global settings
        assert settings["B"]["stationary_storage_sizing"] == {
            "weight": 0, "min_capacity_kWh": 0, "max_capacity_kWh": None}
        # A: partial override, min_capacity_kWh stays global
        assert settings["A"]["stationary_storage_sizing"] == {
            "weight": 1, "min_capacity_kWh": 0, "max_capacity_kWh": 5000}
        assert settings["A"]["electricity_costs_method"]["value"] == "fixed_wo_plw"
        # C: both rules, later rule wins on same field
        assert settings["C"]["stationary_storage_sizing"] == {
            "weight": 1, "min_capacity_kWh": 0, "max_capacity_kWh": 100}
        assert settings["C"]["electricity_costs_method"]["value"] == "fixed_w_plw"
        # effective settings logged per GC
        for gc_id in "ABC":
            assert any(f"GC {gc_id}" in r.message for r in caplog.records)

    def test_entries_must_be_objects(self, tmp_path):
        for key, value in [("energy_charges", 1), ("gc_overrides", ["GC1"]),
                           ("gc_overrides", [{"gcs": ["GC1"], "energy_charges": 0}])]:
            objective = deepcopy(TEMPLATE)
            objective[key] = value
            with pytest.raises(ValueError):
                oemof_objective.read_objective(write_objective(tmp_path, objective), ["GC1"])

    @pytest.mark.parametrize("entry, field, value", [
        ("electricity_costs_method", "value", "fixed"),
        ("energy_charges", "weight", -1),
        ("capacity_charge", "weight", "1"),
        ("stationary_storage_sizing", "weight", -1),
        ("stationary_storage_sizing", "min_capacity_kWh", -5),
        ("stationary_storage_sizing", "max_capacity_kWh", -5),
        ("stationary_storage_balanced", "value", 1),
        ("grid_feed_in_source", "value", "all"),
    ])
    def test_invalid_values_abort(self, tmp_path, entry, field, value):
        objective = deepcopy(TEMPLATE)
        objective[entry][field] = value
        with pytest.raises(ValueError, match=f"{entry}.{field}"):
            oemof_objective.read_objective(write_objective(tmp_path, objective), ["GC1"])
        # same in gc_overrides
        objective = deepcopy(TEMPLATE)
        objective["gc_overrides"] = [{"gcs": ["GC1"], entry: {field: value}}]
        with pytest.raises(ValueError, match=f"{entry}.{field}"):
            oemof_objective.read_objective(write_objective(tmp_path, objective), ["GC1"])
