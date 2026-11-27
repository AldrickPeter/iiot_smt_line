SELECT station, reason_code, state, total_s, occurrences, shift
FROM v_downtime_pareto
WHERE run_id = :run_id AND line = :line
  AND (:shift = '*' OR shift = :shift)
ORDER BY total_s DESC, shift, station, reason_code, state
