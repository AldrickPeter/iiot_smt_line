WITH runs AS (
    SELECT DISTINCT run_id FROM v_station_status
), choices AS (
    SELECT 0 AS position, '__latest__' AS value, 'Latest run' AS label
    UNION ALL
    SELECT 1, run_id, LEFT(run_id, 14) || ' / Run ' || ROW_NUMBER() OVER (ORDER BY run_id)
    FROM runs
)
SELECT value, label
FROM choices
ORDER BY position, value DESC
