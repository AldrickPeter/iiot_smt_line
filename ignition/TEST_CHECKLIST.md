# Ignition acceptance checklist

## Page and data connection

- [ ] Import the project and open the Perspective session at the root page.
- [ ] Check that each Named Query runs using `SMT_OEE` and reads only I4 views.
- [ ] Confirm all nine tables render, so an operator can read headers, units, and
  empty-state messages. The OEE and FPY columns display percentages.
- [ ] With the demo database and **Latest run / Line 1 / All shifts**, check six
  stations in line order, five buffers, and the latest SPI-to-PnP level of 5.
  Check that the first downtime row is `pnp / FEEDER_EMPTY` at 900 seconds.
- [ ] Switch to **Shift B**. Line OEE is 62.1%, FPY is 83.3%, and the first
  reject row is `pnp / MISPLACEMENT` (12). Live station and buffer rows are
  still visible. Shift C has no shift data in this fixture.
- [ ] Switch to **Line 2** and **All shifts**. Good output is 142 on the latest
  run. Select the older October 21 run on Line 1 and check that good output
  changes to 42. The older run has no rows for Line 2.
- [ ] During a live replay, confirm that the current state refreshes and that
  switching to a fixed run keeps that selection when a newer run appears.

## Full-stack scenario rehearsal

Generate the three simulator reference runs from the repository root. The
script uses seed `1`, epoch `2026-10-21T06:00:00Z`, and the durations below.
It writes one set of oracle results per scenario under `out/oracle/`.

```powershell
./ignition/rehearse.ps1
```

Replay each scenario through the full stack and select its run on Line 1.
Use the oracle for whole-run comparisons. The table below gives the
corresponding shift values for the dashboard because the I4 views report
OEE, FPY, downtime and reject attribution by shift.

| Scenario | Duration | Shift | Good / rework / scrap | Line OEE | FPY | Diagnostic evidence |
| --- | ---: | --- | --- | ---: | ---: | --- |
| `stencil_wear` | 12 h | A | 602 / 113 / 0 | 79.4% | 84.2% | `printer / INSUFFICIENT_PASTE` leads reject attribution (68). |
| `stencil_wear` | 12 h | B | 300 / 76 / 0 | 79.2% | 79.8% | Same cause leads (59); FPY is lower than in shift A. |
| `feeder_depletion` | 8 h | A | 506 / 45 / 0 | 66.8% | 91.8% | `pnp / FEEDER_EMPTY` leads downtime (6,935 s across 10 stops). |
| `nozzle_fault` | 4 h | A | 227 / 104 / 12 | 59.9% | 66.2% | `pnp / MISPLACEMENT` leads reject attribution (124). The same-seed baseline FPY is 89.7%. |

- [ ] Match board counts exactly and OEE/FPY within 0.5 percentage points.
- [ ] Check station OEE, downtime and reject ordering against L4's oracle
  comparison for the same run. Use the shift filter for each shift.
- [ ] Preselect each scenario run, then ask an operator who has not seen the
  scenario names to identify the affected station and cause using the dashboard.
  Have them point to the downtime or reject evidence and record their answer.
