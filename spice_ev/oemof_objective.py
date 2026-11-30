from copy import deepcopy
import json
import logging
from pathlib import Path
import warnings

from spice_ev import costs, util

ELECTRICITY_COSTS_METHODS = ["fixed_wo_plw", "fixed_w_plw", "variable_wo_plw", "variable_w_plw"]
# values of grid_feed_in_source, each a fixed bus layout in oemof_solph
GRID_FEED_IN_SOURCES = ["direct_pv_only", "none"]

# entries of oemof_objective.json and their required fields ("info" is always optional)
ENTRIES = {
    "electricity_costs_method": ["value"],
    "energy_charges": ["weight"],
    "capacity_charge": ["weight"],
    "grid_connection": ["weight"],
    "grid_feed_in_source": ["value"],
    "stationary_storage_sizing": ["weight", "min_capacity_kWh", "max_capacity_kWh"],
    "stationary_storage_balanced": ["value"],
}
# units of capex rates from strategy option oemof_objective_rates (computed by SimBA)
CAPEX_UNITS = {"grid_connection": "€/kW·a", "stationary_storage_sizing": "€/kWh·a"}
# optional entries and their defaults (capex entries need rates from strategy option
# oemof_objective_rates, default: off)
OPTIONAL_ENTRIES = {
    "grid_connection": {"weight": 0},
    "grid_feed_in_source": {"value": "direct_pv_only"},
    "stationary_storage_sizing": {"weight": 0, "min_capacity_kWh": 0, "max_capacity_kWh": None},
}
# components a price series may contain (besides virtual costs), see strategy option
# oemof_price_components
PRICE_COMPONENTS = ["procurement", "commodity"]


def get_gc_rates(price_sheet, gc_id, grid_operator, voltage_level, energy_supply_pa, weights,
                 pv_nominal_power=0):
    """ Get billing type and net cost rates of a grid connector from the cost parameter file.

    RLM always uses the rates for high utilization time (>= 2500 h/a).

    :param price_sheet: content of cost parameter file (all grid operators)
    :type price_sheet: dict
    :param gc_id: grid connector ID (for messages)
    :type gc_id: str
    :param grid_operator: grid operator of grid connector (None: default_grid_operator)
    :type grid_operator: str
    :param voltage_level: voltage level of grid connector (None: MV)
    :type voltage_level: str
    :param energy_supply_pa: estimated energy supply from the grid per year in kWh
    :type energy_supply_pa: float
    :param weights: weight of energy_charges and capacity_charge (missing or 0: rate not
        needed, set to 0)
    :type weights: dict
    :param pv_nominal_power: nominal PV power at the grid connector in kWp (0: no PV feed-in)
    :type pv_nominal_power: float
    :raises Exception: if a needed rate is missing in the cost parameter file
    :return: grid_operator, voltage_level, fee_type (RLM/SLP), energy_price (total),
        procurement_price, commodity_price and PV feed_in_remuneration in €/kWh, capacity_charge
        in €/kW·a (unweighted)
    :rtype: dict
    """
    if grid_operator is None:
        grid_operator = "default_grid_operator"
    if voltage_level is None:
        warnings.warn(f"oemof_objective: GC {gc_id} has no voltage level, using MV")
        voltage_level = "MV"
    rates = {"grid_operator": grid_operator, "voltage_level": voltage_level,
             "fee_type": None, "energy_price": 0, "procurement_price": 0, "commodity_price": 0,
             "feed_in_remuneration": 0, "capacity_charge": 0}
    # billing type from annual energy, utilization time always >= 2500 h/a
    fee_type = "SLP" if energy_supply_pa <= costs.MAX_ENERGY_SUPPLY_PER_YEAR_SLP else "RLM"
    rates["fee_type"] = fee_type
    # needed rates (capacity charge: RLM only, SLP basic charge does not depend on the peak)
    active = {entry for entry, weight in weights.items() if weight > 0}
    if fee_type == "SLP":
        active.discard("capacity_charge")
    operator_sheet = price_sheet.get(grid_operator)
    if operator_sheet is None:
        if active:
            raise Exception(f"oemof_objective: GC {gc_id}: grid operator {grid_operator} "
                            f"missing in cost parameter file")
        return rates

    if active & {"energy_charges", "capacity_charge"}:
        try:
            commodity_charge, capacity_charge, _ = costs.find_prices(
                operator_sheet, fee_type, voltage_level,
                costs.UTILIZATION_TIME_PER_YEAR_EC, energy_supply_pa)
            # net energy price in ct/kWh: no VAT
            levies = operator_sheet["levies"]
            procurement_charge = operator_sheet["power_procurement"]["charge"]
            energy_price = (
                procurement_charge
                + commodity_charge
                + levies["EEG_levy"] + levies["chp_levy"] + levies["individual_charge_levy"]
                + levies["offshore_levy"] + levies["interruptible_loads_levy"]
                + operator_sheet["concession_fee"]["charge"]
                + operator_sheet["taxes"]["tax_on_electricity"])
        except KeyError as e:
            raise Exception(
                f"oemof_objective: GC {gc_id}: energy and capacity charges for {fee_type}, "
                f"grid operator {grid_operator}, voltage level {voltage_level}: entry {e} "
                f"missing in cost parameter file") from e
        if "energy_charges" in active:
            # ct -> €
            rates["energy_price"] = energy_price / 100
            rates["procurement_price"] = procurement_charge / 100
            rates["commodity_price"] = commodity_charge / 100
        if "capacity_charge" in active:
            rates["capacity_charge"] = capacity_charge
    if "energy_charges" in active and pv_nominal_power > 0:
        # PV tier by nominal power, net (ct -> €)
        try:
            rates["feed_in_remuneration"] = costs.find_pv_feed_in_charge(
                operator_sheet, pv_nominal_power) / 100
        except KeyError as e:
            raise Exception(
                f"oemof_objective: GC {gc_id}: PV feed-in remuneration, grid operator "
                f"{grid_operator}: entry {e} missing in cost parameter file") from e
    return rates


