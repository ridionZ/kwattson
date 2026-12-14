# Algorithms, assumptions and uncertainty

Everything here is deliberately simple and explainable. Each component has a version string
stored with its output so results can be compared across changes.

## 1. Data pipeline

FoxESS cumulative kWh readings take precedence for house use, grid import/export and PV
generation when the same meters report valid counters at both ends of a sampling interval.
The change in each counter gives the energy for that sample span. A span crossing a half-hour
boundary is apportioned by time. Missing counters, resets and implausible jumps use the
power-based estimate for that metric. Gaps over 15 minutes remain uncovered.
Check the exported energy balance and compare counter changes with integrated power before
inferring stored energy from solar minus load. Battery charge and discharge use power samples.
Energy counters and power readings can disagree even with full coverage.

- Each enabled system is polled every `site.poll_seconds` (default 2 min on new installs). Readings are stored
  per system (`system_readings`) and combined into a site reading (`site_readings`): PV and battery
  powers summed; grid import/export and load from the site-meter system; load derived from the AC
  energy balance if the meter doesn't report it.
- Power-based estimates use the trapezoid rule in half-hour **intervals**. Segments longer than
  15 minutes are not integrated (gap). Every new reading recomputes the affected slots from the
  stored readings, so late/out-of-order data can't double count.
- `output_limited` marks PV readings at ≥97% of inverter AC output, or at the site export cap
  without battery charging headroom. Possible curtailed hours are excluded from solar training.
  Historical training also checks raw readings against the current limits; missing export evidence
  with a full battery is treated conservatively. No missing solar generation is invented.
- EV charging power is taken from the vehicle plugin, or estimated (charger kW) when the car reports
  charging at home (`ev_estimated=1`). It is subtracted from load to learn *house* load.

## 2. Forecast (`forecast.py`, version `profile-temperature-v12+hourly-ratio-v5+ev-session-v7`)
Weather-enabled plans use forecasts fetched within 24 hours. Within that limit, records older than six hours get a conservative blend of higher load and lower solar. Missing or older hourly records use the fallback. Early accuracy uses the same error calculation as the final daily evaluation, counting only finished half-hours with at least 25 minutes of measurements. The comparison charts use those same complete slots and show delivered solar even when output was limited. Electricity use includes the EV. Battery percentage pairs the original plan’s end-of-slot projection with the recorded site battery level, including in monitoring mode.

Load model v12 fits heating and cooling coefficients by name so each retains the correct
meaning when only one has enough observations. The sample thresholds are unchanged.

**House load**, per half-hour slot:
`profile[day type, slot] + b_cool·(CDD − CDD_ref) + b_heat·(HDD − HDD_ref)`
- Profile: recency-weighted (half-life 28 days), 10–90% winsorised mean of observed house load over
  the last `history_days` (84). Uses the same weekday if ≥3 samples, else weekday/weekend (≥4), else
  all days, else a declared cold-start shape scaled to imported daily totals (or 20–26 kWh/day).
- CDD/HDD = degrees above `cooling_base_c` / below `heating_base_c` at that hour.
  `b_cool`, `b_heat` are least-squares fits on residuals, clipped to 0–1.5 kW/°C, fitted only with
  ≥14 days of data and ≥40 hot (or cold) half-hours. Otherwise 0.
