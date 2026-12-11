from argparse import Namespace
import json
from pathlib import Path
import pytest

from spice_ev import events, scenario, strategy
from spice_ev.generate import generate_schedule

TEST_REPO_PATH = Path(__file__).parent


def get_test_json():
    # get minimum working json example
    return {
        "scenario": {
            "start_time": "2020-01-01T00:00:00+02:00",
            "interval": 15,
            "n_intervals": 96
        },
        "components": {
            "grid_connectors": {},
            "charging_stations": {},
            "vehicle_types": {},
            "vehicles": {},
        },
        "events": {
            "fixed_load": {},
            "grid_operator_signals": [],
            "vehicle_events": [],
        }
    }


def load_json(filename):
    with open(filename, 'r') as f:
        return json.load(f)


def to_c_rate(scenario_json):
    # replace absolute curves of vehicle types and batteries by C-rate curves (same kW)
    comps = scenario_json["components"]
    for info in [*comps.get("vehicle_types", {}).values(), *comps.get("batteries", {}).values()]:
        for name in ["charging_curve", "discharge_curve"]:
            points = info.pop(name, None)
            if points is not None:
                info[f"{name}_c_rate"] = [[soc, power / info["capacity"]] for soc, power in points]
    return scenario_json


class TestCaseBase:
    def assertIsFile(self, path):
        assert path.exists()
        assert path.is_file()


