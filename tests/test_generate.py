from argparse import Namespace
import json
from pathlib import Path
import pytest
import subprocess
import warnings

from generate import generate
from spice_ev import scenario
from spice_ev.generate import generate_schedule

TEST_REPO_PATH = Path(__file__).parent

ARG_VALUES1 = {
    "vehicles": [[1, "golf"], [1, "sprinter"]],
    "days": 2,
    "interval": 15,
    "gc_power": 100,
    "min_soc": 0.8,
    "min_soc_threshold": 0.05,
    "battery": [[350, 0.5]],
    "start_time": '2023-01-01T00:15:00+00:00',
    "no_drive_days": [6],
    "vehicle_types": str(TEST_REPO_PATH / "test_data/input_test_generate/vehicle_types.json"),
    "cs_power_min": 0,
    "export_vehicle_id_csv": None,
    "seed": None,
    "verbose": 0,
    "grid_operator": None,
    "voltage_level": "MV",
    # generate_schedule
    "core_standing_time": None,
    "visual": False,
}


class TestCaseBase:

    def assertIsFile(self, path):
        assert path.exists()
        assert path.is_file()


class TestGenerate(TestCaseBase):

    def test_generate_from_statistics(self, tmp_path):
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({"mode": "statistics", "output": tmp_path / "generate.json"})
        generate(Namespace(**current_arg_values))
        self.assertIsFile(tmp_path / "generate.json")
        # try to create scenario from generated file
        with open(tmp_path / "generate.json") as f:
            j = json.load(f)
            scenario.Scenario(j)

    def test_generate_from_statistics_external_files(self, tmp_path):
        output_file = tmp_path / "generate.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "statistics",
            "output": output_file,
            "include_fixed_load_csv": str(
                TEST_REPO_PATH / "test_data/input_test_generate/example_load.csv"),
            "include_fixed_load_csv_option": [("column", "value"), ("factor", 0.0001)],
            "include_local_generation_csv": str(
                TEST_REPO_PATH / "test_data/input_test_generate/example_pv.csv"),
            "include_local_generation_csv_option": [
                ("column", "pv (kW)"), ("step_duration_s", 60)],
            "include_price_csv": str(
                TEST_REPO_PATH / "test_data/input_test_generate/example_load.csv"),
            "include_price_csv_option": [("column", "value")],
        })
        generate(Namespace(**current_arg_values))
        self.assertIsFile(tmp_path / "generate.json")
        # try to create scenario from generated file
        with open(output_file) as f:
            j = json.load(f)
            s = scenario.Scenario(j)
            s.n_intervals = 5
            s.run("greedy", {})
            assert sum(s.localGenerationPower["GC1"]) != 0
            assert pytest.approx(sum(s.fixedLoads["GC1"][-1].values()), 2) == -31.88
            assert s.prices["GC1"][-2] == 11.319
            assert pytest.approx(s.prices["GC1"][-1]) == 11.585

    def test_generate_from_csv_1_soc(self, tmp_path):
        input_csv = "test_data/input_test_generate/generate_from_csv_template1.csv"
        output_file = tmp_path / "generate_from_csv.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "csv",
            "input_file": TEST_REPO_PATH / input_csv,
            "output": output_file,
        })
        generate(Namespace(**current_arg_values))
        self.assertIsFile(output_file)
        # try to create scenario from generated file
        with open(output_file) as f:
            j = json.load(f)
            scenario.Scenario(j)

    def test_generate_from_csv_2_delta_soc(self, tmp_path):
        input_csv = "test_data/input_test_generate/generate_from_csv_template2.csv"
        output_file = tmp_path / "generate_from_csv.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "csv",
            "input_file": TEST_REPO_PATH / input_csv,
            "output": output_file,
        })
        generate(Namespace(**current_arg_values))
        self.assertIsFile(output_file)

    def test_generate_from_csv_3_distance(self, tmp_path):
        input_csv = "test_data/input_test_generate/generate_from_csv_template3.csv"
        output_file = tmp_path / "generate_from_csv.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "csv",
            "input_file": TEST_REPO_PATH / input_csv,
            "output": output_file,
        })
        generate(Namespace(**current_arg_values))
        self.assertIsFile(output_file)

    def test_generate_from_csv_4_vehicle_id(self, tmp_path):
        input_csv = "test_data/input_test_generate/generate_from_csv_template4.csv"
        output_file = tmp_path / "generate_from_csv.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "csv",
            "input_file": TEST_REPO_PATH / input_csv,
            "output": output_file,
        })
        generate(Namespace(**current_arg_values))
        self.assertIsFile(output_file)

    def test_generate_from_csv_5_min_standing_time(self, tmp_path):
        input_csv = "test_data/input_test_generate/generate_from_csv_template4.csv"
        output_file = tmp_path / "generate_from_csv.json"
        vehicle_id_file = tmp_path / "vehicle_id.csv"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "csv",
            "input_file": TEST_REPO_PATH / input_csv,
            "output": tmp_path / "generate_from_csv.json",
            "export_vehicle_id_csv": vehicle_id_file,
        })
        generate(Namespace(**current_arg_values))
        self.assertIsFile(output_file)
        self.assertIsFile(vehicle_id_file)

    def test_generate_from_simbev(self, tmp_path):
        simbev_dir = TEST_REPO_PATH / "../examples/example_simbev_run"
        output_file = tmp_path / "generate_from_simbev.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "simbev",
            "simbev": simbev_dir,
            "output": str(output_file),
            "region": None,
            "vehicle_types": None,
            "ignore_simbev_soc": False,
        })
        generate(Namespace(**current_arg_values))
        self.assertIsFile(output_file)
        # try to create scenario from generated file
        with open(output_file) as f:
            j = json.load(f)
            scenario.Scenario(j)

    def test_generate_from_simbev_ignore_soc(self, tmp_path):
        simbev_dir = TEST_REPO_PATH / "../examples/example_simbev_run"
        output_file = tmp_path / "generate_from_simbev.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "simbev",
            "simbev": simbev_dir,
            "output": str(output_file),
            "region": "region_1",
            "vehicle_types": None,
            "ignore_simbev_soc": True,
        })
        generate(Namespace(**current_arg_values))
        self.assertIsFile(output_file)

    @pytest.mark.parametrize("mode", ["csv", "statistics"])
    def test_cs_power_from_c_rate(self, tmp_path, mode):
        # golf: 50 kWh, 0.44 C (22 kW); sprinter: 76 kWh, 0.25 C (19 kW); AB-OPP: 50 kWh, 2 C
        with open(ARG_VALUES1["vehicle_types"]) as f:
            vehicle_types = json.load(f)
        for name, c_rate in [("golf", 0.44), ("sprinter", 0.25), ("AB-OPP", 2)]:
            del vehicle_types[name]["charging_curve"]
            vehicle_types[name]["charging_curve_c_rate"] = [[0, c_rate], [1, c_rate]]
        vehicle_types_file = tmp_path / "vehicle_types.json"
        vehicle_types_file.write_text(json.dumps(vehicle_types))
        output_file = tmp_path / "generate.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": mode,
            "input_file": TEST_REPO_PATH / "test_data/input_test_generate/"
                                           "generate_from_csv_template1.csv",
            "output": output_file,
            "vehicle_types": str(vehicle_types_file),
        })
        generate(Namespace(**current_arg_values))
        j = json.loads(output_file.read_text())
        powers = {round(cs["max_power"], 6) for cs in j["components"]["charging_stations"].values()}
        # statistics: golf and sprinter, csv: AB-OPP
        assert powers == ({22, 19} if mode == "statistics" else {100})
        scenario.Scenario(j)

    def test_generate_from_simbev_c_rate(self, tmp_path):
        # vehicle types with other capacity than SimBEV files (bev_mini: 60 kWh)
        with open(TEST_REPO_PATH / "../examples/data/vehicle_types_simbev.json") as f:
            vehicle_types = json.load(f)
        # absolute curve at 30 kWh: 1 C, power scales with file capacity
        vehicle_types["bev_mini"]["capacity"] = 30
        vehicle_types["bev_mini"]["charging_curve"] = [[0, 30], [1, 30]]
        vehicle_types_file = tmp_path / "vehicle_types.json"
        vehicle_types_file.write_text(json.dumps(vehicle_types))
        output_file = tmp_path / "generate_from_simbev.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "mode": "simbev",
            "simbev": TEST_REPO_PATH / "../examples/example_simbev_run",
            "output": str(output_file),
            "region": None,
            "vehicle_types": str(vehicle_types_file),
            "ignore_simbev_soc": False,
            # capacity from file also without verbose
            "verbose": 0,
        })
        with warnings.catch_warnings():
            warnings.simplefilter("error", FutureWarning)
            generate(Namespace(**current_arg_values))
        j = json.loads(output_file.read_text())
        vt = j["components"]["vehicle_types"]["bev_mini"]
        assert vt["capacity"] == 60
        # written in kW, scaled to the file capacity (1 C at 60 kWh)
        assert "charging_curve_c_rate" not in vt
        assert vt["charging_curve"] == [[0, 60], [1, 60]]
        s = scenario.Scenario(j)
        assert s.components.vehicle_types["bev_mini"].charging_curve.max_power == 60

    @pytest.mark.parametrize("mode", ["statistics", "csv", "simbev"])
    def test_generate_random_prices_in_ct(self, tmp_path, mode):
        # random price signals: about 15 ct/kWh during the day, about 5 ct/kWh at night
        output_file = tmp_path / "generate.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({"mode": mode, "output": output_file, "seed": 1, "days": 30})
        if mode == "csv":
            current_arg_values["input_file"] = (
                TEST_REPO_PATH / "test_data/input_test_generate/generate_from_csv_template1.csv")
        elif mode == "simbev":
            current_arg_values.update({
                "simbev": TEST_REPO_PATH / "../examples/example_simbev_run",
                "region": None,
                "vehicle_types": None,
                "ignore_simbev_soc": False,
            })
        generate(Namespace(**current_arg_values))
        with open(output_file) as f:
            signals = json.load(f)["events"]["grid_operator_signals"]
        day, night = [], []
        for signal in signals:
            if "cost" not in signal:
                continue
            # day signals start after 06:00 and before the earliest evening switch (16:00)
            time = signal["start_time"][11:16]
            (day if "06:00" < time < "16:00" else night).append(signal["cost"]["value"])
        assert day and night
        assert 10 < sum(day) / len(day) < 20
        assert 2 < sum(night) / len(night) < 8

    def test_generate_update_namespace(self, tmp_path):
        # tests various more obscure options not covered by other tests
        with pytest.raises(SystemExit):
            # required options missing
            generate(Namespace())

        args = ARG_VALUES1.copy()
        args.update({
            # ignore output
            "output": str(tmp_path / "out.json"),
            # no vehicle_types given
            "vehicle_types": None,
            # no voltage_level given
            "voltage_level": None,
            # pv_power given
            "pv_power": 100,
            # unlimited battery
            "battery": [(-1, 1)],
            # CSV file does not exist
            "include_ext_load_csv": "DOES NOT EXIST",
            # wrong column
            "include_price_csv": str(TEST_REPO_PATH / "../examples/data/price_sheet.json"),
            "include_price_csv_option": [("column", "DOES NOT EXIST")],
            # CSV options without file
            "include_feed_in_csv_option": [("grid_connector_id", "GC")],
        })
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            generate(Namespace(**args))

    def test_generate_with_batteries(self, tmp_path):
        # generate from command line with batteries (should cast to float)
        # battery with capacity and c-rate
        assert subprocess.call([
            "python", TEST_REPO_PATH.parent / "generate.py",
            "statistics", "--output", tmp_path / "scenario.json",
            "--battery", "100", "1"
        ]) == 0
        # battery with variable capacity and fixed power
        assert subprocess.call([
            "python", TEST_REPO_PATH.parent / "generate.py",
            "statistics", "--output", tmp_path / "scenario.json",
            "--battery", "-1", "100"
        ]) == 0