def get_price_components(option, gc_ids):
    """ Check strategy option oemof_price_components, get price components per grid connector.

    :param option: strategy option oemof_price_components, set by SimBA (None: not given)
    :type option: dict
    :param gc_ids: IDs of grid connectors in scenario
    :type gc_ids: iterable
    :raises ValueError: if the option is invalid
    :return: components contained in the price series per GC ID (None: no price series)
    :rtype: dict
    """
    if option is None:
        # direct SpiceEV call: price series is procurement only
        return {gc_id: ["procurement"] for gc_id in gc_ids}
    if not isinstance(option, dict):
        raise ValueError("oemof_price_components must be an object {GC ID: list or null}")
    for gc_id, components in option.items():
        if components is not None and not (
                isinstance(components, list) and set(components) <= set(PRICE_COMPONENTS)):
            raise ValueError(f"oemof_price_components: GC {gc_id}: invalid value {components}, "
                             f"must be null or a list of {PRICE_COMPONENTS}")
    # GCs not in option: as in direct SpiceEV call
    return {gc_id: option.get(gc_id, ["procurement"]) for gc_id in gc_ids}


def get_energy_price(rates, price_series, components):
    """ Get net energy price per time step for electricity_costs_method variable_*.

    Price components missing in the price series are taken from the cost parameter file.

    :param rates: rates of the grid connector (see get_gc_rates)
    :type rates: dict
    :param price_series: price per time step from grid operator signals in €/kWh (None: none)
    :type price_series: list or pandas.Series
    :param components: price components contained in the series (None: no price series)
    :type components: list
    :return: energy price in €/kWh (per time step, or fixed without price series), description
    :rtype: tuple
    """
    if price_series is None or components is None:
        return rates["energy_price"], "no price series, fixed rates"
    # series replaces the fixed rates of the components it contains
    fixed_rest = rates["energy_price"] - sum(rates[f"{c}_price"] for c in components)
    missing = [c for c in PRICE_COMPONENTS if c not in components]
    info = (f"price series with {', '.join(components) or 'virtual costs only'}, "
            f"fixed {', '.join(missing + ['levies and taxes'])}")
    return [p + fixed_rest for p in price_series], info