- p10/p90: empirical residual quantiles per slot. They are ranges, not calibrated probabilities.
- Excluded periods and holidays are never used for training. Holidays replace the forecast with
  `holiday_base_load_kw` (or scale it by the holiday's `load_factor`).

**Solar**, per system and hour:
`pv = ratio[local hour] × shortwave radiation (W/m²)`, capped at the system's `pv_dc_max_kw`.
- `ratio` = median of observed PV/radiation for that hour over 45 days, excluding hours with limited
  output. A full battery alone does not disqualify a reading: solar below both the inverter and
  export limits is still useful. This learns orientation, tilt, shading and losses without entry.
  Two complete historical hours on different days can establish an hourly profile; fewer than five
  are labelled limited history. Sparse hours blend their sample with inverse-distance-weighted
  neighbouring learned hours (within two hours), then the all-hours median (≥20 samples), then
  default `pv_kwp × 0.85 / 1000`. Future/incomplete hours and faults are excluded. Hourly power uses
  time-weighted trapezoids, at least six readings and 30 minutes of coverage, with no gap >15 minutes.
- The ratio itself is not capped to a generic panel orientation: west-facing arrays can have a high
  PV/horizontal-radiation ratio late in the day. The final kW forecast retains the physical PV cap.
- p10 = 10th percentile ratio, further reduced by cloud cover; p90 = 90th percentile.
- Without usable weather (>24 h old or missing) a cautious clear-sky shape at 45% of nameplate is used.
- **Important:** PV is *not* capped at the inverter's AC rating. A hybrid inverter can put DC PV
  straight into the battery while its AC output is at the limit. For example, a hybrid receiving
  8 kW from its panels could send 5 kW to the AC side and 3 kW to a DC battery.

**EV**: per vehicle, active quick-action charging plans forecast energy up to the first of the
deadline, target or 100% when the battery level is available. The charging estimate uses recent
reported power when plausible, otherwise a median rate from battery gains during recent charging
sessions. With too little history it uses the vehicle's configured charger power. A manually entered
starting percentage can inform estimates. Stops based on charge level require a recent vehicle reading.
Without an automatic session, observed home charging is forecast to continue to 100% (an upper
bound, not a change to the car's own limit). Normal plug-in charging is unmanaged: no automatic
start or stop is sent. Routine demand follows `schedule.days` and `start_hour` only while the
latest available battery percentage is at or below `forecast_charge_below_pct` (default 50%).
Explicit plans and observed charging override this threshold. Projected SOC advances as energy
is allocated, without changing the recorded starting SOC. Unknown SOC uses weekly driving energy.
Away overrides/holidays remove sessions. Forecast load v11 / EV session v7 and planner v1.20 record
this changed demand assumption.

The car controls offer an explicit **Free charging only (24 hours)** restriction while charging.
This replaces automatic sessions for that car, preserves its own charge limit, and uses zero-price grid
power within the remaining allowance, or solar/home battery surplus above household reserves.
The existing surplus controller requires settled meter samples and applies restart hysteresis.
The restriction lasts exactly 24 hours; repeated enable requests do not extend it. Only a stop
issued by this restriction authorises its later restart. Expiry or cancellation restores normal
charging if it paused the same connected home session. Unplugging or contradictory home-meter
evidence suspends control; a new connection cannot inherit an old pending restart. Manual controls
cancel the restriction. Clearing an owned native timer must succeed before replacement control;
user-created car timers are untouched. This restriction needs kWattson and the car connection online.
Unconfirmed commands have bounded retries and one attention alert; permission revocation at expiry
ends the restriction and asks the owner to resume charging if needed.

Positive GPS seen on arrival is carried into a connection if no more than ten minutes old and not
older than a known departure. Positive home evidence persists while continuously plugged in, even
when garage GPS disappears. Actual disconnection clears it; unknown plug polls cannot keep old
connection evidence fresh indefinitely. Negative GPS never rules out home, while sustained aligned
car power greater than whole-home demand still can. Fresh MG receipt-dated charging state can animate
the home-to-EV direction with independently confirmed home evidence; it does not invent a verified
device timestamp or watts. Unknown power remains unknown. A plan assumption alone cannot animate.

The paid-grid estimate uses the latest plan's forecast imports, curtailed and exported solar, tariff
tiers and remaining daily allowance. A plan covering the full session is required. The estimate can
change as the household plan adapts to the extra load. Connected MG iSMART cars can be opted in to a
stop requests with follow-up confirmation from vehicle readings. Manual cars use the plan and
time-limit reminder. A future charge adds demand at its saved time using the estimated wall
charging rate. Its energy is capped at a full charge from empty, since the battery level on the
future date may differ from today's reading. Longer-dated entries are used when they reach the home
forecast horizon. An overnight future charge increases the export floor alongside household load
and its overnight buffer. The weekly vehicle outlook includes planned gains where driving and
availability allow, and flags upper bounds when driving is uncertain. The future charge only
affects the forecast. Percentage sessions end on the reported target without a time cutoff.
Clock-time sessions use the site's timezone. The vehicle or charger timer is useful for a firm
deadline during app or network outages.

Ready-by sessions initially plan at 80% of the measured, learned or configured rate. Five-minute
slots follow the local tariff and any active tariff changes. The scheduler ranks feasible charging
energy by marginal cost and prefers a 30-minute margin before departure when feasible. Fresh
planned spare solar and battery energy above reserve can reduce forecast imports. A restricted
schedule may redirect optional battery exports to the car while preserving the forecast household
energy and reserve. Past intervals are excluded from that remaining battery budget. A restricted
automatic schedule can also use surplus-only windows outside the chosen grid rates. Those windows
must have forecast solar or battery capacity to cover the full configured charger power. At runtime,
site metering no older than ten minutes, spare discharge capacity and a battery margin above reserve
are required. Each solve protects forecast household demand through the next free window,
even if the car leaves earlier. The live check uses the latest valid solve and deducts measured
battery output from apparent surplus before adding eligible discharge capacity. Without a current
reserve forecast, only spare solar qualifies. Conditional timers wait for a live check before
installation. The margin covers twelve minutes of maximum discharge (telemetry age plus cloud stop time),
or 2% of capacity, whichever is greater. This accommodates five-minute inverter cloud telemetry.
Paid imports above 100 W, insufficient energy, or stale readings pause charging for at least ten
minutes. Cloud command and meter delays can still allow brief paid imports; this is not a hard
real-time grid interlock. Grid-rate windows keep a tariff-boundary buffer.
Allowance-limited rates use a conservative allowance bound based on metered usage and the site's
import limit. A saved plan records its windows and pricing settings. Later vehicle readings can
confirm the target or warn of a shortfall. The worker leaves the user's selected grid rates in place.
Automatic commands require vehicle and session opt-in, and the worker checks post-command readings.

Charging state is checked every two minutes while an MG is connected, every five minutes while
idle, and every 30 seconds for five minutes after a command. Requests allow 45 seconds for the
vendor's asynchronous response. A command receipt is not a physical confirmation: a newer, known
charging state must match before its command record is verified. Stops can be retried up to three
times, at least 90 seconds apart, only when a newer reading still shows charging. Failure to confirm
raises an alert. A time cutoff can request a stop even when telemetry is stale; a percentage cutoff
requires a recently reported percentage. The application must stay online for these cutoffs.
An explicit vendor logout triggers one reconnect rather than an immediate 15-minute cooldown.
Other failures keep the cooldown. MGS5 connector code 3 remains connected after a remote stop.
When single-phase AC measurement is enabled, OBC input current (0.2 A units) and voltage (2 V units)
provide wall power; signed DC battery power is not substituted for wall power.

The charging dialog defaults to automatic control only when the owner has enabled the matching
vehicle permission. Previously saved forecast-only sessions keep their original permissions and
are labelled as estimates. Reaching their target never claims that kWattson stopped the car.
Ready-by projections update from current battery readings and remaining saved windows. They show
the effect of continuing observed manual charging separately, including a warning outside planned
windows. The home load forecast includes that uncontrolled charging until full. Saved window energy
is capped at the remaining target. Context from an adopted household plan uses its last successful
review time rather than its original creation time.

Overview offers refresh, start and stop controls. A manual command replaces automatic EV sessions
for that car and is recorded separately from confirmation. Start requires a fresh connected reading;
stop remains available when readings are missing. Grid-rate restrictions on a plan do not restrict
an explicit manual start, whose confirmation shows the current grid rate.

When replacing a goal, the sole active car's existing forecast energy allocation is released before
checking available solar and battery energy. Otherwise a currently charging car's energy could be
reserved twice, leaving a misleading shortfall despite an available home battery. Original forecasts
are preserved. Older forecasts store only total EV demand; with several active vehicles this reuse
is conservatively disabled rather than spending another car's allocation.

Parked climate has separate opt-in and does not cancel charging plans. Its 5–15 minute stop timer
is stored before sending the start, including when receipt is uncertain. Subsequent status verifies
commands. The worker requests the timed stop and limits stop retries to three, at least 90 seconds
apart. Unknown state cannot confirm a stop; missing confirmation raises a car-control alert.
Disabling control ends the timer with an unconfirmed-stop alert. Timed stopping depends on the
controller, internet and car remaining available.

**Risk setting**: `balanced` plans on the centre; `conservative` moves load halfway to p90 and solar
halfway to p10; `optimistic` the opposite.

**Evaluation**: after 25 h, each forecast's first 24 h is scored against observed intervals
(`evaluations`: MAE, bias, band coverage for house and solar).

## 3. Planner (`optimizer.py`, version `milp-dc-coupled-v1.21`)
Mixed-integer linear program solved by HiGHS (SciPy) over the forecast horizon (48 h, first step
partial, then half-hours). See the module docstring for the full constraint list. Key ideas:
- Per system: PV splits into AC output, battery (DC) and curtailment; AC output (PV + discharge)
  ≤ `ac_kw`; battery charge (PV + grid) ≤ `charge_kw`; binaries forbid simultaneous charge and
  discharge and simultaneous import and export.
- The grid export limit in Solar & batteries (also in Home & tariff) caps net export across all
  systems after household use. A 9.9 kW inverter with a 5 kW connection limit can supply
  3 kW to the home and export 5 kW. A 30-minute interval can earn credit on at most 2.5 kWh.
- Battery efficiency: one-way √(round-trip) on charge and discharge.
- State of charge stays within [reserve, max]; if it starts below reserve, the floor is the starting
  level (no energy is invented).
- Tariff: per-interval import/export rate from the active plan. Daily allowances become two price
  tiers; the better tier is capped at what remains of today's allowance (measured use, with
  unmeasured time counted at the connection limit) or the full allowance on future days.
  Plan intervals split at tariff boundaries and at the configured buffer (5 minutes by default)
  inside a cheaper import or higher export window. The buffered edges restrict battery grid
  charging or battery export respectively. Billing rates, household use and passive solar
  export still follow the actual tariff. Zero or negative import prices do not disable profitable
  solar export priority or battery exports. The same objective chooses between charging and selling,
  subject to wear, reserve, allowances and physical limits. Net import and export remain mutually
  exclusive: a free-grid charge can fill the battery earlier so subsequent solar can earn feed-in
  credit, but the model never assumes simultaneous buying and selling at the site meter.
  Today's used allowance includes the current partially elapsed half-hour, with unknown elapsed
  coverage conservatively valued at the connection limit.
- Planner v1.21 uses the same grid charging limit in the solver, command generation and
  replay. For AC coupling, the lower of inverter and battery ratings applies. DC hybrids
  use the battery charge rating. Both share battery capacity with incoming solar and
  respect the site import limit. An invalid interval length disables automatic grid charging.
- Before selling battery power, keep enough energy for household demand and planned EV
  charging until the next economical refill. For each export rate, work backwards through
  the forecast. Reset the running total wherever the import price is at most the sale
  price multiplied by round-trip efficiency. A 15c sale at 90% efficiency therefore
  needs a refill at 13.5c or less. Each interval reserves only the demand that follows it.
  Keep the planning reserve separate from the inverter minimum (`minSocOnGrid`, normally
  10%). The house can draw on this gap when actual demand exceeds the forecast.
  Only an explicit owner hold can temporarily raise the self-use minimum to a measured level.
  The scheduler restores the hard floor after an owner hold or manual export. Legacy installations
  keep the old minimum as the hard floor. A legacy 10% minimum gains a 20% planning reserve.
  The changed system definition requires commissioning again before automatic control resumes.
  An extra margin uses half the gap between high and typical demand forecasts, capped at four
  battery percentage points by default. Stable hours add less. The export floor applies only
  to selling battery energy. Self-use in the plan can spend retained energy down to the planning
  reserve. The inverter hard floor sits below that, so an under-forecast load can still be
  covered from the battery instead of the grid. If the forecast has no later cheaper import,
  the export floor keeps the net demand that is still in view.
- Objective: import cost − export credit + `wear_cents_per_kwh` × discharge − terminal value ×
  stored energy at the end. Terminal value = `terminal_value_factor` × 20th-percentile import price
  over the final 24 h × discharge efficiency (low enough not to cause grid charging for it, high
  enough not to dump the battery at the horizon end).
- `wear_cents_per_kwh` is an owner-configurable economic allowance on discharged AC energy
  (default 3 cents/kWh), not measured degradation, a chemistry-specific lifetime model, or a
  replacement deadline. Charging is not counted again. It does not model calendar ageing,
  temperature, depth of discharge or state-of-charge stress. Comparisons should show electricity
  cash, ending stored energy and this assumed wear separately, with sensitivity to zero wear.
- Planner v1.13 first solves the financial objective without artificial curtailment or grid-charge
  penalties. A second solve prefers earlier stored energy, weighted by elapsed hours and decaying
  with lead time, constrained to the first verified monetary result plus $0.00001 numerical tolerance.
  Both solves share the ten-second budget. If the second solve has no verified feasible solution,
  the financial solution is retained. Clipping avoidance matters only through actual financial value;
  equally profitable free charging fills earlier, without trading export income for early fullness.
- The solution is checked against all bounds/constraints before use; otherwise the **self-use
  simulation** is stored as a fallback (and automatic control is blocked).

Planner v1.14 canonicalises equivalent PV-to-AC-to-battery flows into direct PV charging before
deriving commands. This leaves SOC, net import/export and the financial objective unchanged, but
prevents an AC-battery variable from authorising grid charging in a zero-import interval.
ForceCharge power is the allowed AC grid input, with PV additional within the total battery charge
limit. Power is allocated across batteries within the forecast net import budget. Native schedules
and short-command dispatch independently reject grid charging without a positive import budget;
owner-selected temporary overrides remain explicit permissions to use grid power.

Planner v1.16 uses ForceCharge when the grid should supply the house while PV charges
the battery. Measured charge on a DC hybrid can equal PV plus the commanded grid top-up,
up to the shared battery limit. For a free window fully covered by the remaining allowance,
the planner budgets for the higher of planned demand and p90 household demand plus EV load.
It divides remaining grid capacity across charging batteries. A merged free block uses the
smallest of those limits. For one DC hybrid, each step must
charge at the available rate or keep a finish within one percentage point of the target
reachable before the buffered free cutoff. Paid and allowance-constrained
steps use the planned grid top-up. Weather and actual demand can change after scheduling.
Planner v1.18 applies this requirement to the actual optimised trajectory even when
the separate self-use baseline would fill the battery. A full baseline does not establish
that an export-priority schedule will fill it. This preference can sacrifice some daytime
feed-in credit to protect charging before the free cutoff; it does not guarantee 100% when
available time, power, weather or device behaviour make the target unreachable.
The simulator and adoption replay use the hard floor for ordinary household discharge.
Scheduled EV demand counts toward the export reserve. The planner avoids forced battery sales
and feed-in priority during explicitly planned charging. Planner v1.19 distinguishes this
from a routine weekday charging forecast: expected demand still counts toward the overnight
reserve, but does not prohibit profitable export of genuine surplus throughout that time.
EV session forecast v6 includes an active owner-requested session in explicitly planned demand,
without double-counting overlapping saved charges. The load forecast version advances to v10
to identify these updated planning inputs; the household profile fitting is unchanged.
A charging report from the past
25 minutes with unknown location also pauses these sales for the next hour of the plan,
unless the meter rules out home charging. It adds no unverified energy to household load.

Planner v1.12 removes the former import-price-sign restrictions on export dispatch, and accounts for
wear per battery rather than using the mean wear price across differently sized systems. This is
tariff-independent; no CovaU-specific charging time or feed-in price is embedded in the policy.
Forecasts now retain the exact risk-adjusted load and planned EV inputs for offline replay (see
DATA_DICTIONARY.md); forecasts made before this addition cannot be reproduced exactly from centre
load columns alone.

**Actions** (per system, per interval) derived from the solution:
`force_charge` (grid charging, or running the house from the grid so solar stays in the battery), `force_discharge` (battery exporting), `export_priority`
(exporting PV while the battery has room — keeping headroom for PV above the AC limit, FoxESS
"Feed-in First"), `hold` (owner-requested pause in discharge), else `self_use`.
Each interval stores a plain-English reason.

**Modelled saving** = self-use baseline cost − plan cost + terminal value × (plan − baseline
end-of-horizon energy). It is a model-vs-model comparison on the same forecast, not a measurement.

## 4. Advice (`advice.py`)
Marginal cost of extra load in a planned interval: first from planned curtailment (free), then
planned export (lose the feed-in rate), then import (that interval's price). Used for the cheapest
EV charging window, the AC opportunity signal (hot/cold forecast + marginal cost ≤ `ac_max_cents`)
and clipping alerts.

EV advice learns typical battery drain from up to sixteen weeks of vehicle readings. It requires
three days for each local weekday, each with at least 18 hours covered by readings at most 12
hours apart. Charging, holidays and excluded days do not contribute to learned drain. Repeating
two-, three- and four-week rosters are considered when each phase has three samples. The model
uses a roster for a weekday when holding out individual observations shows an average improvement
of at least one battery percentage point and 25% over the weekday median.

Optional Monday-to-Sunday driving estimates fill in for weekdays that lack sufficient history,
using the vehicle's configured efficiency and capacity. Zero kilometres is a valid estimate.
The seven-day projection assumes no charging and prorates today's typical drain over the remaining
hours. Unknown days leave the exact projection unavailable. If known driving alone would reach
the reminder level, advice can use that conditional estimate. Current battery levels at or below
the charge reminder level can still trigger advice while the model learns.

When projected drain reaches the reminder level within the energy plan's horizon, advice prices
continuous charging windows before the expected low day, using the plan's spare solar and grid
prices. If time is short it looks for a partial top-up. A fresh home-presence reading is required
for notifications. Dashboard advice is conditional when presence is unknown, and marked-away
periods are unavailable for charging. This is advice only and does not change scheduled EV load
or send any charger commands.

## 5. Outcomes (`outcomes.py`)
The Overview cost card applies the tariff to measured grid flows for today, yesterday and the
current and previous Monday-start weeks. It includes daily supply on dates with readings and reports
coverage over elapsed time. Today’s projection adds the plan’s remaining energy cost to the
measured total and counts the supply charge once. Plan cost uses the optimiser's saved energy cash flows, so tiered
allowances are already included. It displays imports, export credits and the net energy result.
The value of different ending battery levels and modelled wear are shown separately.

The default Forecast Accuracy charts pair each completed local half-hour with the latest forecast
already available when that slot began. Individual saved runs can still be selected. Hourly and
three-hourly grouped bars sum elapsed half-hours and leave gaps where a series is incomplete.

Per completed day: tariff applied to measured import/export, plus counterfactuals replaying measured
solar and load through (a) simulated self-use from the measured starting SoC, (b) no battery,
(c) no solar. Savings vs self-use are adjusted for end-of-day stored energy. Known limits: measured
PV is already curtailed when output was limited; EV energy may be estimated.

## 6. Backtest (`backtest.py`)
For past days with ≥90% coverage, uses measured load/solar as a *perfect* forecast and compares
optimiser vs self-use under each tariff. PV in output-limited intervals is reconstructed from the
solar model where higher. Upper bound on achievable savings; real results are lower.

## 7. FoxESS command limits

Before each scheduler write, the plugin reads the inverter's advertised maximum `fdPwr`
in watts. It caps force-charge and force-discharge commands at this limit while retaining
the configured battery DC limits for planning and solar charging. If older firmware omits
the range, the configured inverter AC rating is the fallback. An invalid advertised limit
prevents the write. This avoids acknowledged but unapplied commands when the DC charging
limit exceeds the scheduler's AC limit. The command result records the applied group and
the scheduler power limit; enabled-schedule read-back and telemetry checks still apply.
Verification compares mode-relevant limits: reserve, ForceCharge maxSoc/input power, and
ForceDischarge fdSoc/output power. Firmware may normalise the inactive ForceCharge fdSoc to 100;
this must not cause repeated release/reinstallation, while changes to active limits still fail.

Native v3 programs omit ordinary self-use filler only after reading the inverter's default WorkMode
and global SOC settings. If the mode is already SelfUse, applying a program synchronises and reads
back its reserve and ceiling to the commissioned battery settings. An unknown or unconfirmed default
keeps explicit coverage; raised-reserve holds remain explicit. Identical adjacent exceptional groups
merge across tariff boundaries. All-default programs disable the master switch. Disabled historical
groups are ignored during verification; overlapping enabled groups or changed limits still fail.
Default settings are read before each program write and cached for at most twenty minutes between
read-only checks, limiting additional lookups against FoxESS's 1440-call daily API allowance.
The public API exposes effective groups but no deletion operation for the app's disabled history.

## 8. Plan adoption and daily control

The worker normally forecasts and solves hourly. EV events, policy changes and the local
day boundary can trigger an earlier solve. Every 15 minutes it checks plan coverage, policy
and verified battery telemetry against the latest trajectory. A failed check triggers a solve.
The 35-minute control freshness guard still applies. A lightweight review can only renew a
successful solve less than an hour old.

Routine adoption replays both remaining schedules using the candidate load, solar, starting
charge, tariff tiers and allowance use. It counts import cost, export credit, battery wear and
terminal energy value. The default minimum expected improvement is $0.50. A higher export
reserve, missing coverage, a new day or policy change can require replacement independently.
A replacement can also recover a missed free window if replay shows at least the configured
energy threshold in extra storage at the end of the window without increasing modelled cost.
For a window fully covered by the remaining free allowance, recovery may give up export
credit even below the usual financial adoption threshold, provided it increases no imports
in paid or allowance-constrained intervals before the cutoff. During a zero-price period,
a verified shortfall of the configured energy threshold triggers a new solve, rather than
waiting for the ordinary 8%-of-capacity deviation. Material recovery still requires the
storage threshold, so small background changes do not repeatedly replace the schedule.
Telemetry is compared with the trajectory interpolated at the device reading's timestamp,
including the first charging interval, rather than waiting for a complete half-hour.
These are estimates of device behaviour. The offline backtest also scores a simple schedule
that charges during free windows and spreads energy above a 60% floor over premium export
windows. The 60% floor applies only to this benchmark.

Near-term house load adds an exponentially faded bias from recent actual-minus-forecast
errors (weight halves about every hour, applied over the next six hours). A run of
under-forecasts therefore lifts the next plan instead of waiting for the historical profile
to catch up. Daytime hours use their own cooling coefficient so nights with the
air-conditioner off do not hide a hot afternoon. The 15-minute plan review rebuilds when
that bias has moved by at least 0.75 kW in either direction since the latest solve.
Only completed, well-covered intervals outside exclusions and holidays count. Each forecast
records the applied correction so a persistent miss is measured against the original profile.

In v1.17 the 15-minute review also requests a new solve when the hot or cold demand
signal turns on or off. Both of the last two consecutive completed half-hours must exceed
the uncorrected forecast by at least 0.5 kW after subtracting recorded EV use. The last
one must have ended within 45 minutes. Weather data fetched in the past 24 hours must show
at least 8°C above the cooling base or 7°C below the heating base in the last eight hours
or next three hours (32°C or 10°C with default bases). These thresholds are heuristics.
For the next six hours, except during holidays, use conservative demand and solar ranges
even on an optimistic site. Carry forward at least the smaller of the two misses, capped
at 4 kW, tapering linearly to zero in six hours. The next solve checks the conditions again.
The model records `demand_weather` and the interval load explanation identifies the change.
Unmetered car charging or another sustained load can also activate this protection.

Forecast corrections for cold-start blending and the solar scale factor run in shadow mode by default. During cold start, observed household
load in the same hour is pooled with two half-hours of prior weight from the generic shape.
For the next three hours, same-day measured solar divided by the original pre-slot forecast
scales weather-based PV estimates (factor 0.67–1.5, capped by inverter PV capacity). This
requires two completed, well-covered, unclipped half-hours with a forecast above 0.2 kWh.
Evaluation records both models on the same observations. The planning settings can switch
which model supplies dispatch while continuing to score the other one.

FoxESS defaults to one v3 schedule for the rest of the local day. Adjacent commands in the
same mode and tariff band are combined; overnight reserve floors are retained. The full
schedule is read back before acceptance and checked again every five minutes without writes.
An unchanged adopted plan does not refresh rolling windows. Materially changed plans replace
the remaining schedule; already-completed groups do not force a rewrite. Stop, stale data,
faults, and unconfirmed schedules disable the scheduler. Other plugins retain short commands.

FoxESS schedule reads use a 45-second total budget with individual reads bounded at 12 seconds.
Only unavailable reads (timeouts, transport errors, transient HTTP failures) receive a grace period
of ten minutes since the last positive verification of an existing program; they do not resend writes.
A confirmed mismatch still pauses immediately. Initial writes must be confirmed before acceptance.
One unresolved control incident sends one alert across retries, while status/audit retain failures.
Thirty minutes of confirmed healthy control closes the incident. Upgrades rebuild older program
formats once, independently of whether a new energy plan has been adopted.

History defaults to adopted decisions and six-hour checkpoints. Full detail follows the
storage profile selected under Settings → Data & privacy.

The overview uses current command evidence and the interval covering now, rather than the initial
action saved when a plan was adopted. Monitor, pending and paused control never claim confirmed
self-use. Fresh measured battery charging above all PV/discharge power supplies a conservative
grid-charging indicator, timestamped and separate from the forecast; missing/stale readings do not
invent device state.

| Retained detail | Diagnostic (default) | Compact |
|---|---:|---:|
| All forecast points and candidate intervals | 3 days | 2 days |
| Hourly forecast checkpoints | 14 days | 7 days |
| Adopted forecasts and schedules | 60 days | 14 days |
| Individual site, system and car readings | 90 days | 46 days |
| Raw vendor payloads | Owner setting | One per device per half-hour for 7 days |
| Compressed daily SQLite backups | 7 | 3 |

Cleanup protects the active plan and latest candidate. Half-hour meter history and daily
outcomes remain available for multi-year analysis. Compact mode also expires runs without
command references after 180 days and drops full decision inputs on older retained runs.
Older completed commands retain their identity, status and timestamps while detailed
payloads and responses expire.
Security audit and command history still grow. SQLite reuses freed pages. For immediate
physical shrinkage, run `kwattson compact` offline against the data directory with the worker
stopped. It applies the selected policy and runs SQLite VACUUM. Allow temporary disk space
for the backup and database rewrite. Manual backups
remain SQLite files. To restore a daily backup, decompress the gzip file into a stopped
instance's data directory and use the matching master key.

## Known gaps / ideas
EV home-power recovery uses the same ten-minute telemetry limit as its stale-data stop,
allowing delayed five-minute cloud samples to accumulate two healthy readings without resetting
between publications. A newly installed native timer gets ten minutes from its installation or
window start, whichever is later, before a fresh stopped-car reading can raise a missed-start alert.
Plan adoption hashes EV windows, targets and control policy, excluding runtime sample counters,
command attempts, observed plug flags and notification flags. Those observations can still affect
background forecasts; they cannot independently force an inverter schedule rewrite.

EV schedules retain all saved windows; polling does not move or regenerate their endpoints.
MG stores the current (or next) window in its native timer and target SOC, verified through
independent management data. After the first window ends, the next window replaces it.
Unchanged timers receive a read-only check every five minutes. Unplugging or confirmed-away
charging clears the owned native timer but preserves the goal; reconnecting at home restores
the remaining window. Manual start/stop clears the owned timer before controlling charging.
An owner-changed timer is not overwritten. Uncertain writes are read back before bounded retry.

Native timers enforce the current time cutoff offline, but uploading a later window, clearing
while away, exact targets outside native SOC increments, and power guards require connectivity.
MG timers repeat daily if the controller stays offline; they are cleared at goal completion.
If disabling the timer could allow charging immediately, a final stop is always requested.
For surplus-only charging, one marginal import/headroom sample does not interrupt a running
window: two distinct meter samples spanning two minutes are required. Missing telemetry over
ten minutes, faults and approaching battery reserve still pause immediately. Recovery needs
two clear samples and ten minutes since the actual pause, with no sliding cooldown reset.

Home charging: an active owner-created charge plan assumes home through missing or negative
GPS. Fresh nearby GPS is positive evidence only. Two aligned meter samples over at least two
minutes can rule out home when car power exceeds whole-home load, after a two-minute start
settling period. A large house load alone never proves home. Unplugging pauses remote control
without deleting the goal. An optional reconnect check performs at most one paired stop/restart
per continuous connection, restores charging within three minutes, and compares both power
changes. Inconclusive meter evidence keeps the plan assumption; an unconfirmed restart alerts
and blocks further automatic control. The test requires start and stop permission.

Ready-by graphs show every selected window, pauses, nominal expected SOC and the conservative
80%-rate planning projection separately. Expected energy is capped at the unbuffered allocated
energy and target. The home forecast reserves nominal EV power, so its protected battery floor
includes the actual expected car demand. Replacing a sole vehicle's plan releases its existing
allocation before evaluating new windows, avoiding double-counting the same EV energy.

- Temperature response is one global linear term; per-hour responses would fit AC use better.
- No ensemble weather or stochastic optimisation yet; risk is handled by the risk setting.
- Battery charge taper near 100% and real efficiency are not learned.
- Demand charges and controlled-load circuits are not modelled.
- Daylight saving: tariffs are evaluated in the site's local time zone.


### Automatic FoxESS export stops

kWattson keeps the planned discharge target locally. FoxESS gets the commissioned hard
floor in both `minSocOnGrid` and `fdSoc` for automatic discharge. On the first verified
reading at or below the whole-percent stop, kWattson restores household self-use.
This avoids the inverter stopping household supply early within an export window.
Export can overshoot between readings. Load above available output or a depleted
battery can still cause imports.

The daily program arms only the current automatic discharge. Until the controller
checks live charge, future discharge blocks use self-use. Each export ends at the
earliest of its tariff-buffered end, 20 minutes after the reading, or five minutes
after the estimated time to target at commanded power. A new reading can extend the
timer when five minutes or less remain. This bounds each window if contact is lost.
The inverter can repeat a saved group daily while offline. Short commands use the
same time limit. A manual export retains its requested device stop and an owner
hold can temporarily protect the measured battery level.
