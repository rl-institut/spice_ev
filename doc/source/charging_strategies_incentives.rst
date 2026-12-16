.. _charging_strategies:

~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Charging strategies and cost calculation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Charging strategies
===================

The core of SpiceEV are the different charging strategies. They decide how to react to events, when to charge the
vehicles and by how much. To see how to set strategy options, refer to
:ref:`Command line options <command_line_options>`. The following table indicates whether a charging strategy considers
stationary batteries, V2G or local generation.

+--------------------------+-----------------------------+-------------------------------+-------------------------------+
|**Charging strategy**     | **Stationary batteries**    | **V2G**                       |  **Local generation**         |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| Greedy                   | x                           | x                             |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| Balanced                 | x                           | x                             |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| Balanced market          | x                           | x                             |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| Schedule                 | x                           | x                             |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| Peak shaving             | x                           |                               |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| Peak load window         | x                           |                               |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| Flex window              | x                           | x                             |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| oemof_solph              | x                           | x                             |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+
| Distributed              | x                           | x                             |  x                            |
+--------------------------+-----------------------------+-------------------------------+-------------------------------+

Greedy
------
As soon as a vehicle is connected, it is charged at the maximum possible power until the desired state of charge (SOC) is reached.
Depending on the grid connector (GC), the power must be throttled in order to not exceed its maximum power. A vehicle
may be charged above the desired SOC if there is energy surplus from local generation or the energy price falls below the set price threshold.

Balanced
--------
Each vehicle is charged with the minimal possible power over its standing time to reach the desired SOC. A vehicle
may be charged above the desired SOC if there is energy surplus from local generation or the energy price falls below the set price threshold.
A prerequisite for this strategy is an estimate of the standing time. In the simulation model, a perfect foresight is used for
this purpose. By defining a time horizon, it is possible to specify how far in the future departure times are known.

Balanced market
---------------
Similar to the previous strategy, the charging of the vehicles depends on a given external price time series. A vehicle
is charged such that is uses the entire duration of all periods with the lowest price to reach the desired SOC, whereby
the minimum possible charging power of each vehicle type is also taken into account. In case that time is not sufficient
the periods of the next higher price are used for charging, too.