class TestScenarios(TestCaseBase):

    # TEST BASIC FUNCTIONALITY
    def test_scenario_times(self):
        # correct number of timesteps?
        j = get_test_json()
        s = scenario.Scenario(j)
        assert s.n_intervals == 96

        # either n_intervals or stop time, not both
        j['scenario']['stop_time'] = "2020-01-01T01:00:00+02:00"
        with pytest.raises(AssertionError):
            s = scenario.Scenario(j)

        # remove n_intervals, stop time remains: success, four timesteps
        del j['scenario']['n_intervals']
        s = scenario.Scenario(j)
        assert s.n_intervals == 4

    def test_backwards_compatibility(self):
        # components used to be called constants
        j = get_test_json()
        j["constants"] = j.pop("components")
        scenario.Scenario(j)

        # event names changed
        j = get_test_json()
        # add dummy GC
        j["components"]["grid_connectors"]["test_gc"] = {"max_power": 42}

        # external_load -> fixed_load
        del j["events"]["fixed_load"]
        # add dummy events
        j["events"]["external_load"] = {"test": {
            "start_time": j["scenario"]["start_time"],
            "step_duration_s": 60,
            "grid_connector_id": "test_gc",
            "values": [0]
        }}

        # energy_feed_in -> local_generation
        j["events"]["energy_feed_in"] = {"test": {
            "start_time": j["scenario"]["start_time"],
            "step_duration_s": 60,
            "grid_connector_id": "test_gc",
            "values": [0, 1]
        }}

        s = scenario.Scenario(j)
        assert len(s.events.fixed_load_lists["test"].values) == 1
        assert len(s.events.local_generation_lists["test"].values) == 2

    def test_empty(self):
        test_json = {
            "scenario": {
                "start_time": "2020-01-01T00:00:00+02:00",
                "interval": 15,
                "n_intervals": 10
            }
        }
        s = scenario.Scenario(test_json)
        s.run('greedy', {})
        assert s.n_intervals == 10
        assert s.step_i == 10

        test_json["components"] = {"grid_connectors": {"GC1": {"max_power": 42}}}
        s = scenario.Scenario(test_json)
        strat = strategy.Strategy(s.components, s.start_time, **{"interval": s.interval})
        with pytest.raises(Exception):
            # GC has neither cost nor schedule
            strat.pre_step()

    def test_zero_intervals(self):
        test_json = {
            "scenario": {
                "start_time": "1970-01-01T00:00:00+00:00",
                "interval": 15,
                "n_intervals": 0
            }
        }
        s = scenario.Scenario(test_json)
        s.run('greedy', {})
        assert s.n_intervals == 0
        assert s.step_i == 0

    def test_file(self):
        # open from file
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_A.json'
        scenario.Scenario(load_json(input), input.parent)

    def test_stop_time(self):
        # set stop time for grid operator signals and load events
        # basic scenario with fixed load and PV
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_B.json'
        scenario_json = load_json(input)
        # add stop time to fixed load and PV
        # fixed load: 00:00 - 02:00
        scenario_json["events"]["fixed_load"]["building"]["stop_time"] = "2018-01-01T02:00:00+02:00"
        # PV: 00:00 - 15:00
        scenario_json["events"]["local_generation"]["example_pv"]["stop_time"] = (
            "2018-01-01T15:00:00+02:00"
        )
        # price timeseries: remove static values, read from CSV
        scenario_json["events"]["grid_operator_signals"] = list()
        scenario_json["events"]["energy_price_from_csv"] = {
            "csv_file": str(TEST_REPO_PATH / 'test_data/input_test_strategies/example_load.csv'),
            "start_time": "2018-01-01T00:00:00+02:00",
            "stop_time": "2018-01-01T01:00:00+02:00",
            "step_duration_s": 15*60,
            "column": "value",
            "grid_connector_id": "GC1",
        }
        # generate scenario
        s = scenario.Scenario(scenario_json, input.parent)
        # check event list lengths
        fixed = s.events.fixed_load_lists["building"].get_events("", events.FixedLoad)
        pv = s.events.local_generation_lists["example_pv"]
        pv = pv.get_events("", events.LocalEnergyGeneration)
        grid = s.events.grid_operator_signals
        assert len(fixed) == 2 * 6 + 1  # 2 * 10 minute steps
        assert len(pv) == 15 * 1 + 1  # 15 * 60 minute steps
        assert len(grid) == 1 * 4 + 1  # 1 * 15 minute steps
        # run scenario
        s.run('greedy', dict())
        assert s.step_i == s.n_intervals

    def test_set_connector_power(self):
        s = scenario.Scenario({
            "scenario": {
                "start_time": "2020-01-01T00:00:00+02:00",
                "interval": 15,
                "n_intervals": 10
            },
            "components": {"grid_connectors": {"GC1": {
                "max_power": 1000,
                "cost": {"type": "fixed", "value": 0.1}
            }}},
            "events": {"grid_operator_signals": [{
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T00:05:00+02:00",
                "grid_connector_id": "GC1",
                "max_power": 500,
              }, {
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T00:25:00+02:00",
                "grid_connector_id": "GC1",
                "cost": {"type": "fixed", "value": 0.2}
              }, {
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T00:35:00+02:00",
                "grid_connector_id": "GC1",
                "max_power": 2000,
              }, {
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T00:50:00+02:00",
                "grid_connector_id": "GC1",
                "max_power": 2000,
              },
            ]}
        })
        strat = strategy.Strategy(s.components, s.start_time, **{"interval": s.interval})
        event_steps = s.events.get_event_steps(s.start_time, s.n_intervals, s.interval)
        strat.pre_step(event_steps[0])
        strat.step()
        # start of scenario: initial value
        assert strat.world_state.grid_connectors["GC1"].cur_max_power == 1000
        strat.pre_step()
        strat.step()
        # first step: max_power set
        assert strat.world_state.grid_connectors["GC1"].cur_max_power == 500
        strat.pre_step()
        strat.step()
        # second step: grid event without max_power => retain value
        assert strat.world_state.grid_connectors["GC1"].cur_max_power == 500
        strat.pre_step()
        strat.step()
        # third step: max_power higher than initial value: clip
        assert strat.world_state.grid_connectors["GC1"].cur_max_power == 1000
        # fourth step: no max power of connector: set max_power of event
        strat.world_state.grid_connectors["GC1"].max_power = None
        strat.pre_step()
        strat.step()
        assert strat.world_state.grid_connectors["GC1"].cur_max_power == 2000

    def test_vehicle_soc(self):
        s = scenario.Scenario({
            "scenario": {
                "start_time": "2020-01-01T00:00:00+02:00",
                "interval": 15,
                "n_intervals": 10
            },
            "components": {
                "vehicle_types": {
                    "t": {"name": "t", "capacity": 100, "charging_curve": [[0, 100], [1, 100]]}},
                "vehicles": {"t1": {"vehicle_type": "t", "soc": 0.3, "desired_soc": 0.5}}
            },
            "events": {"vehicle_events": [{
                "signal_time": "1970-01-01T00:00:00+02:00",
                "start_time": "1970-01-01T00:00:00+02:00",
                "vehicle_id": "t1",
                "event_type": "departure",
                "update": {}
              }, {
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T00:05:00+02:00",
                "vehicle_id": "t1",
                "event_type": "arrival",
                "update": {"soc_delta": -0.1, "desired_soc": 0.5}
              }, {
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T00:20:00+02:00",
                "vehicle_id": "t1",
                "event_type": "departure",
                "update": {}
              }, {
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T00:35:00+02:00",
                "vehicle_id": "t1",
                "event_type": "arrival",
                "update": {
                    "soc_delta": -0.6, "desired_soc": 0.5, "connected_charging_station": "cs"}
              }, {
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T00:50:00+02:00",
                "vehicle_id": "t1",
                "event_type": "departure",
                "update": {}
              }, {
                "signal_time": "2020-01-01T00:00:00+02:00",
                "start_time": "2020-01-01T01:05:00+02:00",
                "vehicle_id": "t1",
                "event_type": "arrival",
                "update": {"soc_delta": -0.6, "desired_soc": 0.5}
              },
            ]}
        })
        strat = strategy.Strategy(s.components, s.start_time, **{"interval": s.interval})
        event_steps = s.events.get_event_steps(s.start_time, s.n_intervals, s.interval)
        # pre-step: initial soc
        assert strat.world_state.vehicles["t1"].battery.soc == 0.3
        # first step: update for timesteps before scenario start (set desired soc if needed)
        strat.pre_step(event_steps[0])
        strat.step()
        assert strat.world_state.vehicles["t1"].battery.soc == 0.5
        # second step: normal arrival with delta_soc = 0.1
        strat.pre_step()
        strat.step()
        assert strat.world_state.vehicles["t1"].battery.soc == 0.4
        strat.world_state.vehicles["t1"].battery.soc = 0.5
        # third step: normal departure
        strat.pre_step()
        strat.step()
        assert strat.world_state.vehicles["t1"].battery.soc == 0.5
        # fourth step: arrival with negative soc
        strat.ALLOW_NEGATIVE_SOC = True
        strat.RESET_NEGATIVE_SOC = True
        strat.pre_step()
        strat.step()
        assert strat.world_state.vehicles["t1"].battery.soc == 0
        # fifth step: departure with soc below desired
        strat.world_state.vehicles["t1"].battery.soc = 0.4
        strat.pre_step()
        strat.step()
        assert strat.margin_counter == 1
        # sixth step: error when arriving with negative soc
        strat.ALLOW_NEGATIVE_SOC = False
        with pytest.raises(RuntimeError):
            strat.pre_step()

    def test_double_arrival_warning(self):
        # test for warning when a vehicle arrives multiple times (already at charging station)
        # setup basic scenario: 1 vehicle and arrival event
        scenario_json = get_test_json()
        scenario_json["components"] = {
            "vehicle_types": {
                "t": {"name": "t", "capacity": 100, "charging_curve": [[0, 100], [1, 100]]}},
            "vehicles": {"t1": {"vehicle_type": "t", "soc": 0.3, "desired_soc": 0.5}},
            "grid_connectors": {"gc": {"max_power": 1000, "cost": {"type": "fixed", "value": 1}}},
            "charging_stations": {"cs": {"max_power": 100, "parent": "gc"}},
        }
        scenario_json["events"] = {"vehicle_events": [{
            "signal_time": "2020-01-01T01:00:00+02:00",
            "start_time": "2020-01-01T01:00:00+02:00",
            "vehicle_id": "t1",
            "event_type": "arrival",
            "update": {"soc_delta": -0.1, "desired_soc": 0.5, "connected_charging_station": "cs"}
        }]}
        # standing since beginning: set initial charging station
        scenario_json["components"]["vehicles"]["t1"]["connected_charging_station"] = "cs"
        s = scenario.Scenario(scenario_json)
        with pytest.warns(Warning) as record:
            s.run('greedy', {})
            # should be only warning
            assert "already charging" in str(record.list[0].message)
        # reset initial charging station
        scenario_json["components"]["vehicles"]["t1"]["connected_charging_station"] = None
        # double arrival event
        scenario_json["events"]["vehicle_events"].append({
            "signal_time": "2020-01-01T02:00:00+02:00",
            "start_time": "2020-01-01T02:00:00+02:00",
            "vehicle_id": "t1",
            "event_type": "arrival",
            "update": {"soc_delta": -0.1, "desired_soc": 0.5, "connected_charging_station": "cs"}
        })
        s = scenario.Scenario(scenario_json)
        with pytest.warns(Warning) as record:
            s.run('greedy', {})
            assert "already charging" in str(record.list[0].message)

    # TEST SCENARIOS WITH BATTERY, LOCAL GENERATION AND FIXED LOAD (Scenario A)
    def test_scenario_A(self):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_A.json'
        s = scenario.Scenario(load_json(input), input.parent)
        for strat in ['greedy', 'balanced', 'balanced_market', 'flex_window']:
            s.run(strat, {})
            assert s.step_i == s.n_intervals

    # TEST with battery, local generation, fixed load and V2G (Scenario B)
    def test_scenario_B(self):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_B.json'
        s = scenario.Scenario(load_json(input), input.parent)
        for strat in ['greedy', 'balanced', 'balanced_market', 'flex_window']:
            s.run(strat, {})
            assert s.step_i == s.n_intervals

    # TEST with battery, local generation, fixed load, V2G and schedule (Scenario C)
    def test_scenario_C1(self):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_C1.json'
        s = scenario.Scenario(load_json(input), input.parent)
        for strat in ['greedy', 'balanced', 'balanced_market', 'flex_window']:
            s.run(strat, {"testing": True})
            assert s.step_i == s.n_intervals
            for gcID, gc in s.components.grid_connectors.items():
                assert s.testing["max_total_load"] <= s.components.grid_connectors[gcID].max_power
                assert s.testing["max_total_load"] > 0

    @pytest.mark.parametrize("strat", ["greedy", "balanced", "peak_shaving"])
    def test_c_rate_input_same_result(self, strat):
        # scenario C1: vehicles with V2G and stationary battery
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_C1.json'
        results = []
        for scenario_json in [load_json(input), to_c_rate(load_json(input))]:
            s = scenario.Scenario(scenario_json, input.parent)
            s.run(strat, {"testing": True})
            results.append(s)
        absolute, c_rate = results
        assert c_rate.testing["timeseries"]["total_load"] == pytest.approx(
            absolute.testing["timeseries"]["total_load"])
        assert c_rate.batteryLevels["BAT1"] == pytest.approx(absolute.batteryLevels["BAT1"])

    def test_peak_load_window(self):
        for scenario_file in [
                "scenario_A.json", "scenario_B.json", "scenario_C1.json", "scenario_C3.json"]:
            input = TEST_REPO_PATH / f"test_data/input_test_strategies/{scenario_file}"
            s = scenario.Scenario(load_json(input), input.parent)
            s.run("peak_load_window", {"time_windows":
                  TEST_REPO_PATH / "test_data/input_test_strategies/time_windows_example.json"})
            assert s.step_i == s.n_intervals

    def test_distributed_D(self):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/bus_scenario_D.json'
        s = scenario.Scenario(load_json(input), input.parent)
        s.run('distributed', {"testing": True, "strategy_option": [["ALLOW_NEGATIVE_SOC", True]],
                              "margin": 1})
        assert s.step_i == s.n_intervals
        max_power = 0
        for gcID, gc in s.components.grid_connectors.items():
            max_power += s.components.grid_connectors[gcID].max_power
        assert s.testing["max_total_load"] <= max_power
        assert s.testing["max_total_load"] > 0

    def test_oemof_aborts_with_opps(self):
        # scenario has opportunity stations: oemof not allowed (as strategy or sub-strategy)
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/bus_scenario_D.json'
        msg = "oemof-solph strategy is only valid for depot stations"
        for strat_name, options in [
                ("oemof_solph", {}),
                ("distributed", {"strategy_deps": "oemof_solph"}),
                ("distributed", {"strategy_opps": "oemof_solph"})]:
            s = scenario.Scenario(load_json(input), input.parent)
            with pytest.raises(Exception, match=msg):
                s.run(strat_name, options)
        # oemof never allowed as strategy_opps, even without opportunity stations
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_C3.json'
        s = scenario.Scenario(load_json(input), input.parent)
        with pytest.raises(Exception, match="can't be used as strategy_opps"):
            s.run("distributed", {"strategy_opps": "oemof_solph"})

    def test_pv_bat(self):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_PV_Bat.json'
        s = scenario.Scenario(load_json(input), input.parent)
        s.run('greedy', {"testing": True})
        assert pytest.approx(s.testing["max_total_load"]) == 0
        assert s.testing["sum_local_generation_per_h"]["GC1"] == 246.0
        assert s.strat.world_state.batteries["BAT1"].soc > 0

    # TEST STRATEGY OUTPUTS
    def test_general_outputs(self):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_C1.json'
        s = scenario.Scenario(load_json(input), input.parent)
        s.run('greedy', {"testing": True})

        assert s.testing["avg_total_standing_time"]["GC1"] == 17.75
        assert s.testing["avg_stand_time"]["GC1"] == 8.875
        assert round(s.testing["avg_needed_energy"]["GC1"], 2) == 0.73
        assert round(s.testing["avg_drawn_power"]["GC1"], 2) == 0.01
        assert round(s.testing["sum_local_generation_per_h"]["GC1"], 2) == 347.59
        assert round(s.testing["vehicle_battery_cycles"]["GC1"], 2) == 1.43
        assert round(s.testing["avg_flex_per_window"]["GC1"][0], 2) == 368.57
        assert round(s.testing["avg_flex_per_window"]["GC1"][3], 2) == 375.71
        assert round(s.testing["sum_energy_per_window"]["GC1"][0], 2) == 0.21
        assert round(s.testing["sum_energy_per_window"]["GC1"][3], 2) == 0.04
        load = [0] * 96
        for key, values in s.testing["timeseries"]["loads"]["GC1"].items():
            load = [a + b for a, b in zip(load, values)]
        cs_load = [sum(item) for item in s.testing["timeseries"]["sum_cs"]]
        total_load = [a + b for a, b in zip(load, cs_load)]
        assert sum([round(a - b, 3) for a, b in zip(total_load, s.testing["timeseries"][
            "total_load"])]) == 0
        assert s.testing["max_total_load"] <= s.components.grid_connectors["GC1"].max_power
        assert s.testing["max_total_load"] > 0

    def test_flex_window_all_loaded_in_windows(self):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_C2.json'
        s = scenario.Scenario(load_json(input), input.parent)
        s.run('flex_window', {"testing": True})

        # check if vehicles are only loaded in window
        cs_load = [sum(item) for item in s.testing["timeseries"]["sum_cs"]]
        indices_load_vehicle = [idx for idx, val in enumerate(cs_load) if round(val) > 0]
        for idx in indices_load_vehicle:
            assert s.testing["timeseries"]["schedule"]["GC1"][idx] is True
        # check if vehicles are only unloaded outside window
        indices_unload_vehicle = [idx for idx, val in enumerate(cs_load) if round(val, 2) < 0]
        for idx in indices_unload_vehicle:
            assert s.testing["timeseries"]["schedule"]["GC1"][idx] is False
        # check if batteries are only loaded in window
        indices_load_battery = [idx for idx, val in enumerate(s.testing["timeseries"]["loads"]
                                                              ["GC1"]["BAT1"]) if val > 0]
        for idx in indices_load_battery:
            assert s.testing["timeseries"]["schedule"]["GC1"][idx] is True
        # check if batteries are only unloaded outside window
        indices_unload_battery = [idx for idx, val in enumerate(s.testing["timeseries"]["loads"]
                                                                ["GC1"]["BAT1"]) if val < 0]
        for idx in indices_unload_battery:
            assert s.testing["timeseries"]["schedule"]["GC1"][idx] is False

    def test_flex_window_not_loaded_in_windows(self):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_C2.json'
        s = scenario.Scenario(load_json(input), input.parent)
        s.run('flex_window', {"testing": True})

        # check if vehicles are loaded with max power in window
        cs_load = [sum(item) for item in s.testing["timeseries"]["sum_cs"]]
        indices_load_vehicle = [idx for idx, val in enumerate(cs_load) if val > 0]
        for idx in indices_load_vehicle:
            if s.testing["timeseries"]["schedule"]["GC1"][idx] is True:
                if round(cs_load[idx], 0) > 0:
                    assert round(cs_load[idx], 0) == s.components.charging_stations[
                        "CS_golf_0"].max_power
        # check if batteries are only loaded in window
        indices_load_battery = [idx for idx, val in enumerate(s.testing["timeseries"]["loads"]
                                                              ["GC1"]["BAT1"]) if val > 0]
        for idx in indices_load_battery:
            assert s.testing["timeseries"]["schedule"]["GC1"][idx] is True
        # check if batteries are only unloaded outside window
        indices_unload_battery = [idx for idx, val in enumerate(s.testing["timeseries"]["loads"]
                                                                ["GC1"]["BAT1"]) if val < 0]
        for idx in indices_unload_battery:
            assert s.testing["timeseries"]["schedule"]["GC1"][idx] is False

    def test_distributed_C3_prioritization(self):
        # scenario with really low GC power, but supporting stationary battery
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_C3.json'
        s = scenario.Scenario(load_json(input), input.parent)
        s.run('distributed', {"testing": True})
        # GC power must have reached maximum
        assert pytest.approx(s.testing["max_total_load"]) == 5
        # GC power must always be max or zero
        for load in s.testing["timeseries"]["total_load"]:
            assert pytest.approx(load) == 0 or pytest.approx(load) == 5
        cs = s.testing["timeseries"]["sum_cs"]
        cs_1 = [x for x in cs if x[0] != 0]
        cs_2 = [x for x in cs if x[1] != 0]
        # only one cs at a time
        assert [x[1] == 0 for x in cs_1]
        assert [x[0] == 0 for x in cs_2]
        # assert that vehicles are charged balanced
        assert len(set([round(x[0], 2) for x in cs_1])) == 1
        # not enough power for both vehicles and battery won't support in depot

    def test_distributed_C3_outputs(self, tmp_path):
        input = TEST_REPO_PATH / 'test_data/input_test_strategies/scenario_C3.json'
        save_results = tmp_path / 'save_results.json'
        save_timeseries = tmp_path / 'save_timeseries.csv'
        save_soc = tmp_path / 'save_soc.csv'
        s = scenario.Scenario(load_json(input), input.parent)
        s.run('distributed', {
            "testing": True,
            "save_results": save_results,
            "save_timeseries": save_timeseries,
            "save_soc": save_soc})
        self.assertIsFile(save_results)
        self.assertIsFile(save_timeseries)
        self.assertIsFile(save_soc)

    def test_schedule(self, tmp_path):
        for input in ["scenario_C3.json", "scenario_PV_Bat.json"]:
            # generate schedule -> copy scenario file to tmp
            src = TEST_REPO_PATH / f"test_data/input_test_strategies/{input}"
            dst = tmp_path / "scenario.json"
            dst.write_text(src.read_text())
            schedule = tmp_path / "schedule.csv"
            for load_strat in ["collective", "individual"]:
                # create schedule
                generate_schedule.generate_schedule(Namespace(
                    scenario=dst,
                    input=TEST_REPO_PATH/"test_data/input_test_generate/example_grid_situation.csv",
                    output=schedule,
                    individual=load_strat == "individual",
                    core_standing_time={
                        "times": [{"start": [22, 0], "end": [5, 0]}], "no_drive_days": [6]
                    },
                    visual=False,
                    config=None,
                ))
                with dst.open('r') as f:
                    j = json.load(f)
                s = scenario.Scenario(j, tmp_path)
                s.run('schedule', {"LOAD_STRAT": load_strat})
                assert s.step_i == s.n_intervals

    def test_schedule_c_rate_input_same_result(self, tmp_path):
        src = TEST_REPO_PATH / "test_data/input_test_strategies/scenario_C3.json"
        dst = tmp_path / "scenario.json"
        dst.write_text(src.read_text())
        generate_schedule.generate_schedule(Namespace(
            scenario=dst,
            input=TEST_REPO_PATH/"test_data/input_test_generate/example_grid_situation.csv",
            output=tmp_path / "schedule.csv",
            individual=True,
            core_standing_time={"times": [{"start": [22, 0], "end": [5, 0]}], "no_drive_days": [6]},
            visual=False,
            config=None,
        ))
        results = []
        for scenario_json in [load_json(dst), to_c_rate(load_json(dst))]:
            s = scenario.Scenario(scenario_json, tmp_path)
            s.run('schedule', {"LOAD_STRAT": "individual", "testing": True})
            results.append(s)
        absolute, c_rate = results
        assert c_rate.testing["timeseries"]["total_load"] == pytest.approx(
            absolute.testing["timeseries"]["total_load"])
        assert c_rate.batteryLevels["BAT1"] == pytest.approx(absolute.batteryLevels["BAT1"])

    def test_schedule_battery(self):
        test_json = {
            "scenario": {
                "start_time": "2020-01-01T00:00:00+02:00",
                "interval": 15,
                "n_intervals": 10
            },
            "components": {
                "grid_connectors": {
                    "GC": {
                        "max_power": 100,
                        "target": 5
                    }
                },
                "batteries": {
                    "BAT": {
                        "parent": "GC",
                        "charging_curve": [(0, 10), (1, 10)],
                        "capacity": 10,
                        "soc": 0.5,
                    }
                }
            },
        }
        s = scenario.Scenario(test_json)
        # schedule too high => charge battery (must not overflow)
        s.run('schedule', {"LOAD_STRAT": "individual", "testing": True})
        # test battery
        assert pytest.approx(s.batteryLevels["BAT"][-1]) == 10

        # schedule too low => discharge battery (must not become negative)
        s.components.grid_connectors["GC"].target = -5
        s.run('schedule', {"LOAD_STRAT": "individual", "testing": True})
        # test battery
        assert pytest.approx(s.batteryLevels["BAT"][-1]) == 0

    def test_low_price(self):
        s = scenario.Scenario({
            "scenario": {
                "start_time": "2020-01-01T00:00:00+02:00",
                "interval": 15,
                "n_intervals": 10
            },
            "components": {
                "grid_connectors": {"GC": {
                    "max_power": 100,
                    "cost": {"type": "fixed", "value": 0.1}
                }},
                "batteries": {"BAT": {
                    "parent": "GC",
                    "charging_curve": [(0, 10), (1, 10)],
                    "capacity": 10,
                    "soc": 0.5,
                }}
            }
        })
        strat = strategy.Strategy(s.components, s.start_time, **{"interval": s.interval})
        strat.PRICE_THRESHOLD = 0
        strat.world_state.grid_connectors["GC"].cost["value"] = 0.1
        strat.update_batteries()
        # battery not charged because price higher than threshold
        assert strat.world_state.batteries["BAT"].soc == 0.5
        strat.world_state.grid_connectors["GC"].cost["value"] = -0.1
        strat.update_batteries()
        # battery charged because price is lower than threshold
        assert strat.world_state.batteries["BAT"].soc > 0.5


