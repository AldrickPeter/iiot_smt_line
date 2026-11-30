# SMT Line Monitor

A single read-only Ignition Perspective page for the two simulated SMT lines.
It shows station status, buffers, OEE by shift, downtime, recent state changes,
first-pass yield, reject attribution, and output against target.

![SMT Line Monitor: KPI row and line diagram](../docs/figures/ignition_overview.png)

[Full page screenshot](../docs/figures/ignition_full.png)

## Import and open

1. In an Ignition 8.1 Gateway with Perspective enabled, add a PostgreSQL
   connection named `SMT_OEE`. For integration, use the L4 read-only
   `dashboard_ro` account and confirm it can select the I4 views.
2. Import `smt-oee.zip` in the Gateway's Projects configuration and give the
   project the name `smt-oee`. If building from source, run this at the repository
   root to package the files directly at the archive root.

   ```powershell
   python -c "import shutil; shutil.make_archive('out/ignition/smt-oee', 'zip', 'ignition/project')"
   ```

3. Launch the Perspective session from the Gateway's Projects page. The root
   page is also available at `/data/perspective/client/smt-oee/` on that Gateway.

The run picker starts at **Latest run**, which follows the most recent run ID
for the selected line. Select a specific run to keep viewing it as new runs
arrive. Run labels show the UTC start and a number so an operator can take
part in a blind diagnostic test. The Named Queries refresh every five seconds.
The shift filter applies
to the OEE, downtime, yield, and reject tables. With **All shifts**, those
tables retain the I4 rows for each shift. Current station status, buffers,
recent state changes, and output targets apply to the whole selected run.

The top of the page has a **Latest shift** KPI row (line OEE, good boards,
first-pass yield, biggest stop) and a **Line now** diagram: one card per station
coloured by state, with buffer fill bars between them. Both only select and
format rows from the existing Named Queries. They are generated into
`Dashboard/view.json` by `python ignition/build_overview.py`, which can be
rerun safely after editing the cards there.

The connection definition is configured at the Gateway. The project contains
the Perspective view, page configuration, and parameterized Named Queries.

[Ignition 8.1 project import instructions](https://docs.inductiveautomation.com/docs/8.1/platform/projects/project-export-and-import)

## Preview before L4 is ready

Run [demo.sql](demo.sql) in a disposable PostgreSQL database. It creates sample
I4 views in the `ignition_demo` schema. Point `SMT_OEE` at this database and
use a JDBC URL ending in `?currentSchema=ignition_demo`. Give the read-only
login `USAGE` on this schema and `SELECT` on its views. The fixture contains
illustrative values for checking the page and its filters. The simulator
scenarios and expected results are in [TEST_CHECKLIST.md](TEST_CHECKLIST.md).
