SELECT MAX(run_id)
FROM v_station_status
WHERE line = :line
  AND (:run_choice = '__latest__' OR run_id = :run_choice)
