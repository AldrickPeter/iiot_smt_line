SELECT shift, shift_start, good_out, oee
FROM v_line_oee
WHERE run_id = :run_id AND line = :line
  AND (:shift = '*' OR shift = :shift)
ORDER BY shift_start DESC