def get_window_steps(time_windows, gc_id, grid_operator, voltage_level, times):
    """ Mark time steps inside the peak load windows of a grid connector.

    :param time_windows: parsed time windows (grid operator -> season -> start, end, windows)
    :type time_windows: dict
    :param gc_id: grid connector ID (for messages)
    :type gc_id: str
    :param grid_operator: grid operator of grid connector
    :type grid_operator: str
    :param voltage_level: voltage level of grid connector
    :type voltage_level: str
    :param times: start time of each time step
    :type times: iterable
    :raises Exception: if grid operator or voltage level is missing in the time windows
    :return: True for time steps inside the peak load windows
    :rtype: list
    """
    operator_windows = time_windows.get(grid_operator)
    if operator_windows is None:
        raise Exception(f"oemof_objective: GC {gc_id}: grid operator {grid_operator} missing in "
                        f"time windows file (needed for peak load windows)")
    # seasons may have no windows, but the voltage level must appear in at least one season
    if not any(voltage_level in season.get("windows", dict())
               for season in operator_windows.values()):
        raise Exception(f"oemof_objective: GC {gc_id}: voltage level {voltage_level} missing for "
                        f"grid operator {grid_operator} in time windows file (needed for peak "
                        f"load windows)")
    return [util.datetime_within_time_window(t, operator_windows, voltage_level) for t in times]


def get_objective_rates(objective_rates, gc_settings):
    """ Check strategy option oemof_objective_rates, get capex rates of active components per GC.

    :param objective_rates: strategy option oemof_objective_rates (None: not given)
    :type objective_rates: dict
    :param gc_settings: effective objective settings per grid connector ID
    :type gc_settings: dict
    :raises ValueError: if the option or a rate is invalid
    :raises Exception: if a rate is missing for a component with weight > 0
    :return: unweighted rate per GC and capex entry (inactive component: 0)
    :rtype: dict
    """
    objective_rates = dict() if objective_rates is None else objective_rates
    if not isinstance(objective_rates, dict):
        raise ValueError("oemof_objective_rates must be an object {GC ID: {entry: rate}}")
    # light check of the option: values >= 0, unknown GC IDs and entries warn
    for gc_id, gc_rates in objective_rates.items():
        if not isinstance(gc_rates, dict):
            raise ValueError(f"oemof_objective_rates: GC {gc_id} must be an object")
        for entry, rate in gc_rates.items():
            if entry not in CAPEX_UNITS:
                warnings.warn(f"oemof_objective_rates: GC {gc_id}: unknown entry {entry} ignored")
            elif not (isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate >= 0):
                raise ValueError(
                    f"oemof_objective_rates: GC {gc_id}: invalid value {rate} for {entry}")
    unknown = [gc_id for gc_id in objective_rates if gc_id not in gc_settings]
    if unknown:
        warnings.warn(f"oemof_objective_rates: GC(s) {unknown} not in scenario")

    rates = dict()
    for gc_id, settings in gc_settings.items():
        gc_rates = objective_rates.get(gc_id, dict())
        rates[gc_id] = dict()
        info = []
        for entry, unit in CAPEX_UNITS.items():
            weight = settings[entry]["weight"]
            rate = gc_rates.get(entry)
            info.append(f"{entry} {'not given' if rate is None else f'{rate:.2f} {unit}'} "
                        f"(weight {weight})")
            if weight == 0:
                # inactive: rate ignored
                rates[gc_id][entry] = 0
                continue
            if rate is None:
                raise Exception(
                    f"oemof_objective: GC {gc_id}: {entry} has weight {weight}, but strategy "
                    f"option oemof_objective_rates has no rate for this GC. Called from SimBA: "
                    f"rate not computable from cost_params.json (see SimBA log). Direct SpiceEV "
                    f"call: set oemof_objective_rates or set the weight to 0")
            rates[gc_id][entry] = rate
        logging.info(f"oemof_objective_rates: GC {gc_id}: {', '.join(info)}")
    return rates