class TestGenerateSchedule(TestCaseBase):
    def test_generate_flex_collective(self):
        inp_file = TEST_REPO_PATH / "test_data/input_test_generate/generate_schedule_2vehicles.json"
        with inp_file.open('r') as f:
            scenario_json = json.load(f)
            s = scenario.Scenario(scenario_json, TEST_REPO_PATH)
        flex = generate_schedule.generate_flex_band(s, "GC1")

        assert not any(flex["min"] + flex["base"])  # all 0
        assert flex["max"] == ([44]*32 + [22]*4 + [0]*22 + [22]*8 + [44]*62 +
                               [22]*2 + [0]*23 + [22]*6 + [44]*33)
        energy_needed = [0, 250, 250]
        timesteps = [(0, 35), (58, 129), (153, 191)]
        vehicles = [1, 1, 2]
        for i, interval in enumerate(flex["intervals"]):
            assert interval["needed"] == energy_needed[i]
            assert (interval["time"][0], interval["time"][-1]) == timesteps[i]
            assert interval["num_vehicles_present"] == vehicles[i]

    def test_generate_collective(self, tmp_path):
        # copy scenario to tmp
        input_json = "generate_schedule_2vehicles.json"
        src = TEST_REPO_PATH / "test_data/input_test_generate" / input_json
        dst = tmp_path / input_json
        dst.write_text(src.read_text())
        schedule_file = tmp_path / "schedule.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "input": TEST_REPO_PATH / "test_data/input_test_generate/grid_situation_2vehicles.csv",
            "scenario": str(dst),
            "output": str(schedule_file),
            "individual": False,
        })
        generate_schedule.generate_schedule(Namespace(**current_arg_values))
        with dst.open('r') as f:
            j = json.load(f)
            assert j["events"]["schedule_from_csv"]["csv_file"] == "schedule.json"

        with schedule_file.open('r') as f:
            # skip header
            next(f)
            schedule = [float(row.split(',')[1]) for row in f]

        assert len(schedule) == 192
        assert sum(schedule[:58]) == 0
        assert pytest.approx(sum(schedule[59:129]), 0.1) == 1000
        assert sum(schedule[130:153]) == 0
        assert pytest.approx(sum(schedule[154:]), 0.1) == 1000

    def test_generate_flex_individual(self):
        inp_file = TEST_REPO_PATH / "test_data/input_test_generate/generate_schedule_2vehicles.json"
        with inp_file.open('r') as f:
            scenario_json = json.load(f)
            s = scenario.Scenario(scenario_json, TEST_REPO_PATH)
        flex = generate_schedule.generate_individual_flex_band(s, "GC1")

        assert flex["min"] == [-50]*192
        assert flex["base"] == [0]*192
        assert flex["max"] == [50]*192
        assert len(flex["vehicles"]) == 192
        assert sum(map(bool, flex["vehicles"])) == 5  # start + 4 arrival events

        # check first and last vehicle event
        v1 = flex["vehicles"][0]
        assert len(v1) == 2  # 2 vehicles
        assert v1[0]["idx_end"] == 36
        assert v1[0]["energy"] == 0
        assert v1[1]["idx_end"] == 32
        assert v1[1]["energy"] == 0

        v2 = flex["vehicles"][159][0]
        assert v2["idx_end"] == 191
        assert v2["energy"] == 125

    def test_generate_individual(self, tmp_path):
        # copy scenario to tmp
        input_json = "generate_schedule_2vehicles.json"
        src = TEST_REPO_PATH / "test_data/input_test_generate" / input_json
        dst = tmp_path / input_json
        dst.write_text(src.read_text())
        schedule_file = tmp_path / "schedule.json"
        current_arg_values = ARG_VALUES1.copy()
        current_arg_values.update({
            "input": TEST_REPO_PATH / "test_data/input_test_generate/grid_situation_2vehicles.csv",
            "scenario": dst,
            "output": str(schedule_file),
            "individual": True,
        })
        generate_schedule.generate_schedule(Namespace(**current_arg_values))
        with dst.open('r') as f:
            j = json.load(f)
            assert j["events"]["schedule_from_csv"]["csv_file"] == "schedule.json"

        with schedule_file.open('r') as f:
            # skip header
            next(f)
            schedules = [list(map(float, row.split(',')[1:])) for row in f]
        for row in schedules:
            # each timestep schedule must be sum of vehicle schedules
            assert pytest.approx(row[0], 0.01) == sum(row[-2:])

        # transpose schedule
        schedules = list(zip(*schedules))
        assert sum(schedules[0][:58]) == 0
        assert pytest.approx(sum(schedules[0][58:130]), .1) == 1000
        assert sum(schedules[0][130:153]) == 0
        assert pytest.approx(sum(schedules[0][153:191]), .1) == 1000

    def test_generate_complex_schedule(self, tmp_path):
        # slightly more complex scenario with fixed load and local generation
        # copy scenario and needed files to tmp
        path = TEST_REPO_PATH / "test_data/input_test_generate"
        for filename in ["scenario_C.json", "example_load.csv", "example_pv.csv"]:
            (tmp_path / filename).write_text((path / filename).read_text())
        schedule_file = tmp_path / "schedule.json"
        current_arg_values = {
            "input": path / "example_grid_situation.csv",
            "scenario": tmp_path / "scenario_C.json",
            "output": schedule_file,
            "visual": False,
            "core_standing_time": {"times": [{"start": [22, 0], "end": [5, 0]}], "full_days": [7]},
            "individual": False,
        }
        generate_schedule.generate_schedule(Namespace(**current_arg_values))
        self.assertIsFile(schedule_file)
