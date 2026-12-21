# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Template:
```
## [0.0.0] - Name of Release - 20YY-MM-DD

### Added
- [(#)]()
### Changed
- [(#)]()
### Removed
- [(#)]()
```

## [Unreleased]

### Added
- new strategy oemof_solph: plans charging of the whole simulated period with a linear optimization (oemof.solph, solver set by `SOLVER`), depots only, one optimization per group of GCs coupled by vehicles, aborts if a vehicle would reach negative SoC
- oemof_solph: objective from mandatory `oemof_objective.json` (strategy option `oemof_objective` or `oemof_objective_path`): cost components selected and weighted per GC (`gc_overrides`), net (without VAT) and annualized
- oemof_solph: `electricity_costs_method` (`fixed_wo_plw`, `fixed_w_plw`, `variable_wo_plw`, `variable_w_plw`), energy prices from cost parameter file and price signals (in ct/kWh), price components of the price signals per GC from strategy option `oemof_price_components` (set by SimBA)
- oemof_solph: capacity charge (RLM only) on overall peak or on peak inside peak load windows (strategy option `time_windows`), fallback `PEAK_POWER_COST` on GCs without cost on the overall peak
- oemof_solph: power dependent capex of grid connection (`grid_connection`) and stationary storage sizing (`stationary_storage_sizing`) with rates from strategy option `oemof_objective_rates` (computed by SimBA)
- oemof_solph: `grid_feed_in_source` (`direct_pv_only`: only PV surplus is fed in, remuneration min(r, p(t)); `none`: no feed-in), PV curtailment in the plan
- oemof_solph: `stationary_storage_balanced`; sized storage always balanced, optimized capacity set on the battery and stored in `storage_capacities`
- oemof_solph: desired SoC penalty and auxiliary flow cost scaled per GC group to the annualized objective (`DESIRED_SOC_PENALTY_FACTOR`, `AUX_FLOW_COST_FACTOR`)
- oemof_solph: billing type (RLM/SLP) from estimated grid import (local generation not subtracted) with the 100,000 kWh rule of the cost calculation, warning if the planned grid import implies another billing type or (`*_wo_plw`) the utilization time is below 2500 h/a
- example `examples/configs/simulate_oemof.cfg` with `examples/data/oemof_objective.json`
- oemof_solph: plan applied as grid-side power instead of SoC (discharges first, charges capped to remaining GC power, storage charge cut first), warnings on SoC deviation from plan and capped charging
- oemof_solph: losses of stationary storage (`loss_rate`) in the plan, also for sized storage (`fixed_absolute` needs `min_capacity_kWh` > 0); SoC deviation warning compares after the losses of the time step
- oemof_solph: current CBC iteration count logged while solving, at most every `SOLVER_LOG_INTERVAL` seconds (default 30, 0: off)
- documentation of oemof_solph, its strategy options and the file format of `oemof_objective.json`
- `charging_curve_c_rate` / `discharge_curve_c_rate` for vehicle types and stationary batteries: charging power in C (kW per kWh of nominal capacity, grid side), scales with the capacity; `loading_curve.get_c_rate_points` reads both input forms, `LoadingCurve.scaled`
- `Battery` keeps its curves in C: setting `Battery.capacity` scales the (un)loading curves, read-only `Battery.loading_c_rate` / `Battery.unloading_c_rate`; `load` / `unload` do nothing at capacity 0
- `costs.get_fee_type` and `costs.find_pv_feed_in_charge`: one implementation of the 100,000 kWh rule and the PV feed-in tiers
- optional dependencies as extras in `setup.py` (`plot`, `oemof`, `all`), installation of optional packages and solver documented in README and getting started
### Changed
- **Breaking:** all energy price series (price signals, `price_list`) are in ct/kWh
- **Breaking:** balanced_market cost calculation no longer multiplies the price series by 100
- cost calculation warns if a price series looks like €/kWh (not all zero, all values below 1)
- distributed: sub-strategies only know the GCs of their station type (with their CS, batteries and PV); oemof_solph only as `strategy_deps` and only without opportunity stations; storage capacity optimized by a sub-strategy is taken over
- stationary batteries with capacity 0 in the scenario are skipped with a warning
- report: stationary batteries with capacity as simulated by the strategy (storage sizing): batteries sized to 0 kWh left out of timeseries and plots, battery cycles use the sized capacity
- vehicle types without discharge curve discharge with constant maximum charging power
- simulate.py: cost parameter file passed to the strategy (`cost_parameters_file`)
- report: SoC 0 of connected vehicles no longer replaced
- peak_load_window: events and GCs unknown to the strategy (e.g. as sub-strategy of distributed) are ignored
- absolute `charging_curve` / `discharge_curve` (kW) of vehicle types still supported: converted to C with the given capacity on input, so the power scales with later capacity changes
- absolute `charging_curve` / `discharge_curve` (kW) of stationary batteries deprecated: converted to C with the given capacity, with a warning (`FutureWarning`) showing the converted curve; stationary batteries without capacity only accept absolute curves (no warning)
- both forms of a curve given aborts
- `StationaryBattery.charging_curve` / `discharge_curve` follow capacity changes (same as `loading_curve` / `unloading_curve`)
- generators take the charging station power from the C-rate curve × capacity
- behaviour change: `generate_from_simbev` converts the vehicle type curves to C at the capacity of the vehicle type and writes them in kW scaled to the capacity taken from the SimBEV file names, so the charging power scales with that capacity (before: same kW); the capacity from the file names is now used regardless of `verbose` (only the warning needs it)

## [1.1.0] - Update - 2024-02-11

### Added
- grid connector component: grid operator and voltage level information
- photovoltaics component
- time window strategies: peak shaving and peak load window
- command line option `skip_flex_report`  to skip flex band generation in report
### Changed
- discharge limit moved from general scenario setup to vehicle types
- made battery calculation more robust for large capacities (no more endless loops)
- discoupled cost calculation from strategy (allow different pricing schemes)
- rework of greedy, balanced, balanced_market, distributed, flex_window and schedule strategies

## [1.0.2] - Unreleased - 2023-10-17

### Changed
- distributed strategy: charge vehicles with any strategy at depot and opportunity stations
- distributed strategy: battery behavior adapted
- new strategies: peak_load_window
- plotting time windows with shaded backgrounds

## [1.0.1] - Minor Fixes - 2023-08-04

### Changed
- fixed bug if scenario has no timesteps
- fixed bug regarding V2G discharge power computation in balanced_market
- give summary of adjusted event times instead of warning for every affected event
- flake8 compatibility

## [1.0.0] - Initial Release SpiceEV - 2023-05-24

### Added
- first release! 🎉
