$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$oracle = Join-Path $repo 'tools/oracle.py'
$output = Join-Path $repo 'out/oracle'
$epoch = '2026-10-21T06:00:00Z'
$scenarios = [ordered]@{
    stencil_wear = 12
    feeder_depletion = 8
    nozzle_fault = 4
}

foreach ($scenario in $scenarios.Keys) {
    python $oracle --scenario $scenario --seed 1 --hours $scenarios[$scenario] --epoch $epoch --out (Join-Path $output $scenario)
    if ($LASTEXITCODE -ne 0) {
        throw "Oracle generation failed for $scenario."
    }
}
