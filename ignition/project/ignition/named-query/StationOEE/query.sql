SELECT station, shift, shift_start, availability, performance, quality, oee,
       starved_s, blocked_s
FROM v_station_oee
WHERE run_id = :run_id AND line = :line
  AND (:shift = '*' OR shift = :shift)
ORDER BY shift_start DESC, oee ASC NULLS LAST, station
