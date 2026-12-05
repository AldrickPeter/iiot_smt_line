# Sample dataset

Small outputs of the L1 simulator, committed so the project's data can be looked at (or loaded into a notebook) without installing anything. The simulator is deterministic, so the commands below regenerate these files exactly.

| File | What it is |
|---|---|
| `baseline_8h_boards.csv` | One row per finished board, 8 h baseline run, seed 1 (510 good boards) |
| `baseline_8h_events.csv` | Every station state change in that run, with reason codes |
| `baseline_8h_report.txt` | The printed metrics report: OEE per station, bottleneck, downtime Pareto, FPY |
| `nozzle_fault_boards.csv` | Boards from the 4 h `nozzle_fault` scenario, seed 1 |
| `nozzle_fault_events.csv` | State changes in that run |
| `nozzle_fault_report.txt` | Its report (FPY 66.2 %, 124 misplacement rejects blamed on pick-and-place) |

Regenerate them from the repository root:

```bash
python scripts/run_headless.py --hours 8 --seed 1 --events-csv sample_data/baseline_8h_events.csv --boards-csv sample_data/baseline_8h_boards.csv > sample_data/baseline_8h_report.txt
python scripts/run_headless.py --scenario nozzle_fault --seed 1 --events-csv sample_data/nozzle_fault_events.csv --boards-csv sample_data/nozzle_fault_boards.csv > sample_data/nozzle_fault_report.txt
```

## Columns

**Events** (`*_events.csv`): `tick`, `sim_time_s` (seconds from the start of the run), `station`, `old_state`, `new_state` (RUNNING, STARVED, BLOCKED, DOWN, ...), `reason_code` (for example STENCIL_WIPE, FEEDER_EMPTY, NOZZLE_CLOG).

**Boards** (`*_boards.csv`): `serial`, `product`, `disposition` (good, rework, scrap), `rejected_at` (inspection station that caught it), `printer_in_s`, `line_out_s`, paste volume statistics from SPI, `max_abs_offset_um` and `mispicks` from pick-and-place, `peak_temp_c` and `peak_deviation_c` from reflow, then `true_defects` (ground truth), `detected_defects` (what inspection saw and blamed) and `false_calls`.
