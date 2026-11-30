# Blind operator test (step 6, part 3)

The proof for objective 5 ("scripted faults must lead an operator on the
dashboard to the correct root cause") is a person who does **not** know which
fault was injected naming it from the Ignition screens alone
([docs/TESTING.md §5](../docs/TESTING.md)). The automated validation in
[RESULTS.md](RESULTS.md) shows the evidence is on the screen; this test shows a
person can find it.

## Setup (test leader)

1. Run `python validation/run_validation.py` (or have its three runs in the
   local database already), then start `python main.py up` only if you also
   want a live line; it is not needed.
2. Point Ignition's `SMT_OEE` connection at the local database and open the
   dashboard.
3. The **Simulation run** dropdown labels runs as `<UTC start> / Run N`. The
   three validation runs start on 2026-11-01, 11-02 and 11-03 at 06:00Z. Write
   down, out of the operator's sight, which label belongs to which scenario
   (the run id ends in the scenario name, which the dropdown does not show):

   | Dropdown label | Scenario (keep hidden) |
   |---|---|
   | `20261101T0600Z / Run …` | stencil_wear |
   | `20261102T0600Z / Run …` | feeder_depletion |
   | `20261103T0600Z / Run …` | nozzle_fault |

4. Choose a random order for the three runs. Don't tell the operator what
   faults exist; tell them only "something went wrong on line 1 in this run".

## For each run (operator)

Select the run, **Line 1**, **All shifts**. Use only the dashboard. Answer:

1. Which station is the root cause?
2. What went wrong there (a stop reason or a defect type)?
3. Which part of the screen shows it? (tile, line diagram, table name and row)
4. How long did it take you to decide?

## Answer sheet

| Operator | Run label | Station | Cause | Evidence pointed to | Time | Correct? |
|---|---|---|---|---|---|---|
| | | | | | | |
| | | | | | | |
| | | | | | | |

## Scoring

A run counts as correct when both the station and the cause match the
scenario's `expected_root_cause` (`config/scenarios/*.yaml`):

| Scenario | Correct answer |
|---|---|
| stencil_wear | printer, insufficient paste (rejects), FPY falling |
| feeder_depletion | pick-and-place, feeder empty (downtime) |
| nozzle_fault | pick-and-place, misplacement (rejects), FPY down |

Add the filled-in sheet to this file (or next to it) and update step 6 in the
top-level README once all three runs are answered correctly.
