# Kiln performance — preliminary characterization

*Source: 2026-06-28 accelerated full-bore test fire (`data/2026-06-28-accel-fullbore/`). Empty chamber, ~116 min active heating, **peaked 872 °C** (full power / SSR pinned 100 % above ~290 °C). Cone-6 temperatures were not reached — everything above 872 °C is inferred, labelled accordingly. Numbers refined against an energy-balance model and known kiln engineering. "As we understand it so far."*

## Bottom line

Cold, the kiln ramps very fast (~1240 °C/hr at 325 °C); the rate falls steeply to ~280 °C/hr at the 872 °C peak. The taper is **rising heat loss**, not a weakening element (element power is ~constant, ~3.55 kW hot).

**We don’t know whether the kiln can reach cone 6.** At an assumed 3.55 kW hot, the model puts the steady ceiling at 1181 °C for brick conductivity k = 0.25 W/(m·K). That’s near the cone 4 reference (1186 °C), 39 °C below the cone 6 reference (1220 °C). Reaching 1220 °C would require k below about 0.242 W/(m·K). Neither k nor hot power has been measured.

Check the reported cone 4 rating against the nameplate. A loaded firing may take longer and heat the SSR heatsink more. The next step after bench testing is the [attended empty run (#7)](https://github.com/kelchm/klipper-kiln/issues/7).

## Chamber & power

- **Interior:** ~15″ across (heptagonal) × ~18″ deep, **2.5″ IFB wall** → **~1.6–1.8 cu ft**, interior surface ≈ **0.78 m² (8.3 ft²)**.
- **Element:** 240 V, 15.3 Ω cold → 3765 W cold; **~3.55 kW hot** (NiCr/Kanthal resistance rises ~4–7 % hot — use the hot figure).
- **Watt density:** ~1.93 kW/cu ft hot. (Looks fine next to a cone-10 Skutt 1027 at 1.64 kW/cu ft — but W/cu ft flatters small kilns, which lose heat by *surface area*. The direct loss balance below is what counts.)

## Deliverable ramp rate vs. temperature (empty, full power)

### MEASURED — 325–872 °C (hard data)

| Chamber | Rate | confidence |
|---|---|---|
| 325 °C | ~1240 °C/hr | high |
| 425 °C | ~1015 °C/hr | high |
| 475 °C | ~820 °C/hr | high |
| 575 °C | ~750 °C/hr | low (interruption band) |
| 625 °C | ~600 °C/hr | low (interruption band) |
| 775 °C | ~410 °C/hr | high |
| 825 °C | ~360 °C/hr | high |
| 872 °C | ~280 °C/hr | high — **highest point reached; still climbing, NOT a ceiling** |

Interpolate between anchors (monotone); no high-res data 650–740 °C (logging gap). ~4.5× drop from 325 → 872 °C.

### INFERRED — above 872 °C

At steady state, heat loss equals element power. A simple wall-conduction model gives

`ceiling = T_amb + P·t/(k·A)`

Use ambient temperature `T_amb = 25 °C`, hot power `P = 3.55 kW = 3550 W`, wall thickness `t = 2.5″ = 0.0635 m` and area `A = 0.78 m²`. For example, `25 + 3550 × 0.0635 / (0.25 × 0.78) ≈ 1181 °C`.

| Brick k (W/(m·K)) | Steady ceiling (nearest °C) |
|---|---:|
| 0.22 | 1339 °C |
| 0.23 | 1282 °C |
| 0.24 | 1229 °C |
| 0.25 | 1181 °C |
| 0.26 | 1137 °C |
| 0.30 | 988 °C |

Solving for conductivity gives `k = P·t / ((T − T_amb)·A)`. The ceiling equals **1220 °C at k ≈ 0.24185** (cone 6 reference) and **1186 °C at k ≈ 0.24893** (cone 4 reference), in W/(m·K). To keep climbing at either temperature, k must be lower than the corresponding threshold. At equality there’s no power left for a ramp.

These examples show sensitivity to k. They give no probability range for this kiln. Treating the reported cone 4 rating as a steady ceiling would suggest k ≈ 0.25. Actual cone bending depends on time and temperature, so only witness cones can confirm the heat work delivered.

### Where schedules may outrun the element

The empty kiln was still gaining ~280 °C/hr at 872 °C. All the following targets are above the measured range, so the point where a ramp starts to lag is unknown.

| Schedule | Requested rate | What to check |
|---|---|---|
| Bisque to 998 °C | 33–83 °C/hr | Even this target exceeds the 988 °C example at k = 0.30. |
| Glaze climb to 1121 or 1149 °C | 194 °C/hr | At k = 0.26 the ceiling falls between the two targets. |
| Final glaze ramp from 1149 to 1204 °C | 60 °C/hr | At k = 0.25 the ceiling falls 23 °C short of the target. |

The legacy macros advance the setpoint on an open-loop schedule. When the kiln falls behind, the gap grows and can trigger a lag warning. The [new controller](design.md) holds the setpoint back once it leads by 15 °C. The ramp takes longer, and if the kiln levels off the controller records the shortfall.

## Physics (why the taper, why the fast climb is misleading, why no clean answer)

Energy balance during a ramp: `rate = (P_element − P_loss(T)) / C_eff`.

- **Element ≈ constant power** (~3.55 kW hot; TCR only 4–7 %). The taper is **rising loss**, not falling power.
- **`C_eff ≈ 7.8 kJ/°C`** is the *fast* effective ramp mass (~7–10 kg of inner-face brick + furniture), not the kiln's total heat capacity.
- **The fast climb does not establish the ceiling.** At 872 °C, the assumed ramp mass accounts for about 0.61 kW (`7.8 × 280 / 3600`). The remaining ~2.94 kW heats the outer brick and escapes to the surroundings. This run cannot tell us how much went to each.
- **The earlier ~1024 °C estimate** came from a single-node fit that counted wall storage as heat loss. That can underestimate the ceiling. The measured ramp alone cannot establish whether the kiln clears either cone reference.

## SSR heatsink thermal envelope

- Before the fan, the heatsink rose ~3.8–4.3 °C per 100 °C of chamber rise. A linear extrapolation suggests it could reach the new controller’s 80 °C warning near cone 6. Firing time and sensor accuracy add uncertainty. The stop threshold is 90 °C.

- **Fan:** dropped the heatsink ~16 °C at full bore (64 → 48 °C) and reversed the rising trend. Needed to keep the SSR in-envelope at high temperature.
- Host/MCU temps comfortable (Pi CPU 47–54 °C, Expander MCU 46–52 °C) but warming with the fire.

## Control behaviour

Watermark bang-bang (`max_delta 0.5 °C`) held the chamber within −1.7 / +1.1 °C of a 300 °C/hr setpoint at only ~35 % SSR duty (140–290 °C) — large low-temp headroom; watermark is fully adequate for rate-limited ramps where the requested rate is below the deliverable curve. PID's only potential value is high-temp holds, untested.

## Not established

- **Maximum temperature.** Neither brick conductivity nor hot element power is known. Lower power lowers every ceiling in the table and requires lower k for the same target.
- **Behaviour above 872 °C.** The loss curve, loaded ramp rates, natural cooling, heat work, chamber uniformity and heatsink sensor accuracy still need measurements.

## Next measurements

1. Follow [the attended full-power test and first firings (#7)](https://github.com/kelchm/klipper-kiln/issues/7). Check the nameplate, fit the fan permanently, measure hot current and record the empty kiln’s climb and closed cooling curve.
2. If more loss data are needed, use holds near 1000 °C and 1100 °C where reachable. Once the walls and chamber have stabilized, average SSR duty times actual hot power estimates heat loss at that temperature.
3. Compare the attended bisque and glaze records with witness cones at the top and bottom. Use measured rates and heat work to decide whether to revise the upper glaze ramps.