def test_apply_battery_losses():
    test_json = {
        "scenario": {
            "start_time": "2020-01-01T00:00:00+02:00",
            "interval": 15,
            "n_intervals": 100
        },
        "components": {
            "vehicle_types": {
                "test": {
                    "name": "test",
                    "capacity": 100,
                    "charging_curve": [(0, 1), (1, 1)],
                    "loss_rate": None
                }
            },
            "vehicles": {
                "test_vehicle": {"vehicle_type": "test", "soc": 1}
            },
            "batteries": {
                "test_battery": {
                    "parent": "GC",
                    "charging_curve": [(0, 1), (1, 1)],
                    "capacity": 100,
                    "soc": 1,
                    "loss_rate": None
                }
            }
        },
    }
    s = scenario.Scenario(test_json)
    strat = strategy.Strategy(s.components, s.start_time, **{"interval": s.interval})
    # test vehicle battery in particular
    battery = strat.world_state.vehicles["test_vehicle"].battery

    # no loss rate -> no change
    strat.apply_battery_losses()
    assert battery.soc == 1

    # empty dict -> no change
    battery.loss_rate = {}
    strat.apply_battery_losses()
    assert battery.soc == 1

    # relative loss rate = 10 -> 10% of SoC per timestep lost
    battery.soc = 1
    battery.loss_rate = {"relative": 10}
    for i in range(10):
        strat.apply_battery_losses()
        assert battery.soc == pytest.approx(0.9**(i+1))

    # fixed relative loss rate = 10 -> flat 10% SoC per timestep lost
    battery.soc = 1
    battery.loss_rate = {"fixed_relative": 10}
    for i in range(10):
        strat.apply_battery_losses()
        assert battery.soc == pytest.approx(1 - (i+1)*0.1)

    # fixed absolute loss rate = 5 => flat 5 kWh per timestep lost
    battery.soc = 1
    battery.loss_rate = {"fixed_absolute": 5}
    for i in range(10):
        strat.apply_battery_losses()
        assert battery.soc == pytest.approx(1 - (i+1)*0.05)

    # combined loss rates
    battery.soc = 0.6
    battery.capacity = 30
    loss_rate = {
        "relative": 50,
        "fixed_relative": 5,
        "fixed_absolute": 3
    }
    battery.loss_rate = loss_rate
    strat.apply_battery_losses()
    # new soc: 0.6 - (50%*0.6) - (5%) - (3kWh/30kWh) = 0.15
    assert pytest.approx(battery.soc) == 0.15

    # no loss on empty battery
    battery.soc = 0
    strat.apply_battery_losses()
    assert battery.soc == 0

    # test stationary battery, only combined test (should behave identical)
    battery = strat.world_state.batteries["test_battery"]
    battery.loss_rate = loss_rate
    strat.apply_battery_losses()
    # new soc: 1.0 - (50%*1.0) - (5%) - (3kWh/100kWh) = 0.42
    assert pytest.approx(battery.soc) == 0.42