Schedule
--------
The distribution network operator sends an individual "charging schedule" to the connection users which contains the
time and amount of the total power to be called up for the grid connection. The charging schedule is based on the
flexibility potential of the connection users (total demand for electrical energy, maximum total power of the location
and the core standing time of the vehicle fleet (only for "collective") as well as the expected grid situation.
The core standing time is a fixed period of time during which all vehicles are guaranteed to be available.
Two different sub-strategies can be used:

- Collective: All vehicles are controlled as a unit.
- Individual: All vehicles are controlled individually.

Peak shaving
----------------
Peak shaving aims to flatten power peaks by drawing power in times of low load and supporting grid connectors (e.g. with a stationary battery) in times of high load.
Vehicles charge in order of standing time (short standing events get priority) and try to avoid charging in times of high load.
In case the highest current load must be exceeded, the needed energy is balanced such that a flat load curve is achieved over the standing time.
Stationary batteries will charge in times of low load and discharge in times of high load. This is achieved using a rolling horizon and simulating the battery use during the horizon in each timestep within the simulation.
The desired result is a flat load curve without peaks. Works best with `perfect_foresight` (enabled by default) and a sufficient `HORIZON` (24 h by default).

Peak load window
----------------
Given time windows of high load, this strategy tries to charge outside of these windows. The example time windows are
given in the JSON `examples/data/time_windows.json`. In a first step the peak power inside these time windows is calculated.
Usually this peak power is set by a fixed load at the grid connector (e.g. a load from the building). If there are no
fixed loads, the peak power is set to zero.
The strategy tries to draw power outside the windows, using a balanced approach.
Inside time windows, consumers like electric vehicles or stationary batteries can draw power up to the peak power.
If this energy is not sufficient, a peak shaving algorithm tries to keep the peak power as low as possible.

Flex Window
-----------
This strategy uses time windows during which charging is encouraged and those where it is discouraged. The time windows
are determined by the grid operator (similar to `schedule` strategy). During time windows where charging is encouraged
the vehicles are charged with one of the following sub-strategies:

- Greedy: The vehicles that are below their desired SOC are charged one after the other, the rest is ordered by time of
  departure. Vehicles with earlier departures are charged first.
- Needy: The vehicles with little energy missing to reach their desired SOC are charged first. The vehicles are charged
  one after the other.
- Balanced: Every vehicle is charged in such a way that it uses the entire cross section of its standing time and
  charging windows.

If not all vehicles can be charged during the time windows where charging is encouraged, the rest of the energy is
charged in non-charging windows. The remaining energy consumption of the entire fleet is balanced out across all
non-charging windows to keep power peaks as low as possible.

.. _oemof_solph:

oemof_solph
-----------
Unlike the other strategies, oemof_solph does not decide step by step. At the start of the simulation it plans the
charging of the whole simulated period with a linear program (LP), built with
`oemof.solph <https://oemof-solph.readthedocs.io>`_ and solved with the solver set in the strategy option `SOLVER`
(default: cbc). All vehicle events, fixed loads, local generation and price signals are known in advance (perfect
foresight). During the simulation, vehicles and stationary batteries charge with their planned power (see
:ref:`applying the plan <oemof_applying_plan>`). The strategy needs the
Python package `oemof.solph` (`pip install -e .[oemof]`) and the solver to be installed (see
:ref:`installation of the solver <solver_installation>`), and an objective file
(:ref:`oemof_objective.json <oemof_objective>`) that selects and weights the cost components of the objective. The
strategy options are listed in :ref:`strategy options of oemof_solph <oemof_strategy_options>`.

- **Depots only:** charging at opportunity stations is not modeled. If a charging station ID ends in `_opps`, the
  simulation aborts.
- **Charging curves** of vehicles and stationary batteries must be constant up to at most one break point and may
  decrease linearly above it.
- **V2G** vehicles may discharge (limited like in the simulation) to supply the load at their own grid connector.

.. _oemof_applying_plan:

Applying the plan
^^^^^^^^^^^^^^^^^
In each time step, vehicles and stationary batteries charge or discharge with the grid-side power planned by the LP,
not towards their planned SOC. Deriving power from SOC differences would amplify the solver's balance tolerance (by
time steps per hour / efficiency) and could exceed the GC limit; batteries behind their plan would catch up with full
power and take power planned for others.

- All planned discharges (stationary batteries, V2G) are applied first, then all planned charges: vehicles first,
  stationary batteries last.
