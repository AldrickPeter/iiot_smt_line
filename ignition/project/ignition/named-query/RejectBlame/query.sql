SELECT blamed_station, defect_type, count, shift
FROM v_reject_blame
WHERE run_id = :run_id AND line = :line
  AND (:shift = '*' OR shift = :shift)
ORDER BY count DESC, shift, blamed_station, defect_type