def read_objective(path, gc_ids):
    """ Read and validate oemof objective file, get effective settings per grid connector.

    :param path: path to oemof_objective.json
    :type path: str or Path
    :param gc_ids: IDs of grid connectors in scenario
    :type gc_ids: iterable
    :raises Exception: if file is missing or entries are missing
    :raises ValueError: if a value is invalid
    :return: effective settings per grid connector ID
    :rtype: dict
    """
    if path is None or not Path(path).is_file():
        raise Exception(
            f"oemof_solph needs an objective file (strategy option oemof_objective), "
            f"not found: {path}")
    with open(path) as f:
        objective = json.load(f)

    # all entries except gc_overrides and optional entries are required
    missing = []
    for entry, fields in ENTRIES.items():
        if entry in OPTIONAL_ENTRIES:
            continue
        if entry not in objective:
            missing.append(entry)
            continue
        if not isinstance(objective[entry], dict):
            raise ValueError(f"oemof_objective {path}: {entry} must be an object")
        missing += [f"{entry}.{field}" for field in fields if field not in objective[entry]]
    if missing:
        raise Exception(
            f"oemof_objective {path}: missing entries {', '.join(missing)}")

    def check_entries(entries, location):
        # warn about unknown entries, abort on invalid values; returns known entries
        known = dict()
        for entry, fields in entries.items():
            if entry not in ENTRIES:
                warnings.warn(f"oemof_objective {location}: unknown entry {entry} ignored")
                continue
            if not isinstance(fields, dict):
                raise ValueError(f"oemof_objective {location}: {entry} must be an object")
            known[entry] = dict()
            for field, value in fields.items():
                name = f"{entry}.{field}"
                if field == "info":
                    continue
                if field not in ENTRIES[entry]:
                    warnings.warn(f"oemof_objective {location}: unknown entry {name} ignored")
                    continue
                is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
                if field == "value" and entry == "electricity_costs_method":
                    valid = value in ELECTRICITY_COSTS_METHODS
                elif field == "value" and entry == "grid_feed_in_source":
                    valid = value in GRID_FEED_IN_SOURCES
                elif field == "value":
                    valid = isinstance(value, bool)
                elif field == "max_capacity_kWh":
                    valid = value is None or (is_number and value >= 0)
                else:
                    # weight, min_capacity_kWh
                    valid = is_number and value >= 0
                if not valid:
                    raise ValueError(
                        f"oemof_objective {location}: invalid value {value} for {name}")
                known[entry][field] = value
        return known

    settings = check_entries(
        {k: v for k, v in objective.items() if k != "gc_overrides"}, "top level")
    # missing optional entries or fields: defaults (also base for gc_overrides)
    for entry, defaults in OPTIONAL_ENTRIES.items():
        settings[entry] = dict(defaults, **settings.get(entry, dict()))
    overrides = []
    for i, rule in enumerate(objective.get("gc_overrides", [])):
        location = f"gc_overrides[{i}]"
        if not isinstance(rule, dict) or not isinstance(rule.get("gcs"), list):
            raise ValueError(f"oemof_objective {location}: gcs must be a list of GC IDs")
        overrides.append((rule["gcs"], check_entries(
            {k: v for k, v in rule.items() if k != "gcs"}, location)))

    # effective settings per GC: global entries, then overrides in order (later rule wins)
    gc_settings = {gc_id: deepcopy(settings) for gc_id in gc_ids}
    for gcs, entries in overrides:
        unknown = [gc_id for gc_id in gcs if gc_id not in gc_settings]
        if unknown:
            warnings.warn(f"oemof_objective gc_overrides: GC(s) {unknown} not in scenario")
        for gc_id in gcs:
            for entry, fields in entries.items():
                gc_settings.get(gc_id, dict()).get(entry, dict()).update(fields)
    for gc_id, gc_setting in gc_settings.items():
        sizing = gc_setting["stationary_storage_sizing"]
        if sizing["max_capacity_kWh"] is not None and (
                sizing["min_capacity_kWh"] > sizing["max_capacity_kWh"]):
            raise ValueError(f"oemof_objective: GC {gc_id}: stationary_storage_sizing "
                             f"min_capacity_kWh above max_capacity_kWh")
        logging.info(f"oemof_objective: GC {gc_id} settings {gc_setting}")
    return gc_settings