- Each charge is limited to the planned power, the power of the charging station the vehicle is actually connected to,
  and the power left at the GC (`cur_max_power` minus current load). If the simulation follows the plan, this GC limit
  only cuts solver tolerance. Otherwise (e.g. a battery can't discharge as planned) charges are cut, stationary
  batteries first, and the strategy warns once per GC if a charge is cut by more than `CAP_WARNING_POWER`
  (default 0.01 kW).
- Batteries above or below their plan don't catch up, they keep charging the planned power. The strategy warns once per
  battery if its SOC deviates from the plan by more than `SOC_DEVIATION_WARNING` (default 0.01). The SOC is compared
  after the losses of the time step (`loss_rate`), as in the plan.

Grid connector groups
^^^^^^^^^^^^^^^^^^^^^
Grid connectors (GCs) are only coupled by vehicles that charge at more than one of them. The strategy splits the
scenario into independent groups of GCs and solves one LP per group. Groups without vehicles and stationary batteries
are not optimized. The settings of the objective file apply per GC, the technical terms (desired SOC penalty, cost of
auxiliary flows) per group. If a vehicle charges at several GCs with different settings, the LP shifts its charging to
where price × weight is lower.

Desired SOC and negative SOC
^^^^^^^^^^^^^^^^^^^^^^^^^^^^
The desired SOC at departure is a soft constraint: each kWh missing at departure is penalized. The penalty is higher
than the largest saving one kWh less of charging can bring, so the desired SOC is only missed if it can't be reached
physically. It is computed per GC group:

.. code-block:: none

    penalty = max(DESIRED_SOC_PENALTY,
                  DESIRED_SOC_PENALTY_FACTOR * max over GCs of the group
                      (annual_factor * c_energy_max + C_kW / Δt + c_storage_kWh))

`c_energy_max` is the highest weighted energy price of the GC in €/kWh, `C_kW` the sum of its weighted rates in €/kW·a
(capacity charge, grid connection or the fallback `PEAK_POWER_COST`; one kWh in a single time step of Δt hours is
1/Δt kW of peak) and `c_storage_kWh` its weighted storage sizing rate in €/kWh·a. `DESIRED_SOC_PENALTY` (default 10
€/kWh) is the lower bound, `DESIRED_SOC_PENALTY_FACTOR` (default 2) the safety margin. Much larger values worsen the
numerical condition of the LP. The penalty is logged per group.

Storages in oemof can't go below zero, so a plan with negative SOC is not possible. Instead of returning a wrong plan,
the strategy aborts and logs the vehicles concerned, if

- a vehicle consumes more than a full battery between two charging events,
- a vehicle reaches negative SOC even when charging with full charging station power whenever it is connected
  (standing time too short or initial SOC too low, GC power ignored), or
- the LP has no solution (GC power too low to charge all vehicles in time).

Objective
^^^^^^^^^
The objective follows the part of the annual total costs (`c_total_annual` of the cost calculation in
`SimBA <https://rli-simba.readthedocs.io/en/latest/>`_) that the charging plan can influence. It is given in €/a and net: value added
tax is not included. Energy related costs of the simulated period are extrapolated to one year with
`annual_factor` = 365 days / simulated period, rates in €/kW·a and €/kWh·a are annual rates and are not scaled. Each
cost component is multiplied with its `weight` from the objective file (per GC), weight 0 switches it off.

.. code-block:: none

    min   annual_factor · Σ_t Δt · Σ_GC [ p_GC(t) · P_GC(t) − min(r_GC, p_GC(t)) · P_feed-in,GC(t) ]   energy_charges
        + Σ_GC capacity_charge_GC · P̂_GC   (*_w_plw: · P̂_GC,plw)                                     capacity_charge
        + Σ_GC c_gc_GC · P̂_GC                                                                        grid_connection
        + Σ_storage c_storage · E_storage                                                            stationary_storage_sizing
        + penalty · Σ_i s_i  +  ε · Σ auxiliary flows  (+ PEAK_POWER_COST · P̂_GC as fallback)         technical terms

    with p_GC(t) = procurement + commodity (+ virtual) + levies + concession fee + electricity tax

`P_GC(t)` is the power drawn from the grid, `P̂_GC` its peak over all time steps, `P̂_GC,plw` its peak inside the peak
load windows, `P_feed-in,GC(t)` the PV power fed into the grid, `E_storage` the capacity of a sized stationary storage
and `s_i` the missing energy at departure `i`.

.. list-table:: Cost components of the objective
   :header-rows: 1

   * - Component
     - Rate
     - Source
   * - energy_charges
     - energy price `p_GC(t)` in €/kWh, minus PV feed-in remuneration `min(r_GC, p_GC(t))`
     - cost parameter file and price signals, see `electricity_costs_method` below
   * - capacity_charge
     - `capacity_charge_EUR/kW*a` (RLM only), on the overall peak or for `*_w_plw` on the peak inside the peak load
       windows
     - cost parameter file
   * - grid_connection
     - power dependent capex of grid connection and transformer incl. transformer maintenance in €/kW·a, on the
       overall peak
     - strategy option `oemof_objective_rates` (computed by SimBA)
   * - stationary_storage_sizing
     - capex per kWh of stationary storage incl. maintenance in €/kWh·a
     - strategy option `oemof_objective_rates` (computed by SimBA)

Technical terms:

- **Auxiliary flows** (charging and discharging of batteries, charging station connections, PV curtailment) cost
  ε = `AUX_FLOW_COST_FACTOR` (default 1e-4) × the lowest weighted energy price > 0 of the group (1 €/kWh if all energy
  is free). This only prevents cycle charging and arbitrary curtailment.
- **Fallback peak cost:** at a GC without any cost on its overall peak (e.g. weights 0, SLP and no grid connection, or
  only a capacity charge inside peak load windows), the overall peak costs `PEAK_POWER_COST` (default 1 €/kW·a), so
  that the LP does not create arbitrary peaks.

electricity_costs_method
^^^^^^^^^^^^^^^^^^^^^^^^
The setting `electricity_costs_method` of the objective file defines where the energy prices come from and which peak
the capacity charge applies to. It is independent of the cost calculation after the simulation
(`cost_calculation_method_deps` in SimBA), so optimization and evaluation may use different methods. Both are logged
per GC.

.. list-table::
   :header-rows: 1

   * - electricity_costs_method
     - energy prices per GC
     - peak for capacity charge
   * - fixed_wo_plw
     - procurement (`power_procurement.charge`) and commodity (`grid_fee`) of the GC's grid operator, constant
     - overall peak
   * - fixed_w_plw
     - as fixed_wo_plw
     - peak inside peak load windows
   * - variable_wo_plw
     - price signals of the GC per time step, missing components from the cost parameter file
     - overall peak
   * - variable_w_plw
     - as variable_wo_plw
     - peak inside peak load windows

In all cases levies, concession fee and electricity tax are added as constant rates from the cost parameter file. For
`variable_*`:

- The price signals of a GC (only cost type `fixed`, in ct/kWh as everywhere in SpiceEV) form its price series. Other
  cost types abort the simulation. Time steps before the first price signal get the first price (with a warning). The
  constant price `cost` of the GC is only used if it has no price signals at all. Without either, the fixed rates are
  used.
- In a direct SpiceEV call, the price series is taken as procurement price, commodity comes from the cost parameter
  file. SimBA reports per GC which components (procurement, commodity) its price series contains, and the missing one
  is taken from the cost parameter file. Virtual costs (SimBA) are part of the price series and only enter the
  optimization, not the cost calculation.
- Peak load windows: a time step belongs to a window if it starts inside it. The time windows file is set by the
  strategy option `time_windows` (as for strategy peak_load_window) and is only needed for GCs with `*_w_plw` and a
  capacity charge weight > 0, otherwise the simulation aborts. If the scenario year is not in the file, the year is
  replaced.

Billing assumptions
^^^^^^^^^^^^^^^^^^^
The rates of the cost parameter file depend on billing type and utilization time. Both are fixed per GC before the LP is
built and are not modeled in the LP:

- **RLM or SLP:** the annual grid import is estimated from the energy charged by vehicles at the GC (divided by the
  charging efficiency) plus fixed loads, extrapolated to one year. Local generation is not subtracted: the billing type
  depends on the grid import, and PV only lowers it if it is generated at the same time, which is unknown before the LP.
  The estimate is an upper bound of the grid import. The billing type follows the 100,000 kWh rule of the cost
  calculation (`costs.find_prices`). With SLP there is no capacity charge, the basic charge can't be influenced and is
  left out, and the commodity charge comes from `grid_fee.SLP`. After solving, the planned grid import is checked
  against the rule again. If it implies a different billing type, a warning is given per GC (no second run).
- **Utilization time (RLM only):** always >= 2500 h/a, i.e. the rates of `grid_fee.RLM[">=2500_h/a"]`. This is correct
  for `*_w_plw`. For `*_wo_plw`, a warning is given after solving if the planned utilization time (annual energy /
  peak) is below 2500 h/a, the cost calculation then uses the other rates.
- **Peak load windows:** for `*_w_plw` the conditions for the peak load window rule of the cost calculation are
  assumed to be met. They are not checked.

Grid operator and voltage level
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
Rates are read per GC with its `grid_operator` and `voltage_level`, as in the cost calculation. A missing grid operator
means `default_grid_operator`, a missing voltage level `MV` (with a warning). If the grid operator or a needed entry is
missing in the cost parameter file or the time windows file, the simulation aborts, as long as the rate is needed
(weight > 0).

.. list-table::
   :header-rows: 1

   * - Rate
     - Path in cost parameter file `[grid_operator]`
   * - commodity charge RLM
     - `grid_fee.RLM[">=2500_h/a"]["commodity_charge_ct/kWh"][voltage_level]`
   * - capacity charge RLM
     - `grid_fee.RLM[">=2500_h/a"]["capacity_charge_EUR/kW*a"][voltage_level]`
   * - commodity charge SLP
     - `grid_fee.SLP["commodity_charge_ct/kWh"]["net_price"]`
   * - procurement, levies, concession fee, electricity tax
     - `power_procurement.charge`, `levies`, `concession_fee.charge`, `taxes.tax_on_electricity`
   * - PV feed-in remuneration
     - `feed-in_remuneration.PV`, tier by nominal PV power at the GC
   * - peak load windows (time windows file)
     - `[grid_operator][season][voltage_level]`

Grid feed-in
^^^^^^^^^^^^
The setting `grid_feed_in_source` defines which sources may feed into the grid. Each value stands for a fixed layout of
the energy system per GC:

- `direct_pv_only` (default): local generation is on its own bus, from where it can supply the GC (own use, no costs),
  be fed into the grid or be curtailed (cost ε). Grid supply, fixed loads, vehicles, V2G and stationary batteries are on
  the GC bus, which has no feed-in. Only PV surplus is fed in.
- `none`: as `direct_pv_only`, but without feed-in. PV is used locally or curtailed.

Feed-in earns `min(r, p(t))` per kWh, annualized and weighted with `energy_charges` (shared weight). `r` is the PV
remuneration of the tier of the nominal PV power at the GC (sum of PV plants with this GC as parent), `p(t)` the energy
price of the GC. So feeding in PV while drawing from the grid for own use never pays off, and with negative prices PV is
used locally or curtailed. A GC with local generation but without PV nominal power gets no remuneration (warning).
Feed-in is limited by the GC power. Stationary batteries and V2G may discharge to supply the load at their GC, but can't
feed into the grid.

Stationary storage
^^^^^^^^^^^^^^^^^^
- **Balanced:** with `stationary_storage_balanced`, the content of stationary storages at the end of the simulation
  equals the initial content (oemof `balanced`). This keeps the LP from emptying the storage towards the end. Vehicle
  batteries are never balanced (vehicles on the road at the end could make the LP infeasible), they keep the soft
  desired SOC.
- **Sizing:** with `stationary_storage_sizing` weight > 0 at a GC, the capacity of the stationary storage at this GC
  is optimized (oemof `Investment`) within `min_capacity_kWh` and `max_capacity_kWh` (null: no upper limit), at cost
  weight × rate from `oemof_objective_rates`. The given storage defines charging curve, efficiency and initial SOC.
  Its charging curve is kept in C (see :ref:`charging curves <charging_curves>`) and scales with the optimized
  capacity. A sized storage is
  always balanced (otherwise each built kWh would bring free initial energy), with a warning if
  `stationary_storage_balanced` is false. If no storage is defined at the GC, a warning is given and the GC is computed
  without storage.
- **Losses:** the `loss_rate` of a stationary storage (per time step) is part of the LP, converted to oemof's losses
  per hour: `relative` (% of content) to `loss_rate`, `fixed_relative` (% of capacity) to `fixed_losses_relative`,
  `fixed_absolute` (kWh) to `fixed_losses_absolute`. Otherwise the applied power would drift from the planned SOC.
  The simulation takes the relative loss after charging, the LP from the content at the start of the step; the
  difference is about relative loss per step × SOC change and is accepted. A sized storage includes the losses
  (`fixed_relative` scales with the optimized capacity); with `fixed_absolute`, `min_capacity_kWh` must be > 0 (a
  storage of 0 kWh can't cover a fixed loss). Losses of vehicle batteries are not part of the LP.
- **Result:** the optimized capacity is set on the battery (with its charging curve) and used in the simulation and
  its results. It is also stored in the strategy attribute `storage_capacities` (battery ID: capacity), from where
  SimBA reads it. An optimized capacity of 0 kWh means no storage. A battery with capacity 0 in the scenario file is
  skipped with a warning.

Known limitations
^^^^^^^^^^^^^^^^^
- **Fixed capex of storage** (`capex_fix`) is not part of the objective (it would need a binary variable, MILP). The LP
  may choose small storages that would not pay off with the fixed costs.
- **Battery degradation** is not priced. With variable prices, V2G or stationary storage, the LP may cycle batteries
  for arbitrage, limited only by ε and efficiencies.
- **Representative period:** the peaks are those of the simulated period, but are priced with annual rates. The
  simulated period must be representative for the annual peak.
- **No feed-in from storage or V2G in the plan:** if the simulation deviates from the plan and batteries feed in
  anyway, the cost calculation still remunerates it.
- **Curtailment only in the plan:** the simulation does not curtail PV. Curtailed energy in the plan is fed in or used
  in the simulation.

Distributed
-----------
This strategy uses different charging strategies at different grid connectors. A differentiation is made between depot
and opportunity charging stations. Vehicles connected to opportunity charging stations are charged according to the
'greedy' strategy. Vehicles connected to depot charging stations are charged according to the 'balanced' strategy. At
sites with a limited number of charging stations the vehicles are prioritized as follows: All vehicles that want to
connect in the current and future time steps are collected and ranked by their SOC. The vehicle(s) with lowest SOC are
loaded first until their desired SOC is reached or the vehicle departs. As soon as the charging station is available
again, the process is repeated.

The sub-strategies are set with the strategy options `strategy_deps` and `strategy_opps`, their options with
`strategy_options_deps` and `strategy_options_opps`. Each sub-strategy only knows the GCs of its station type, with
their charging stations, stationary batteries and PV plants. :ref:`oemof_solph <oemof_solph>` can only be used as
`strategy_deps`, and only if the scenario has no opportunity charging stations. A storage capacity optimized by
oemof_solph is taken over for the batteries of distributed.

.. image:: _files/example_strategies.png
   :width: 80 %

Battery Strategies
==================

Stationary batteries may be managed through a special battery strategy, instead of relying on a charging strategy's behavior. The following battery strategies are supported:

surplus
-------
Charge stationary batteries if there is a surplus of energy, for example through feed-in from photovoltaics. Discharge to support a GC in times of high load (specifically, if the maximum power at a GC would be exceeded).

peak_shaving
------------
Charge stationary batteries in times of low load (maximum power of a GC not yet reached, includes surplus) and discharge in times of high load (maximum power of a GC exceeded).

peak_load_window
----------------
Similar to peak_shaving, but only charge from GC outside of peak load windows. May use surplus inside of peak load windows. Discharge to support GC as needed.

Cost calculation
================

The electricity costs for a location depend on the chosen charging strategy and the cost calculation scheme used.  Electricity costs consist of grid fees, power procurement, taxes and levies. In case of surplus power (by utilizing V2G or feed-in of a PV power plant), the feed-in remuneration is subtracted [#]_.

The schemes can be divided into three categories:
    • fixed costs: fixed_wo_plw, fixed_w_plw
    • variable costs: variable_wo_plw, variable_w_plw
    • special costs: balanced_market, flex_window

Fixed costs
-----------
This is the basic cost scheme reflecting the German regulation used by most consumers today, where specific costs do not change over (simulation) time. The fixed specific values for commodity charge (as part of the grid fees) and procurement are taken from the price sheet and the total costs are calculated using the total amount of electrical energy supplied from the grid. Additionally, standard load profile (SLP) customers pay a fixed basic charge per year. Consumption metering (Registrierende Leistungsmessung, RLM)  customers pay a capacity charge instead. If no peak load windows scheme (see below) is applied, the capacity charge is calculated using its specific value from the price sheet, which is multiplied with the maximum power supplied at the grid connector in the simulation time. Depending on the time of grid utilization, one out of two different RLM tariffs for commodity and capacity charge are used. For a grid utilization time >= 2500 h/a and therefore a low peak load compared to the amount of supplied energy per year, a lower commodity charge and a higher capacity charge is given.

Variable costs
--------------
This scheme is similar to the fixed costs scheme. However, the energy price (as part of the grid fees and/or the procurement price) can be dynamic. A price timeseries can be defined as a list for both procurement and commodity costs. If one of both lists is not defined, the fixed specific value for this cost component is taken from the price sheet (same as in fixed costs). At least one of the two lists must be supplied.

Peak load windows (PLW)
-----------------------
Both fixed and variable costs may take PLW into account (using the suffix "_w_plw" instead of "_wo_plw"). In that case, capacity costs (which are dependent on the maximum power drawn from the grid connector) take only power during PLW into account and the specific grid fees for grid utilization times >= 2500 h/a are applied.

Balanced market
---------------
The balanced_market pricing scheme reflects a discussed change in German regulation. Similar to variable costs without PLW, the incentive is to draw power in times of low cost. Here, only the energy price as part of the grid fees can by dynamic, while the procurement price stays constant. The respective price timeseries usually contains three tariff levels, representing low, medium and high grid loads. The supplied energy is multiplied with the commodity charge during the time of supply. This way, an incentive is set for customers to charge their vehicles at times when the risk of an overload of the grid equipment is low.

In this incentive model, a high power demand may be encouraged to draw electricity at times of low grid usage. Since the customers should not be financially worse off for this desired behavior by having to pay high capacity related costs, only the peak demand in times of the highest tariff is relevant for the capacity charge for the flexible loads. Additionally, regardless of the actual utilization time of the power grid, the capacity charge for grid utilization times >= 2500 h/a is used.

Flexible time windows
---------------------
Based on the forecast grid situation, low tariff windows and high tariff windows are defined. If curtailment of renewable power plants is forecast or local generation outweighs load, these periods become low tariff windows.
When using flexible time windows, the flexible loads such as electric vehicles are charged with the tariff for grid friendly charging from the price sheet. Load peaks in low tariff time windows are not taken into account when determining the capacity related costs. The calculation of the capacity related costs is based exclusively on the power peaks in high-tariff windows. This way, charging during times of renewable power curtailment or high feed-in is encouraged.

Schedule-based grid fees
------------------------
Similar to the flexible time windows, the tariff for grid friendly charging is applied on the flexible loads such as electric vehicles when using schedule-based grid fees. However, a capacity charge is not applied on the flexible load. Instead, the deviation of the total load from the schedule is charged. Taking a deviation tolerance into account, a deviation charge is multiplied with the difference of the maximum positive deviation and the tolerated deviation if the selected tolerated deviation is exceeded. The capacity related costs are determined for grid supply. Deviations in feed-in are not taken into account.

.. rubric:: Footnotes

.. [#] In the current version of SpiceEV the feed-in remuneration is only determined for photovoltaic power plants with
       a nominal power <= 100 kW.
