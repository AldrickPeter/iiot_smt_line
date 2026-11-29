SELECT station, state, reason_code, product, since_ts
FROM v_station_status
WHERE run_id = :run_id AND line = :line
ORDER BY CASE station
    WHEN 'printer' THEN 1
    WHEN 'spi' THEN 2
    WHEN 'pnp' THEN 3
    WHEN 'reflow' THEN 4
    WHEN 'aoi' THEN 5
    WHEN 'ict' THEN 6
    ELSE 7
END, station
