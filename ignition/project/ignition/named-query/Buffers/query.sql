WITH snapshots AS (
    SELECT buffer, level, capacity, ts,
           ROW_NUMBER() OVER (PARTITION BY buffer ORDER BY ts DESC) AS position
    FROM v_buffer_levels
    WHERE run_id = :run_id AND line = :line
)
SELECT buffer, level, capacity, ts
FROM snapshots
WHERE position = 1
ORDER BY CASE buffer
    WHEN 'buf_printer_spi' THEN 1
    WHEN 'buf_spi_pnp' THEN 2
    WHEN 'buf_pnp_reflow' THEN 3
    WHEN 'buf_reflow_aoi' THEN 4
    WHEN 'buf_aoi_ict' THEN 5
    ELSE 6
END, buffer
